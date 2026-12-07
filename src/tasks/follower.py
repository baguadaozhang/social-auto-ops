"""关注任务：只点「关注」，不做 Connect / 不发邀请。

两者在领英是两套限额，风险差一个量级：
- 关注（Follow）：不需要对方接受，不占邀请配额，20-30/天都算安全；
- 邀请（Connect）：硬限制，成熟号约 100/周、新号 50/周，且是滚动 7 天窗口。

本模块刻意不实现 Connect。要做邀请请另开任务，并在 config 里用独立键
（`quota.*.connect`），绝不能和 follow 共用配额。
"""
from __future__ import annotations

import json
import random
from typing import Any
from urllib.parse import quote

from ..browser import BrowserManager
from ..database import Database
from ..humanize import Humanizer
from ..platforms.linkedin import LinkedInPlatform
from ..risk_control import (
    AccountCoolingDown,
    CircuitBreakerTripped,
    QuotaExceeded,
    RiskController,
    TimeWindowClosed,
)
from .commenter import Commenter, tags_in

# 行业词：话题词库（supply/quality/cost...）是为"评论什么"设计的，
# 偏经营管理；很多真实买家帖子只出现产品词（sanitary ware / faucet / shower），
# 用话题词库会把这些全判成"不相关"。关注的质量阀这里单独补一层行业词。
_INDUSTRY_HINTS = (
    "sanitary ware", "sanitaryware", "bathroom", "bath", "faucet", "tap",
    "shower", "vanity", "basin", "toilet", "wc", "urinal", "drain",
    "plumbing", "kitchen and bath", "kitchen & bath", "wellness", "spa",
    "distributor", "importer", "wholesaler", "supplier", "sourcing",
    "oem", "odm", "private label", "procurement", "trade show",
    "卫浴", "洁具", "五金", "建材", "采购", "经销", "外贸",
)


def industry_match(text: str) -> bool:
    body = (text or "").lower()
    return any(word in body for word in _INDUSTRY_HINTS)


# 同行身份词：简介/卡片里出现这些，基本断定是工厂或出口商，不是买家。
# 只收强信号。supplier / wholesaler / distributor 两边都会用，故意不收。
# 2026-12-07 补：只挡中文名和英文 manufacturer 不够。印尼、越南、印度的
# 同行业务员写本地语言，一路漏到主页预检都没被判出来——FITRI Z
# （CV. Aledro Duta Jaya）的动态页里整屏都是 "Perkenalkan saya..." 的供应商
# 自荐，却因为帖子里写着 purchasing / procurement 被判成了买家。
_PEER_HINTS = (
    "manufacturer", "factory", "oem", "odm", "export manager", "export sales",
    "exporting", "exporter", "our factory", "our workshop", "production line",
    "工厂", "生产厂家", "制造商", "出口商", "外贸经理", "外贸业务", "代加工",
    # 东南亚/南亚本地的「有限公司」与自荐用语
    "perkenalkan", "kami menyediakan", "kami adalah produsen",
    "công ty chúng tôi", "chúng tôi chuyên", "nhà sản xuất",
    "pvt ltd", "pvt. ltd", "sdn bhd",
)


# 帖子级守门：供应商自荐/推销帖。
# 这类帖子的话题词最齐全（purchasing、procurement、quotation 全写着），
# 最容易骗过「帖子命中行业词」那一道；但它们不是买家在说话，
# 去评论等于向同行做自我介绍——既浪费时间，也暴露自己是同行。
_SELF_PROMO_HINTS = (
    "perkenalkan saya", "perkenalkan kami", "kami menyediakan", "kami menjual",
    "mencari pembeli", "kami produsen", "produk kami",
    "công ty chúng tôi", "chúng tôi chuyên",
    "we are a manufacturer", "we are a factory", "we are a supplier",
    "our factory", "we specialize in manufacturing", "our company is a",
    "我们是", "我司", "本公司", "工厂直销", "欢迎询价",
)

