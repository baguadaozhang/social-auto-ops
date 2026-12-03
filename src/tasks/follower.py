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
from .commenter import tags_in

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
_PEER_HINTS = (
    "manufacturer", "factory", "oem", "odm", "export manager", "export sales",
    "exporting", "exporter", "our factory", "our workshop", "production line",
    "工厂", "生产厂家", "制造商", "出口商", "外贸经理", "外贸业务", "代加工",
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
        keywords = list(self.config.get("schedule.comment_keywords", []) or [])
        return random.choice(keywords) if keywords else None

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
    def _profile_precheck(self, impl, page, info: dict):
        """关注前打开主页确认身份，返回 (是否通过, 原因, 快照)。

        卡片上常常只有名字和职位、没有地区（搜索结果卡片就是这样），
        「是不是中国同行」只能靠中文名猜。主页上写着「中国 浙江省 宁波市」，
        判得准得多——这也正是真人点进去看一眼的动作。
        代价：每个候选人多一次页面加载（8-12 秒）。
        """
        url = str(info.get("url") or "").strip()
        if not url:
            return True, "no_url", None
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
        return True, "profile_ok", snap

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

        done = 0
        # 一次性把候选读出来（只读、不点），再逐个处理。
        # 原因：主页预检会把页面导航走，边读边点的 index 会失效；
        # 先读完再动作，就不依赖页面还停在列表页。
        total = impl.count_cards(page)
        candidates: list[dict] = []
        for i in range(total):
            info = impl.follow_target(page, i)
            if not info.get("ok"):
                continue
            info["index"] = i
            info["post_text"] = impl.post_text(page, i)
            candidates.append(info)
        result["candidates"] = len(candidates)

        precheck = bool(self.config.get("follow.profile_precheck", True))
        for cand in candidates:
            if done >= count:
                break
            index = cand["index"]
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