# 中国及主要产业带地名：命中就当成「同行在同一片市场」，不算海外买家。
# 2026-11-30 复盘：关注闸门只按行业词判断，28 个关注里 18 个是中国同行，
# 因为它们的中文/英文简介里 sanitary ware、bathroom 出现得比真买家还密。
_CN_REGION_HINTS = (
    "中国", "china", "prc",
    "广东省", "浙江省", "福建省", "江苏省", "山东省", "上海市",
    "guangdong", "zhejiang", "fujian", "jiangsu", "shandong", "shanghai",
    "ningbo", "foshan", "guangzhou", "shenzhen", "xiamen", "hangzhou",
    "wenzhou", "chaozhou", "zhongshan", "dongguan", "jiangmen", "taizhou",
    "佛山", "广州", "潮州", "宁波", "温州", "厦门", "杭州", "深圳", "东莞",
    "江门", "中山", "台州",
)


def _hit(text: str, words: tuple[str, ...]) -> bool:
    body = (text or "").lower()
    return any(word in body for word in words)


def _cjk_name(name: str) -> bool:
    """名字里有 2 个以上汉字就当中国同行。

    为什么只用名字判断：卡片正文里**每条都有中文界面文字**
    （"信息流动态""已关注""个月"），拿整段正文数汉字会把所有人误杀。
    名字是干净的。代价是海外华人用中文名会被误判，养成期这个代价可以接受。
    """
    return sum(1 for ch in (name or "") if "\u4e00" <= ch <= "\u9fff") >= 2


def _country_hit(text: str, targets: tuple[str, ...]) -> bool:
    """地区/国家是否命中目标市场清单（英文名或中文名都行）。"""
    if not targets:
        return True
    body = (text or "").lower()
    return any(t.lower() in body for t in targets)





class Follower:
    """关注任务处理器。第一版只支持领英。"""

    def __init__(
        self,
        browser: BrowserManager,
        humanizer: Humanizer,
        risk: RiskController,
        db: Database,
        config: Any,
    ):
        self.browser = browser
        self.humanizer = humanizer
        self.risk = risk
        self.db = db
        self.config = config
        # 关注不了的人要改成去他帖子下评论，话术库直接用评论器那一套，
        # 免得关注/评论各自维护一份模板、发出去的口径还不一致。
        self._commenter = Commenter(browser, humanizer, risk, db, config)
        self._fallback_done = 0

    # ---------- 配额 ----------
    def daily_cap(self, platform: str) -> int:
        """当天最多关注几个：冷启动期用 warmup_follow，稳定期用配额键。"""
        warm_days = int(self.config.get("schedule.warmup_days", 7))
        if self.db.started_days_ago(platform) < warm_days:
            warm_cap = int(self.config.get("schedule.warmup_follow", 10))
            # 冷启动期取更严的那个，避免把稳定期上限当冷启动目标
            return min(warm_cap, self.risk.effective_quota(platform, "follow"))
        return self.risk.effective_quota(platform, "follow")

    def remaining_today(self, platform: str) -> int:
        used = int(self.db.get_quota(platform).get("follows", 0))
        return max(0, self.daily_cap(platform) - used)

    # ---------- 目标 ----------
    def _target_url(self, platform: str, keyword: str | None, url: str | None) -> str:
        if url:
            return url
        if keyword:
            base = self.config.get(f"platforms.{platform}.base_url", "")
            return f"{base}/search/results/content/?keywords={quote(keyword)}"
        return self.config.get(f"platforms.{platform}.feed_url", "")

    def _pick_keyword(self) -> str | None:
        # 关注用的搜索词和评论用的分开：评论要行业词（找可讨论的帖子），
        # 关注要买家词（找到买家的帖子，才有真买家可关注）。
        pool = list(self.config.get("follow.content_queries", []) or [])
        if not pool:
            pool = list(self.config.get("schedule.comment_keywords", []) or [])
        return random.choice(pool) if pool else None

    def _quality_pass(self, info: dict, post_text: str) -> tuple[bool, str]:
        """三类只加其一：评论过的帖主 > 二度人脉 > 帖子命中行业话题。

        三类都不中就不加——关注一个完全不相关的人，对账号是负资产。

        公司页单独一条路（2026-11-24 定：公司页要关注）。关注公司页是正常人类
        行为、风险低，对卫浴出口反而是有用的信息来源；但它不建立个人人脉，
        所以额外要求「帖子必须命中行业话题」，不会因为"是个公司"就放行无关内容。
        想关掉就把 follow.allow_company 设为 false。
        """
        if not info.get("ok"):
            return False, "no_follow_button"
        url = str(info.get("url") or "").strip()
        kind = str(info.get("kind") or "")
        if url and self.db.has_lead_url(url):
            return True, "commented_before"

        # 同行 / 中国产业带过滤必须排在下面几条之前：
        # 一个提到 sanitary ware 的中国工厂，会被 topic_match / industry_match
        # 直接放行；而「二度人脉」也不代表是买家，同行之间二度太常见。
        # 唯一豁免是上面那条 commented_before —— 已经建立过互动的人不因为身份被否。
        card_text = str(info.get("card_text") or "")
        if card_text:
            if self.config.get("follow.exclude_peers", True) and _hit(card_text, _PEER_HINTS):
                return False, "peer_identity"
            if self.config.get("follow.exclude_cn", True):
                if _hit(card_text, _CN_REGION_HINTS):
                    return False, "cn_region"
                # 卡片正文常常只有职位没有地区（搜索卡片就是如此），
                # 这时用名字兜底：中文名基本等于国内同行。
                if _cjk_name(str(info.get("target") or "")):
                    return False, "cn_name"
        if kind == "company":
            if not self.config.get("follow.allow_company", True):
                return False, "company_not_allowed"
            if tags_in(post_text):
                return True, "company_topic_match"
            if industry_match(post_text):
                return True, "company_industry_match"
            return False, "company_not_relevant"
        degree = int(info.get("degree") or 0)
        if 1 <= degree <= 2:
            return True, "2nd_degree"
        if tags_in(post_text):
            return True, "topic_match"
        if industry_match(post_text):
            return True, "industry_match"
        return False, "quality_gate"

    # ---------- 执行 ----------
    def _profile_precheck(self, impl, page, info: dict, snap: dict | None = None):
        """关注前打开主页确认身份，返回 (是否通过, 原因, 快照)。

        卡片上常常只有名字和职位、没有地区（搜索结果卡片就是这样），
        「是不是中国同行」只能靠中文名猜。主页上写着「中国 浙江省 宁波市」，
        判得准得多——这也正是真人点进去看一眼的动作。
        代价：每个候选人多一次页面加载（8-12 秒）。
        snap 传入时表示页面已经在主页上，直接用它，不再导航。
        """
        url = str(info.get("url") or "").strip()
        if not url and snap is None:
            return True, "no_url", None
        if snap is None:
            snap = impl.profile_snapshot(page, url)
        if not snap.get("ok"):
            return False, "profile_unreadable", snap
        lines = [ln.strip() for ln in str(snap.get("text") or "").splitlines() if ln.strip()]
        snap["head"] = " | ".join(lines[:2])
        text = f"{snap.get('name','')}\n{snap.get('text','')}"
        if self.config.get("follow.exclude_peers", True) and _hit(text, _PEER_HINTS):
            return False, "peer_identity_profile", snap
        if self.config.get("follow.exclude_cn", True):
            if _hit(text, _CN_REGION_HINTS):
                return False, "cn_region_profile", snap
            if _cjk_name(str(snap.get("name") or "")):
                return False, "cn_name_profile", snap
        # 目标市场：只在人脉搜索模式（follow.source=people）下生效。
        # 关键词搜索模式的帖子作者分布太杂，加这层会把人都挡光。
        if str(self.config.get("follow.source", "content")).lower() == "people":
            targets = tuple(self.config.get("follow.target_countries", []) or ())
            if targets and not _country_hit(str(snap.get("text") or "")[:600], targets):
                return False, "country_not_target", snap
        return True, "profile_ok", snap

    # ---------- 关注不了时的退路 ----------
    @staticmethod
    def _no_follow_entry(outcome: dict) -> bool:
        """判断这次失败是不是「这个人主页根本没有关注按钮」。"""
        err = str(outcome.get("error") or "")
        return ("关注按钮" in err) or ("只能加好友" in err)

    def _comment_fallback(self, impl, page, cand: dict, snap: dict | None) -> dict:
        """关注不了的人，改为去他的最新帖子下留一条评论。

        为什么值得单独做：三度人脉里的采购经理，主页大多只给「加为好友」，
        「关注」藏在没有、或者压根不提供。按「只关注、不加好友」的规则，
        这批最优质的候选原本只能整批跳过（2026-12-07 两场关注 0 成功就是这么来的）。
        评论不需要先建立关系，是他唯一还会看到的动作，而且比关注强得多。

        约束：每场最多补 1 个（follow.fallback_comment_per_session），
        花的是评论配额不是关注配额，失败不再重试同类人——避免把
        「关注任务」悄悄变成「批量评论任务」。
        """
        if not self.config.get("follow.fallback_comment", True):
            return {"skipped": "fallback_disabled"}
        cap = int(self.config.get("follow.fallback_comment_per_session", 1))
        if self._fallback_done >= cap:
            return {"skipped": "fallback_cap_reached", "cap": cap}
        try:
            self.risk.check_quota("linkedin", "comment")
        except QuotaExceeded as exc:
            return {"skipped": f"comment_quota:{exc}"}

        profile_url = str((snap or {}).get("url") or cand.get("url") or page.url or "")
        if not profile_url:
            return {"skipped": "no_profile_url"}

        # 先读他最新一条在讲什么，再挑话术：跟他讲的话题对齐，
        # 比一句通用夸奖可信得多（真人也都是先看再回）。
        post_text = ""
        activity = impl.profile_activity_url(profile_url)
        if activity:
            try:
                page.goto(activity, timeout=45000)
                page_wait(page, 1500, jitter=0.4)
                if impl.wait_cards(page, timeout_s=10):
                    post_text = impl.post_text(page, 0) or ""
            except Exception:  # noqa: BLE001
                post_text = ""

        # 三道守门：宁可这一个人不评论，也不要在他帖子底下说错话。
        # 干跑时 FITRI Z（印尼同行）就是这样被看见的——她的自荐帖里全是
        # purchasing / procurement，话题匹配反而最容易选中它。
        if not (post_text or "").strip():
            return {"skipped": "no_post_text"}
        if _hit(post_text, _SELF_PROMO_HINTS):
            return {"skipped": "self_promo_post", "post": (post_text or "")[:80]}
        if not tags_in(post_text):
            return {"skipped": "post_off_topic", "post": (post_text or "")[:80]}

        used = self.db.recent_comment_texts(days=7)
        pick = self._commenter.pick_for(post_text, used)
        if pick is None:
            return {"skipped": "no_template"}

        outcome = impl.comment_on_latest_post(
            page, profile_url, text=pick.text, base_text=pick.base
        )
        self._fallback_done += 1
        outcome.update(
            {
                "fallback": "comment_on_latest_post",
                "pick_base": pick.base,
                "seen_post": (post_text or "")[:120],
            }
        )
        self.db.log(
            "linkedin", "follow", "fallback_comment",
            {
                "target": cand.get("target") or (snap or {}).get("name") or "",
                "profile_url": profile_url,
                "success": bool(outcome.get("success")),
                "error": outcome.get("error"),
                "seen_post": (post_text or "")[:100],
            },
        )
        return outcome

    def run(
        self,
        count: int = 3,
        platform: str = "linkedin",
        keyword: str | None = None,
        url: str | None = None,
        manual: bool = False,
    ) -> dict:
        """关注 count 个目标。

        manual=True 表示人手动触发（CLI），可用于通过"首次关注需人工确认"的闸门。
        """
        result: dict[str, Any] = {
            "platform": platform,
            "requested": count,
            "success": 0,
            "skipped": 0,
            "details": [],
        }

        # 一次性闸门：confirm_before_first_follow 开着时，第一次关注必须人工触发，
        # 目的是让人先亲眼看一遍会加谁，而不是让机器直接开跑。
        gate_key = f"follow_first_done.{platform}"
        if (
            not manual
            and self.config.get("human_intervention.confirm_before_first_follow", True)
            and self.db.get_meta(gate_key) != "1"
        ):
            self.db.log(
                platform, "follow", "blocked_first_time",
                {"note": "首次关注需人工确认：手动执行一次 main.py follow --count 1"},
            )
            result["error"] = (
                "首次关注需人工确认：先手动跑一次 "
                "`python main.py follow --count 1`，通过后自动关注才会解锁"
            )
            return result

        try:
            self.risk.assert_not_cooling(platform)
            self.risk.assert_time_window()
            self.risk.check_quota(platform, "follow")
        except (QuotaExceeded, TimeWindowClosed, AccountCoolingDown) as exc:
            result["error"] = str(exc)
            return result

        cap_left = self.remaining_today(platform)
        if cap_left <= 0:
            result["error"] = f"{platform} 今日关注配额已用完（上限 {self.daily_cap(platform)}）"
            return result
        count = min(count, cap_left)

        source = str(self.config.get("follow.source", "content")).lower()
        base_url = self.config.get(f"platforms.{platform}.base_url", "https://www.linkedin.com")
        if source == "people":
            # 人脉搜索：直接按「职位 + 产品」找人，地区交给主页预检判。
            # 关键词搜索是"搜帖子再看作者是谁"，命中率低得多——
            # 2026-12-03 那天三个时段搜 Canton Fair，作者全是国内参展商。
            queries = list(self.config.get("follow.people_queries", []) or [])
            if not queries:
                queries = ["sanitary ware"]
            query = random.choice(queries)
            target = (
                f"{base_url}/search/results/people/?keywords={quote(query)}"
                "&origin=GLOBAL_SEARCH_HEADER"
            )
            result["query"] = query
        else:
            target = self._target_url(platform, keyword or self._pick_keyword(), url)
        try:
            page = self.browser.page(platform, target)
            self.risk.check_page(page, platform)
            self.risk.check_soft_limit(page, platform)
        except CircuitBreakerTripped as exc:
            result["error"] = str(exc)
            return result

        impl = LinkedInPlatform(
            self.browser, self.humanizer, self.risk, self.db, self.config
        )
        # 拦截页要单独报出来：它会让后面每一步都"找不到元素"，
        # 报成"DOM 改版"会把人带偏到错误的方向。
        blocker = impl.detect_blocker(page)
        if blocker:
            result["error"] = blocker
            return result

        self.humanizer.warmup(page)
        # 卡片要等渲染出来再数（2026-11-26 / 11-27 连续两个上午都数到 0）
        result["cards_found"] = impl.wait_cards(page)
        # 连续几天出现「cards_found=0、skipped=0、failed=0」的 partial 时段，
        # 事后完全看不出当时页面停在哪儿。零卡片时把 URL 和标题记下来，
        # 下次就能判断是没结果、被拦、还是页面没渲染出来。
        if not result["cards_found"]:
            diag = {}
            try:
                diag = {"url": page.url, "title": page.title()}
            except Exception:
                pass
            result["diag"] = diag
            self.db.log(platform, "follow", "no_cards", diag)

        done = 0
        if source == "people":
            # 人脉搜索：卡片上没有任何 /in/ 地址（href 统一是 linkedin.com 根域），
            # 只能点进去再读 URL —— 真人也是这么做的。读完判身份/地区，
            # 过了就在主页点关注，然后返回搜索结果继续下一个。
            total = impl.count_cards(page)
            result["candidates"] = total
            for i in range(total):
                if done >= count:
                    break
                opened = impl.open_person(page, i)
                if not opened.get("ok"):
                    result["details"].append(
                        {"index": i, "status": "skipped",
                         "reason": f"open_failed:{opened.get('error')}"}
                    )
                    continue
                snap = impl.read_profile(page)
                name = str(snap.get("name") or "")
                poke, pwhy, snap2 = self._profile_precheck(
                    impl, page, {"url": page.url, "target": name}, snap=snap
                )
                if not poke:
                    result["skipped"] += 1
                    result["details"].append(
                        {"index": i, "status": "skipped", "reason": pwhy,
                         "target": name,
                         "profile_head": (snap2 or {}).get("head", "")[:120]}
                    )
                else:
                    outcome = impl.follow_on_profile(page, name=name)
                    if outcome.get("success"):
                        result["success"] += 1
                        done += 1
                    elif self._no_follow_entry(outcome):
                        outcome["fallback"] = self._comment_fallback(
                            impl, page, {"url": snap.get("url"), "target": name}, snap
                        )
                    result["details"].append(
                        {"index": i, "gate": "people_query+profile", **outcome,
                         "profile_head": (snap2 or {}).get("head", "")[:160]}
                    )
                    if done < count:
                        self.humanizer.sleep_range(20, 90)
                # 回到搜索结果（失败就整页重开，保证下一张卡片位置正确）
                try:
                    page.go_back(timeout=30000)
                except Exception:
                    try:
                        page.goto(target, timeout=45000)
                    except Exception:
                        pass
                impl.wait_cards(page, timeout_s=15)

            if manual and result["success"] > 0:
                self.db.set_meta(gate_key, "1")
                self.db.log(
                    platform, "follow", "first_confirm_done",
                    {"success": result["success"]},
                )
            return result

        # 一次性把候选读出来（只读、不点），再逐个处理。
        # 原因：主页预检会把页面导航走，边读边点的 index 会失效；
        # 先读完再动作，就不依赖页面还停在列表页。
        total = impl.count_cards(page)
        candidates: list[dict] = []
        for i in range(total):
            if source == "people":
                # 人脉搜索里多数人只给「加为好友」，不要求卡片上有按钮
                info = impl.person_candidate(page, i)
            else:
                info = impl.follow_target(page, i)
            if not info.get("ok"):
                continue
            info["index"] = i
            info["post_text"] = (
                info.get("card_text", "") if source == "people" else impl.post_text(page, i)
            )
            candidates.append(info)
        result["candidates"] = len(candidates)

        # 人脉搜索必须走主页预检：卡片上只有一行职位，判断不了身份和地区
        precheck = bool(self.config.get("follow.profile_precheck", True)) or source == "people"
        for cand in candidates:
            if done >= count:
                break
            index = cand["index"]
            if source == "people":
                # 人脉搜索的筛选全交给主页预检（身份 + 国家），
                # 不再用「帖子话题」这套判据——买家发的帖子大多跟产品无关
                ok, why = True, "people_query"
            else:
                ok, why = self._quality_pass(cand, cand.get("post_text") or "")
            if not ok:
                result["skipped"] += 1
                result["details"].append(
                    {"index": index, "status": "skipped", "reason": why}
                )
                continue

            if precheck:
                poke, pwhy, snap = self._profile_precheck(impl, page, cand)
                if not poke:
                    result["skipped"] += 1
                    result["details"].append(
                        {"index": index, "status": "skipped", "reason": pwhy,
                         "target": cand.get("target")}
                    )
                    continue
                outcome = impl.follow_on_profile(page, name=cand.get("target") or "")
                gate = f"{why}+profile"
                outcome["profile_head"] = (snap or {}).get("head", "")[:160]
                # 主页没有关注入口：改成去他帖子下评论，别整批丢掉最优质的候选
                if not outcome.get("success") and self._no_follow_entry(outcome):
                    outcome["fallback"] = self._comment_fallback(
                        impl, page, cand, snap
                    )
            else:
                # 老路径：必须还停在列表页才能点卡片
                outcome = impl.follow_on_card(page, index)
                gate = why

            if outcome.get("success"):
                result["success"] += 1
                done += 1
            result["details"].append(
                {"index": index, "gate": gate, **outcome}
            )

            if result["success"] and done < count:
                # 关注之间也要有间隔：同一时段连点是最典型的机器人指纹
                self.humanizer.sleep_range(20, 90)

        if manual and result["success"] > 0:
            self.db.set_meta(gate_key, "1")
            self.db.log(
                platform, "follow", "first_confirm_done",
                {"success": result["success"]},
            )
        return result
