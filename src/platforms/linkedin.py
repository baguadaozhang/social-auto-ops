"""LinkedIn 平台适配器 - 第一版仅实现发帖。"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote

from .base import BasePlatform
from ..humanize import page_wait
from ..risk_control import (
    CircuitBreakerTripped,
    QuotaExceeded,
    TimeWindowClosed,
    AccountCoolingDown,
)

# LinkedIn DOM 经常改版，且中文/英文界面文案不同，每个元素都提供多个候选
_START_SELECTORS = [
    # 中文界面：信息流顶部「发动态」
    "div[role='button']:has-text('发动态')",
    "button:has-text('发动态')",
    "button[aria-label*='发动态']",
    # 英文界面
    "button[aria-label*='Start a post']",
    "div[role='button'][aria-label*='Start a post']",
    "button:has-text('Start a post')",
    # 结构类选择器
    ".share-box-feed-entry__trigger",
    "[data-testid='start-post-button']",
]
# 编辑框：领英新版用 TipTap，class 是混淆的，只能靠结构特征定位
_EDITOR_SELECTORS = [
    "div.tiptap.ProseMirror[contenteditable='true']",
    "div[contenteditable='true'][role='textbox']",
    ".ql-editor[contenteditable='true']",
    "[data-testid='post-editor']",
    "div[contenteditable='true']",
]
# 发布按钮文案随界面语言变化：中文「动态」/「发布」，英文「Post」。
# 注意空内容时按钮是 disabled 的，必须输入完成后才可点。
_SUBMIT_SELECTORS = [
    "button:text-is('发布')",
    "button:text-is('动态')",
    "button:text-is('Post')",
    ".share-actions__primary-action",
]
# TipTap 编辑器存在性，用于校验弹窗是否还开着
_EDITOR_PROBE = "div.tiptap.ProseMirror[contenteditable='true']"
# 用 JS 找"可见且已启用"的发布按钮坐标，规避混淆 class 与同名干扰
_SUBMIT_POINT_JS = """
() => {
  const ed = document.querySelector("div.tiptap.ProseMirror[contenteditable='true']")
          || document.querySelector("div[contenteditable='true']");
  if (!ed) return null;
  const edRect = ed.getBoundingClientRect();
  const cands = [];
  for (const b of document.querySelectorAll('button')) {
    const t = (b.innerText || '').trim();
    if (!/^(动态|发布|Post|Share)$/.test(t)) continue;
    const r = b.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const disabled = b.disabled || b.getAttribute('aria-disabled') === 'true';
    if (disabled) continue;
    cands.push({
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      text: t,
      dist: Math.abs(r.left - edRect.left) + Math.abs(r.top - edRect.top),
    });
  }
  if (!cands.length) return null;
  cands.sort((a, b) => a.dist - b.dist);
  return cands[0];
}
"""
_COMMENT_BTN_SELECTORS = [
    "button[aria-label='评论']",
    "button[aria-label*='评论']",
    "button[aria-label='Comment']",
    "button[aria-label*='Comment']",
]
_COMMENT_EDITOR_SELECTORS = [
    # 2026-12-03 实测：点击「评论」后建出来的编辑器 aria-label 是
    # 「创建评论的文本编辑器」，class 是 tiptap ProseMirror，role=textbox。
    "div[aria-label*='创建评论的文本编辑器'][contenteditable='true']",
    "div[aria-label*='评论的文本编辑器'][contenteditable='true']",
    "div[aria-label*='comment'][contenteditable='true']",
    "div.tiptap.ProseMirror[contenteditable='true']",
    "div[role='textbox'][contenteditable='true']",
]
# 动作栏的"评论"是纯图标按钮（无文字），提交按钮是蓝底带「评论」文字，用 text-is 区分
_COMMENT_SUBMIT_SELECTORS = [
    "button:text-is('评论')",
    "button:text-is('发布')",
    "button:text-is('Comment')",
    "button:text-is('Post')",
]
# 评论框可能渲染在卡片之外，从"离当前卡片最近的评论框"向上找同容器内的提交按钮。
# 注意：不能取"全页最后一个编辑器"——上一条帖子残留的空评论框会被误选，
# 把评论打到别的帖子下面。
_COMMENT_EDITOR_NEAR_CARD_JS = """
(card) => {
  const cr = card.getBoundingClientRect();
  const all = [...document.querySelectorAll(
    "div[aria-label*='评论的文本编辑器'][contenteditable='true'], " +
    "div[aria-label*='comment'][contenteditable='true'], " +
    "div.tiptap.ProseMirror[contenteditable='true']"
  )];
  // 返回的下标必须是「全量 DOM 顺序」的下标，与 Python 侧 .nth(idx) 一一对应。
  // 只在计算距离时跳过零尺寸编辑器，绝不先 filter 再取下标（否则会错位 N 个）。
  let best = -1, bestDist = Infinity;
  all.forEach((e, i) => {
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return;
    const d = Math.abs(r.top - cr.bottom) + Math.abs(r.left - cr.left);
    if (d < bestDist) { bestDist = d; best = i; }
  });
  return best;
}
"""
_COMMENT_EDITOR_PAGE_SELECTOR = (
    "div[aria-label*='评论的文本编辑器'][contenteditable='true'], "
    "div[aria-label*='comment'][contenteditable='true'], "
    "div.tiptap.ProseMirror[contenteditable='true']"
)
_COMMENT_SUBMIT_POINT_JS = """
(ed) => {
  let node = ed;
  for (let i = 0; i < 9 && node; i++) {
    for (const b of node.querySelectorAll('button')) {
      const t = (b.innerText || '').trim();
      const r = b.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && /^(评论|发布|Comment|Post)$/.test(t)) {
        return {x: r.left + r.width / 2, y: r.top + r.height / 2, text: t};
      }
    }
    node = node.parentElement;
  }
  return null;
}
"""


class LinkedInPlatform(BasePlatform):
    supports_media = True  # 支持发帖附带图片/视频
    name = "linkedin"

    # 必须是"只有登录后才有"的元素，避免公开页误判
    LOGGED_IN_SELECTORS = [
        ".global-nav__me",
        "[data-testid='global-nav-me']",
        "img.global-nav__me-photo",
        "button[aria-label*='Me']",
        "button[aria-label='我']",
        "a[href*='/messaging/']",
        "[data-testid='global-nav']",
    ]
    # li_at 是领英登录成功后下发的鉴权 cookie
    AUTH_COOKIES = ("li_at",)
    # 被重定向到这些路径说明登录态失效
    LOGIN_REDIRECTS = ("/login", "/authwall", "/checkpoint", "/uas/login")

    # ---------- 发帖媒体（图片 / 视频）----------
    # 真实结构（2026-11-25 在活账号上探明）：
    #   入口是 button[aria-label='媒体文件']，点下去**直接**弹系统文件选择器，没有二级菜单；
    #   隐藏 input 的 accept 覆盖 jpg/png/gif/webp/avif/bmp + video/*，可多选。
    #   上传完成后编辑器里出现 src 为 blob: 且 naturalWidth>0 的预览图、进度条消失；
    #   此时「发布」按钮仍可能是 disabled，因为正文还没填——所以顺序必须是
    #   先传媒体、再填文字、最后发布。
    _MEDIA_BTN_SELECTORS = [
        "button[aria-label='媒体文件']",
        "button[aria-label='Media']",
        "button[aria-label='Add a photo or video']",
        "button[aria-label*='照片或视频']",
        "button[aria-label*='photo or video']",
    ]
    # 媒体面板里的"上传"入口（2026-11-27 实测：点「媒体文件」后先进面板，
    # 面板上有「上传本地文件」，隐藏的 input[type=file] 也在这一层）
    _MEDIA_UPLOAD_BTN_SELECTORS = [
        "button:has-text('上传本地文件')",
        "button:has-text('选择文件')",
        "button:has-text('Upload from computer')",
        "button:has-text('Select files')",
        "button[aria-label*='上传本地文件']",
        "button[aria-label*='Upload from computer']",
    ]

    _IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp"}
    _VIDEO_EXTS = {".mp4", ".mov", ".m4v"}

    _MEDIA_STATE_JS = r"""
    () => {
      const imgs = [...document.querySelectorAll('img')].filter(i => (i.src||'').startsWith('blob:'));
      const vids = [...document.querySelectorAll('video')].filter(v => (v.src||'').startsWith('blob:'));
      const progress = document.querySelectorAll('[role="progressbar"]').length;
      const txt = document.body.innerText || '';
      const processing = /处理中|正在处理|上传中|Processing|Uploading/.test(txt);
      return {
        blob_imgs: imgs.length,
        loaded_imgs: imgs.filter(i => i.naturalWidth > 0 && i.naturalHeight > 0).length,
        blob_videos: vids.length,
        videos_ready: vids.filter(v => (v.readyState || 0) >= 1).length,
        progress: progress,
        processing: processing
      };
    }
    """

    def _classify_media(self, paths: list[str]) -> tuple[list[str], list[str], list[str]]:
        """把待发文件分成图片/视频，并做本地校验。返回 (images, videos, errors)。

        先在本地拦掉明显不合法的输入，别让浏览器白传一遍才发现不行。
        """
        images: list[str] = []
        videos: list[str] = []
        errors: list[str] = []
        allow_image = bool(self.config.get("post.media.allow_image", True))
        allow_video = bool(self.config.get("post.media.allow_video", True))
        max_image_mb = float(self.config.get("post.media.max_image_mb", 20))
        max_video_mb = float(self.config.get("post.media.max_video_mb", 200))
        max_images = int(self.config.get("post.media.max_images", 9))

        for raw in paths:
            if not raw:
                continue
            fp = Path(raw).expanduser()
            if not fp.is_absolute():
                fp = Path(self.config.root) / fp
            if not fp.is_file():
                errors.append(f"文件不存在: {raw}")
                continue
            ext = fp.suffix.lower()
            size_mb = fp.stat().st_size / (1024 * 1024)
            if ext in self._IMAGE_EXTS:
                if not allow_image:
                    errors.append(f"已关闭图片发布: {fp.name}")
                    continue
                if size_mb > max_image_mb:
                    errors.append(f"图片超过 {max_image_mb:g}MB: {fp.name}")
                    continue
                images.append(str(fp))
            elif ext in self._VIDEO_EXTS:
                if not allow_video:
                    errors.append(f"已关闭视频发布: {fp.name}")
                    continue
                if size_mb > max_video_mb:
                    errors.append(f"视频超过 {max_video_mb:g}MB: {fp.name}")
                    continue
                videos.append(str(fp))
            else:
                errors.append(f"不支持的文件类型: {fp.name}")

        if len(images) > max_images:
            errors.append(f"图片最多 {max_images} 张，收到 {len(images)} 张")
        if videos and images:
            errors.append("一次只能发图片或视频，不能混发")
        if len(videos) > 1:
            errors.append(f"视频一次只能 1 个，收到 {len(videos)} 个")
        return images, videos, errors

    def _media_state(self, page) -> dict:
        try:
            st = page.evaluate(self._MEDIA_STATE_JS) or {}
        except Exception:
            return {"ready": False}
        ready = (
            st.get("progress", 0) == 0
            and not st.get("processing", False)
            and (st.get("loaded_imgs", 0) >= 1 or st.get("videos_ready", 0) >= 1)
        )
        return {**st, "ready": ready}

    def _attach_media(self, page, files: list[str], timeout_s: float = 180.0) -> dict:
        """点「媒体文件」把文件塞进编辑器，并等上传/处理完成。

        只负责"文件挂上去且处理完"，正文仍由调用方输入（顺序不能反）。
        视频处理比图片慢得多，所以给足超时，并要求"连续两次检测都就绪"才算完成，
        避免正好在进度条消失的那一瞬误判。

        2026-11-27 实测（视频）：点「媒体文件」并不会直接弹系统文件选择器，
        而是先进一个中间面板（隐藏的 input[type=file] + 「上传本地文件」「下一步」）。
        老代码直接 expect_file_chooser，8 秒超时，视频永远传不上去。
        """
        button = self._first_in(page, self._MEDIA_BTN_SELECTORS)
        if button is None:
            return {"ok": False, "error": "未找到媒体按钮（界面可能已改版）"}
        self.humanizer.human_click(button)

        submitted = self._feed_hidden_input(page, files)
        if not submitted:
            upload_btn = self.find_first(
                page, self._MEDIA_UPLOAD_BTN_SELECTORS, timeout_ms=6000
            )
            if upload_btn is None:
                return {
                    "ok": False,
                    "error": "媒体面板里既没有文件输入框，也没有上传按钮",
                }
            try:
                with page.expect_file_chooser(timeout=8000) as chooser_info:
                    self.humanizer.human_click(upload_btn)
                chooser_info.value.set_files(files)
                submitted = True
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"打开文件选择器失败: {type(exc).__name__}: {exc}",
                }
        if not submitted:
            return {"ok": False, "error": "文件没能交给浏览器"}

        deadline = time.monotonic() + timeout_s
        settled = 0
        last: dict = {}
        advanced = False
        while time.monotonic() < deadline:
            last = self._media_state(page)
            if last.get("ready"):
                settled += 1
                if settled >= 2:
                    break
            else:
                settled = 0
            # 面板停住时，「下一步」变成可点就是"处理完了"的另一个信号
            if not advanced:
                point = self._next_button_point(page)
                if point:
                    page.mouse.click(point["x"], point["y"])
                    page_wait(page, 1800)
                    advanced = True
                    continue
            page_wait(page, 1200, jitter=0.3)
        else:
            return {
                "ok": False,
                "error": f"媒体处理超时（{int(timeout_s)}s 内未就绪）",
                "state": last,
            }

        # 文件就绪后可能仍停在媒体面板上，点「下一步」回到编辑器再发布
        if not advanced:
            point = self._next_button_point(page)
            if point:
                page.mouse.click(point["x"], point["y"])
                page_wait(page, 1800)
        return {"ok": True, "state": last}

    def _feed_hidden_input(self, page, files: list[str]) -> bool:
        """面板里通常有个隐藏的 input[type=file]，直接塞文件比点按钮稳。"""
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                locator = page.locator("input[type='file']").first
                if locator.count() > 0:
                    locator.set_input_files(files)
                    return True
            except Exception:
                pass
            page_wait(page, 400)
        return False

    _NEXT_BTN_JS = r"""
    () => {
      for (const b of document.querySelectorAll('button, [role=button]')) {
        const r = b.getBoundingClientRect();
        if (r.width === 0) continue;
        const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).trim();
        if (!/^(下一步|Next)/.test(t)) continue;
        const disabled = b.disabled === true || b.getAttribute('aria-disabled') === 'true';
        if (disabled) continue;
        return {x: r.x + r.width / 2, y: r.y + r.height / 2};
      }
      return null;
    }
    """

    def _next_button_point(self, page) -> dict | None:
        try:
            return page.evaluate(self._NEXT_BTN_JS)
        except Exception:
            return None

    _PURGE_JS = r"""
    () => {
      const ds = [...document.querySelectorAll('dialog[open]')];
      if (!ds.length) return {open: 0};
      // 注意：不能拿整个弹窗的 innerText 判空——它必然含有「媒体文件」「动态」
      // 等界面文字。只看正文框里有没有人写的东西。
      const has_media = document.querySelectorAll(
        'dialog[open] img[src^="blob:"], dialog[open] video[src^="blob:"]'
      ).length > 0;
      const ed = document.querySelector('dialog[open] div[contenteditable="true"]');
      const text = ed ? (ed.innerText || "").trim() : "";
      return {open: ds.length, text_len: text.length, has_media: has_media};
    }
    """
    _DISCARD_JS = r"""
    () => {
      const ds = [...document.querySelectorAll('dialog[open]')];
      for (let i = ds.length - 1; i >= 0; i--) {
        const d = ds[i];
        // 有内容时会弹「保存为草稿 / 放弃」，先点放弃
        for (const b of d.querySelectorAll('button')) {
          const t = (b.innerText || "").trim();
          if (t === '放弃' || /Discard/.test(b.getAttribute('aria-label') || '')) {
            b.click(); return 'discard';
          }
        }
        // 空窗口点「关闭」会直接关掉，不需要确认
        for (const b of d.querySelectorAll('button')) {
          const s = ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim();
          if (/关闭|Dismiss/.test(s)) { b.click(); return 'close'; }
        }
      }
      return '';
    }
    """

    def _purge_leftover_composer(self, page) -> dict:
        """处理上一次失败留下的发布窗口。

        2026-11-25 踩过：一次演练中途抛异常，发帖弹窗（原生 <dialog>）没被关掉，
        它会把后面每次点击都拦掉，导致连续多次"发帖失败"，而真正原因只是残留窗口。
        这里做两件事：
          - 空窗口（没有文字也没有媒体）直接丢弃，没有任何东西会丢；
          - 有内容的窗口不碰——可能是人正在写的草稿，宁可这次不发也不覆盖人的内容。
        """
        try:
            state = page.evaluate(self._PURGE_JS) or {}
        except Exception:
            return {"ok": True}
        if not state.get("open"):
            return {"ok": True}
        if state.get("text_len", 0) > 0 or state.get("has_media"):
            return {
                "ok": False,
                "error": "检测到未关闭的发布窗口且里面有内容，为避免覆盖人工草稿，本次不发布",
            }
        # 可能有两层（发布框 + 「保存为草稿?」确认框），要循环关
        for _ in range(6):
            try:
                if not (page.evaluate(self._PURGE_JS) or {}).get("open"):
                    break
                action = page.evaluate(self._DISCARD_JS)
            except Exception:
                action = ""
            page_wait(page, 1000)
            if not action:
                # 没有可点的关闭按钮，退到 Esc
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                page_wait(page, 800)
        still = False
        try:
            still = bool((page.evaluate(self._PURGE_JS) or {}).get("open"))
        except Exception:
            pass
        if still:
            return {"ok": False, "error": "残留的发布窗口无法关闭，本次不发布"}
        self.db.log(self.name, "post", "purged_leftover", {"note": "清理了上次遗留的空发布窗口"})
        return {"ok": True, "purged": True}

    # 账号级拦截页的 URL 特征（2026-11-27 实测：登录态还在，但所有页面都被
    # 重定向到 /check/china/add-phone，页面不渲染内容，脚本会误判成 DOM 改版）
    _GATE_URL_PATTERNS = ("/check/", "add-phone", "checkpoint", "authwall")

    @staticmethod
    def _page_is_empty(page) -> bool:
        """页面是不是一个空白壳（有 HTML、没有内容和控件）。"""
        try:
            text = (page.locator("body").inner_text(timeout=3000) or "").strip()
        except Exception:  # noqa: BLE001
            return True
        if text:
            return False
        try:
            return page.locator("input, button, a[href]").count() == 0
        except Exception:  # noqa: BLE001
            return True

    def detect_blocker(self, page) -> str | None:
        """识别账号级拦截页，返回给人类看的原因；没有拦截返回 None。

        只读 URL 和页面标题里极少量的文案，不做任何绕行尝试——这类拦截
        只能由人工在真实浏览器里完成验证。
        """
        try:
            url = str(page.url or "")
        except Exception:
            url = ""
        low = url.lower()
        for pattern in self._GATE_URL_PATTERNS:
            if pattern in low:
                short = url.split("?")[0]
                # 2026-12-08 实测：代理断掉时 LinkedIn 也会把请求甩到 add-phone，
                # 但页面是个空白壳（0 个可交互元素、body 一个字都没有）。
                # 这时候报「账号被要求验证手机号」会把人引到完全错误的方向——
                # 12-07 20:06 整场就是这么误判的：其实只要把 Clash 打开再刷新，
                # 信息流就正常回来了，账号一点问题都没有。
                # 判据只能是页面上有没有真东西：有内容才算真的被拦。
                if self._page_is_empty(page):
                    return (
                        f"页面打开是空白（{short}）：多半是代理/网络不通、"
                        "静态资源没加载出来，不是账号被验证。打开代理后重试即可"
                    )
                return (
                    f"账号被拦在验证页（{short}）：需要人工在浏览器里完成验证，"
                    "脚本不会绕过"
                )
        return None

    def post(self, content: str, media: list[str] | None = None) -> dict:
        """发帖流程：安全检查 → 热身 → 打开编辑器 → [上传媒体] → 拟真输入 → 发布。"""
        try:
            self._precheck()
        except (QuotaExceeded, TimeWindowClosed, AccountCoolingDown) as exc:
            return self._on_failure(content, str(exc))

        try:
            # 浏览器启动 / 页面加载失败也要作为任务失败处理，不能中断整个队列
            page = self.page()
            # 页面级风控扫描
            self.risk.check_page(page, self.name)

            # 账号级拦截页（补手机号 / checkpoint / 登录墙）先判掉。
            # 2026-11-27 那次就是栽在这：所有页面被重定向到 /check/china/add-phone，
            # 页面一片空白，脚本却报「未找到发帖入口，页面结构可能已改版」，
            # 看上去像 DOM 改版，实际是账号被卡在验证流程里，白白浪费排查时间。
            blocker = self.detect_blocker(page)
            if blocker:
                self.debug_shot(page, "blocked_gate")
                return self._on_failure(content, blocker)

            # 会话热身：先像人一样逛一会儿
            self.humanizer.warmup(page)

            # 先处理上次失败留下的发布窗口，否则它会把后续所有点击拦掉
            purged = self._purge_leftover_composer(page)
            if not purged.get("ok"):
                return self._on_failure(content, str(purged.get("error")))

            # 找到发帖入口
            starter = self.find_first(page, _START_SELECTORS, timeout_ms=6000)
            if starter is None:
                self.debug_shot(page, "no_starter")
                return self._on_failure(content, "未找到发帖入口，页面结构可能已改版")
            self.humanizer.human_click(starter)
            page_wait(page, 1500)

            # 找到编辑框（弹窗需要时间渲染，给足等待预算）
            editor = self.find_first(page, _EDITOR_SELECTORS, timeout_ms=8000)
            if editor is None:
                self.debug_shot(page, "no_editor")
                return self._on_failure(content, "未找到内容编辑框")
            # 顺序很关键：必须「先写正文、再挂媒体」。
            # 2026-11-25 在活账号上实测：图片上传后预览图会盖住正文框（正文框只有 32px 高），
            # 此时再点正文框会被 <img alt="图片预览"> 拦截，文字根本输不进去，
            # 于是「动态」按钮一直 disabled、发帖必然失败。反过来先写正文再挂媒体，
            # 实测正文保留、按钮仍可用，是可行顺序。
            self.humanizer.human_type(editor, content)

            media_note: dict = {}
            if media:
                images, videos, errors = self._classify_media(media)
                if errors:
                    return self._on_failure(content, "媒体校验未通过: " + "；".join(errors))
                files = images or videos
                attached = self._attach_media(page, files)
                if not attached.get("ok"):
                    self.debug_shot(page, "media_upload_failed")
                    return self._on_failure(
                        content, f"媒体上传失败: {attached.get('error')}"
                    )
                media_note = {
                    "media_kind": "image" if images else "video",
                    "media_count": len(files),
                    "media_files": [Path(f).name for f in files],
                }

            # 发布前再看一眼
            self.humanizer.pause_before_submit()
            self.risk.check_page(page, self.name)

            # 优先用选择器；中文新版按钮文案是「动态」且需输入后才启用，故用 JS 兜底
            submit = self.find_first(page, _SUBMIT_SELECTORS, timeout_ms=1500)
            if submit is not None:
                self.humanizer.human_click(submit)
            else:
                point = page.evaluate(_SUBMIT_POINT_JS)
                if not point:
                    self.debug_shot(page, "no_submit")
                    return self._on_failure(content, "未找到可用的发布按钮（可能是内容没输入成功）")
                self.humanizer.move_mouse_to(page, point["x"], point["y"])
                self.humanizer.micro_pause()
                page.mouse.click(point["x"], point["y"])
            page_wait(page, 1500)

            # 校验：编辑弹窗消失才算发布成功。
            # 2026-12-03 20:10 实测：带图发布时 3 秒远远不够——图片还在上传，
            # 弹窗没关就被判成失败，其实帖子 5-8 秒后正常出现在个人主页上。
            # 改成轮询最多 25 秒，一关就算成功。
            closed = False
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                page_wait(page, 800, jitter=0.2)
                try:
                    visible = (
                        page.locator(_EDITOR_PROBE).count() > 0
                        and page.locator(_EDITOR_PROBE).first.is_visible()
                    )
                except Exception:
                    visible = False
                if not visible:
                    closed = True
                    break
            if not closed:
                self.debug_shot(page, "post_dialog_still_open")
                return self._on_failure(content, "点击发布后 25 秒弹窗仍未关闭，可能未发布成功")

            url = ""
            try:
                url = page.url
            except Exception:
                pass
            return self._on_success(content, url, extra=media_note or None)

        except CircuitBreakerTripped as exc:
            return self._on_failure(content, str(exc))
        except Exception as exc:
            return self._on_failure(content, f"发帖异常: {type(exc).__name__}: {exc}")

    # ---------- 评论 ----------
    def _card_locator(self, page, index: int):
        return page.locator("div[role='listitem']").nth(index)

    def _first_in(self, root, selectors: list[str], prefer_last: bool = False):
        """在某个容器内按优先级找第一个（或最后一个）可见元素。"""
        for selector in selectors:
            try:
                locator = root.locator(selector)
                if locator.count() == 0:
                    continue
                target = locator.last if prefer_last else locator.first
                if target.count() > 0 and target.is_visible():
                    return target
            except Exception:
                continue
        return None

    _PROMOTED_MARKS = ("推广", "赞助内容", "赞助", "Promoted", "Sponsored")

    def _is_promoted(self, card) -> bool:
        """判断卡片是否是推广广告。广告帖不评论。"""
        try:
            head = card.inner_text()[:160]
        except Exception:
            return False
        return any(mark in head for mark in self._PROMOTED_MARKS)

    def _editor_near_card(self, page, card):
        """页面级兜底：找离当前卡片最近的评论编辑器（而不是全页最后一个）。

        之前评论过的帖子常残留空评论框，取"最后一个"会把评论打到别的帖子下。
        """
        try:
            idx = card.evaluate(_COMMENT_EDITOR_NEAR_CARD_JS)
        except Exception:
            return None
        if idx is None or idx < 0:
            return None
        locator = page.locator(_COMMENT_EDITOR_PAGE_SELECTOR).nth(idx)
        try:
            if locator.count() > 0 and locator.is_visible():
                return locator
        except Exception:
            pass
        return None

    def _open_comment_editor(self, page, card, index: int):
        """展开并返回评论编辑器；已展开则直接复用（再点一次会把它收起）。"""
        editor = self._first_in(card, _COMMENT_EDITOR_SELECTORS)
        if editor is not None:
            return editor
        btn = self._first_in(card, _COMMENT_BTN_SELECTORS)
        if btn is None:
            return None
        self.humanizer.human_click(btn)
        # 2026-12-03：等 2.2 秒不够。实测点了「评论」之后编辑器要 2-3.5 秒才建出来，
        # 视频帖更慢，于是 09:20 那两次都被判成「未找到评论输入框」。
        # 改成轮询最多 8 秒，出编辑器就走。
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            page_wait(page, 600, jitter=0.2)
            editor = self._first_in(card, _COMMENT_EDITOR_SELECTORS)
            if editor is not None:
                return editor
        # 有些版式下评论框渲染在卡片容器之外，兜底时找"离当前卡片最近"的编辑器，
        # 避免选到上一条帖子的残留评论框
        editor = self._editor_near_card(page, card)
        return editor

    def _click_comment_submit(self, page, card, editor) -> bool:
        """点提交：卡片内按钮 → 从当前编辑器向上找就近按钮 → 就近编辑器兜底。"""
        submit = self._first_in(card, _COMMENT_SUBMIT_SELECTORS)
        if submit is not None:
            self.humanizer.human_click(submit)
            return True
        point = None
        try:
            point = editor.evaluate(_COMMENT_SUBMIT_POINT_JS)
        except Exception:
            point = None
        if not point:
            near = self._editor_near_card(page, card) or editor
            try:
                point = near.evaluate(_COMMENT_SUBMIT_POINT_JS)
            except Exception:
                point = None
        if not point:
            return False
        self.humanizer.move_mouse_to(page, point["x"], point["y"])
        self.humanizer.micro_pause()
        page.mouse.click(point["x"], point["y"])
        return True

    @staticmethod
    def _editor_cleared(editor) -> bool:
        """编辑框是否已清空（提交成功后 LinkedIn 会清空它或把它从 DOM 移走）。"""
        try:
            if editor is None or editor.count() == 0:
                return True
            return (editor.inner_text() or "").strip() == ""
        except Exception:
            return True

    def _wait_comment_visible(
        self,
        page,
        card,
        head: str,
        timeout_s: float = 8.0,
        index: int | None = None,
        editor=None,
    ) -> bool:
        """提交后等 2-4 秒，回读评论区确认自己的评论已经出现。

        踩过的坑（2026-11-24）：那次评论其实发布成功了，却判成「没发出去」，
        进而误触发 24 小时熔断。原因是旧实现只认 ``card.inner_text()``，而且把
        异常整个吞掉——卡片一旦因为列表重排而指向别的帖子，就永远匹配不上。
        另外注意：LinkedIn 现在的 class 名是哈希化的，``[class*="comment"]``
        一个都命中不了，所以不能靠 class 选择器定位评论。

        现在是两级判定：
          1) 卡片文本里出现 head —— 精确，优先；
          2) 卡片里没有，但**编辑框确实已清空**、且整页文本里出现 head —— 兜底。
             这一条必须卡住「编辑框已清空」，否则命中的是还留在编辑框里的草稿，
             会变成「没发出去却算成功」的假阳性。
        """
        page_wait(page, 3000, jitter=0.34)  # 2000~4000ms
        deadline = time.monotonic() + timeout_s
        while True:
            if head:
                try:
                    if head in card.inner_text():
                        return True
                except Exception:
                    pass
                if self._editor_cleared(editor):
                    try:
                        if head in page.inner_text("body"):
                            return True
                    except Exception:
                        pass
            if time.monotonic() >= deadline:
                return False
            page_wait(page, 900, jitter=0.25)

    _AUTHOR_JS = """
    (el) => {
      const sels = [
        ".update-components-actor a[href*='/in/']",
        "a[data-test-id*='actor']",
        "a[href*='/in/']",
      ];
      for (const sel of sels) {
        for (const a of el.querySelectorAll(sel)) {
          const href = a.href || "";
          if (!href.includes("/in/")) continue;
          const name = (a.innerText || "").trim().split("\\n")[0];
          if (name) return {name: name, url: href.split("?")[0]};
        }
      }
      return null;
    }
    """

    _ACTOR_JS = """
    (el) => {
      // 关注的到底是"人"还是"公司"，必须记下来。
      // 2026-11-24 14:32 关注了一条 "Pure Charming"，URL 和度数都是空的——
      // 因为公司页的链接是 /company/，而 _AUTHOR_JS 只认 /in/。
      // 结果就是"关注了谁"无法追溯，等于审计断链。
      const pick = (sel, kind) => {
        for (const a of el.querySelectorAll(sel)) {
          const href = a.href || "";
          if (!href) continue;
          const text = (a.innerText || "").trim();
          if (text) return { name: text, url: href.split("?")[0], kind: kind };
        }
        return null;
      };
      return pick("a[href*='/in/']", "person")
          || pick("a[href*='/company/']", "company")
          || pick("a[href*='/school/']", "school");
    }
    """

    def person_candidate(self, page, index: int) -> dict:
        """人群搜索（/search/results/people/）里的候选人。

        与 follow_target 的区别：那里要求卡片上就有「关注」按钮，
        而人脉搜索结果里多数人只给「加为好友」，关注按钮在主页上的「更多」里。
        所以这里只要能拿到主页链接就算候选，真正能不能关注交给主页预检。
        """
        try:
            card = self._card_locator(page, index)
        except Exception:
            return {"ok": False, "reason": "card_error"}
        actor: dict = {}
        try:
            actor = card.evaluate(self._ACTOR_JS) or {}
        except Exception:
            pass
        raw_name = str(actor.get("name") or "").strip()
        name = raw_name.splitlines()[0].strip() if raw_name else ""
        url = str(actor.get("url") or "").strip()
        try:
            card_text = (card.inner_text() or "")[:500]
        except Exception:
            card_text = ""
        return {
            "ok": bool(url),
            "has_button": True,          # 让 _quality_pass 的按钮检查放行
            "target": name,
            "url": url,
            "kind": str(actor.get("kind") or "person"),
            "degree": 0,
            "card_text": card_text,
            "source": "people_search",
        }

    def person_search_url(self, base_url: str, query: str) -> str:
        """拼 LinkedIn 人脉搜索地址。origin 用全局搜索头，和真人从搜索框进来一致。"""
        return (
            f"{base_url}/search/results/people/?keywords={quote(query)}"
            "&origin=GLOBAL_SEARCH_HEADER"
        )

    def _record_lead(self, page, card, index: int, text: str) -> None:
        """评论成功后记一条线索：评论了谁、在哪条帖子下、说了什么。

        取不到昵称或主页也照记（字段留空），至少有帖子链接可以回看；
        记录失败不能影响评论结果，所以整体包在 try 里。
        """
        try:
            author = card.evaluate(self._AUTHOR_JS) or {}
        except Exception:
            author = {}
        try:
            self.db.add_lead(
                self.name,
                str(author.get("name") or "").strip(),
                str(author.get("url") or "").strip(),
                self.card_permalink(page, index),
                text,
            )
        except Exception:
            pass

    def comment_on_card(
        self, page, index: int, text: str, base_text: str | None = None
    ) -> dict:
        """在第 index 张帖子卡片下发表评论。

        流程：滚动到卡片 → 展开评论框 → 拟真输入 → 点「评论」提交 → 校验。
        """
        try:
            cards = page.locator("div[role='listitem']")
            if index >= cards.count():
                return {"success": False, "error": f"卡片索引 {index} 超出范围"}
            card = self._card_locator(page, index)

            # 滚动到可视区域（真人也会先看到才会评论）
            try:
                card.scroll_into_view_if_needed(timeout=5000)
                page_wait(page, 850, jitter=0.4)
            except Exception:
                pass

            editor = self._open_comment_editor(page, card, index)
            if editor is None:
                # 区分"没有评论按钮"和"有按钮但没弹出编辑器"，方便排查页面改版
                if self._first_in(card, _COMMENT_BTN_SELECTORS) is None:
                    self.debug_shot(page, f"no_comment_btn_{index}")
                    return {"success": False, "error": "未找到评论按钮"}
                self.debug_shot(page, f"no_comment_editor_{index}")
                return {"success": False, "error": "未找到评论输入框"}

            head = text.strip()[:12]
            visible = False
            reason = ""

            # P0：提交后必须回读评论区确认评论真的出现。
            # 只信"编辑框清空"不够——11-23 出现过 3 次提交后静默失败
            # （截图 linkedin_no_comment_*）。那种失败一旦计了配额、进了去重表，
            # 下次对同一帖子重发才是真正伤账号的行为。
            for attempt in (1, 2):
                if attempt == 2:
                    # 重发前再给一次更长的观察窗口。宁可多等，也不能盲目重发——
                    # 同一帖子下留两条一模一样的评论是很强的 spam 信号
                    # （11-24 那次是碰巧被 LinkedIn 自己的重复评论拦截兜住了，
                    #   不能把账号安全寄托在平台兜底上）。
                    if self._wait_comment_visible(
                        page, card, head, timeout_s=6.0, index=index, editor=editor
                    ):
                        visible = True
                        break
                    # 确认真的没发出去，才重新打开编辑器从头来一次
                    editor = self._open_comment_editor(page, card, index)
                    if editor is None:
                        reason = "重试时未找到评论输入框"
                        break
                    try:
                        editor.fill("")  # 清掉可能残留的草稿，避免叠加输入
                    except Exception:
                        pass

                self.humanizer.human_type(editor, text)
                self.humanizer.pause_before_submit()
                if not self._click_comment_submit(page, card, editor):
                    reason = "未找到评论提交按钮"
                    continue

                # 提交后等 2-4 秒回读评论区；没出现先继续轮询，仍没有才判失败
                if self._wait_comment_visible(page, card, head, index=index, editor=editor):
                    visible = True
                    break

                cleared = True
                try:
                    cleared = (editor.inner_text() or "").strip() == ""
                except Exception:
                    cleared = True  # 编辑器已随提交从 DOM 消失
                reason = (
                    "提交后评论区未出现该评论"
                    if cleared
                    else "点击提交后评论框未清空"
                )

            if not visible:
                shot = self.debug_shot(page, f"comment_not_visible_{index}")
                # 失败时把帖子链接一起记下来：11-24 那次失败没有 post_url，
                # 只能事后翻「我的动态-评论」才确认评论其实发出去了。
                try:
                    post_url = self.card_permalink(page, index)
                except Exception:
                    post_url = ""
                self.db.log(
                    self.name, "comment", "verify_failed",
                    {
                        "text": text,
                        "base_text": base_text or text,
                        "reason": reason,
                        "attempts": 2,
                        "post_url": post_url,
                        "screenshot": shot,
                        "note": "提交后 2-4 秒回读评论区未见到该评论，重试 1 次仍失败；不计配额",
                    },
                )
                # 软限制：两次都没在评论区看到自己的评论，按"疑似限流"处理。
                # 但只给一段短冷却：这是单次、证据偏弱的信号（11-24 那次评论其实
                # 发布成功了，是我们的回读判定看漏了），用 24 小时冷却等于白白停一天。
                # 真正明确的限流提示会走 check_soft_limit，那条仍按 24 小时走。
                try:
                    self.risk.trip(
                        self.name,
                        "评论提交后不可见（疑似限流）",
                        hours=int(self.config.get("circuit_breaker.verify_failed_hours", 3)),
                    )
                except CircuitBreakerTripped:
                    pass
                return {
                    "success": False,
                    "error": f"评论未确认发出：{reason}",
                    "screenshot": shot,
                }

            # 只有回读确认过，才计配额、写成功日志、记一条线索
            self.db.increment_quota(self.name, "comment")
            # base_text 存原句，去重时比对原句而不是加了变体的最终文本
            self.db.log(
                self.name, "comment", "success",
                {
                    "text": text,
                    "base_text": base_text or text,
                    "verified": True,
                },
            )
            self._record_lead(page, card, index, text)
            return {"success": True, "text": text, "verified": True}

        except CircuitBreakerTripped as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": f"评论异常: {type(exc).__name__}: {exc}"}

    # ---------- 关注（Follow）----------
    # 注意：这是「关注」按钮，不是「Connect / 发邀请」。两者是两套限额：
    # 关注不需要对方接受、不占邀请配额；邀请才是硬限制（成熟号约 100/周）。
    _FOLLOW_BTN_SELECTORS = [
        "button[aria-label^='关注']",
        "button[aria-label^='Follow']",
    ]
    # 点完之后按钮/文案会变成这些（中英双语）
    _FOLLOWED_MARKERS = (
        "取消关注", "Unfollow", "正在关注", "Following", "已关注",
    )
    _DEGREE_JS = """
    (el) => {
      const t = (el.innerText || '').slice(0, 320);
      let m = t.match(/(\\d)\\s*度/);
      if (m) return parseInt(m[1], 10);
      m = t.match(/(\\d)(st|nd|rd|th)/i);
      if (m) return parseInt(m[1], 10);
      return 0;
    }
    """

    def follow_target(self, page, index: int) -> dict:
        """读第 index 张卡片的关注信息：有没有关注按钮、作者是谁、是人还是公司。

        预检就用 _ACTOR_JS（而不是只认 /in/ 的 _AUTHOR_JS），这样关注门槛
        在点下去之前就知道对方是公司页，才能按公司策略单独判定。
        """
        try:
            card = self._card_locator(page, index)
        except Exception:
            return {"ok": False, "reason": "card_error"}
        button = self._first_in(card, self._FOLLOW_BTN_SELECTORS)
        actor: dict = {}
        try:
            actor = card.evaluate(self._ACTOR_JS) or {}
        except Exception:
            pass
        try:
            degree = int(card.evaluate(self._DEGREE_JS) or 0)
        except Exception:
            degree = 0
        kind = str(actor.get("kind") or "")
        raw_name = str(actor.get("name") or "").strip()
        name = raw_name.splitlines()[0].strip() if raw_name else ""
        # 卡片正文（职位/地区/公司）——关注前的行业过滤要用。
        # 2026-11-30 的教训：只按「简介里提到 sanitaryware」判对口，
        # 命中的几乎全是中国同行工厂，所以必须连地区一起看。
        try:
            card_text = (card.inner_text() or "")[:500]
        except Exception:
            card_text = ""
        return {
            "ok": button is not None,
            "has_button": button is not None,
            "target": name,
            "url": str(actor.get("url") or "").strip(),
            # 公司页没有「几度人脉」，取 0 是正常值而非异常
            "degree": degree if kind == "person" else 0,
            "kind": kind,
            "card_text": card_text,
        }

    def _wait_followed(self, page, card, timeout_s: float = 6.0) -> bool:
        """点完关注后回读按钮状态，确认真的生效（而不是只点了一下）。"""
        page_wait(page, 1500, jitter=0.3)
        deadline = time.monotonic() + timeout_s
        while True:
            blob = ""
            try:
                labels = card.evaluate(
                    "(el) => [...el.querySelectorAll('button')].map("
                    "b => (b.getAttribute('aria-label') || '') + '|' + (b.innerText || ''))"
                    ".join('§')"
                )
                blob = (card.inner_text()[:600] or "") + "§" + (labels or "")
            except Exception:
                blob = ""
            if any(mark in blob for mark in self._FOLLOWED_MARKERS):
                return True
            if time.monotonic() >= deadline:
                return False
            page_wait(page, 700, jitter=0.3)

    def follow_on_card(self, page, index: int) -> dict:
        """关注这张帖子的作者；不做 Connect / 不发邀请。"""
        try:
            cards = page.locator("div[role='listitem']")
            if index >= cards.count():
                return {"success": False, "error": f"卡片索引 {index} 超出范围"}
            card = self._card_locator(page, index)
            try:
                card.scroll_into_view_if_needed(timeout=5000)
                page_wait(page, 700, jitter=0.4)
            except Exception:
                pass

            button = self._first_in(card, self._FOLLOW_BTN_SELECTORS)
            if button is None:
                return {"success": False, "error": "没有关注按钮（可能已关注）"}

            label = ""
            try:
                label = (button.get_attribute("aria-label") or "").strip()
            except Exception:
                pass

            self.humanizer.human_click(button)
            if not self._wait_followed(page, card):
                shot = self.debug_shot(page, f"follow_not_confirmed_{index}")
                self.db.log(
                    self.name, "follow", "verify_failed",
                    {"target": label, "screenshot": shot,
                     "note": "点击关注后按钮状态未变，不计配额"},
                )
                return {
                    "success": False,
                    "error": "点击关注后状态未变，关注未生效",
                    "screenshot": shot,
                }

            url = ""
            degree = 0
            kind = ""
            name = ""
            try:
                actor = card.evaluate(self._ACTOR_JS) or {}
                url = str(actor.get("url") or "")
                kind = str(actor.get("kind") or "")
                name = str(actor.get("name") or "").splitlines()[0].strip() if actor.get("name") else ""
            except Exception:
                pass
            if kind == "person":
                try:
                    degree = int(card.evaluate(self._DEGREE_JS) or 0)
                except Exception:
                    degree = 0

            self.db.increment_quota(self.name, "follow")
            self.db.log(
                self.name, "follow", "success",
                {"target": label, "url": url, "degree": degree, "kind": kind, "author": name},
            )
            return {
                "success": True,
                "target": label,
                "url": url,
                "degree": degree,
                "kind": kind,
                "author": name,
            }

        except CircuitBreakerTripped as exc:
            return {"success": False, "error": str(exc)}
        except Exception as exc:
            return {"success": False, "error": f"关注异常: {type(exc).__name__}: {exc}"}

    # ---------- 主页预检（关注前先看一眼这个人是谁） ----------
    _UNFOLLOW_BTN_SELECTORS = [
        "button[aria-label^='取消关注']",
        "button[aria-label^='Unfollow']",
    ]

    def read_profile(self, page) -> dict:
        """读当前已打开页面的主页文本（不导航）。

        人脉搜索是"点进去再读"，此时已经在主页上，再 goto 一次等于白白刷新。
        """
        blocker = self.detect_blocker(page)
        if blocker:
            return {"ok": False, "error": blocker, "url": page.url}
        text = ""
        try:
            text = page.evaluate(
                "() => { const m = document.querySelector('main'); "
                "return m ? m.innerText : document.body.innerText; }"
            ) or ""
        except Exception:
            text = ""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return {
            "ok": bool(lines),
            "url": page.url,
            "name": lines[0] if lines else "",
            "text": text[:1200],
        }

    def open_person(self, page, index: int, timeout_s: float = 12.0) -> dict:
        """在人脉搜索结果里点开第 index 个人，返回 {ok, url}。

        为什么必须点而不是读 href：人脉搜索卡片里**没有任何 /in/ 链接**
        （2026-12-03 实测：整个卡片只有一个 <a href="https://www.linkedin.com/">），
        真实地址由 JS 跳转。真人也是点进去看，那就点。
        """
        try:
            card = self._card_locator(page, index)
        except Exception:
            return {"ok": False, "error": "card_error"}
        try:
            card.scroll_into_view_if_needed(timeout=5000)
            page_wait(page, 700, jitter=0.3)
        except Exception:
            pass
        link = None
        try:
            loc = card.locator("a").first
            if loc.count():
                link = loc
        except Exception:
            link = None
        if link is None:
            return {"ok": False, "error": "no_link_in_card"}
        prev = page.url
        self.humanizer.human_click(link)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            page_wait(page, 700, jitter=0.2)
            if "/in/" in page.url and page.url != prev:
                page_wait(page, 900, jitter=0.3)
                return {"ok": True, "url": page.url}
        return {"ok": False, "error": "not_navigated", "url": page.url}

    def profile_snapshot(self, page, url: str, wait_ms: int = 2200) -> dict:
        """打开某人主页，读回文本（名字/职位/地区/公司都在前几行）。

        为什么多走一步：搜索卡片上通常只有名字和职位，没有地区，
        「是不是中国同行」只能靠中文名猜。主页上有地区，判得准得多，
        这也正是真人点进去看一眼的动作。
        """
        try:
            page.goto(url, timeout=45000, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"打开主页失败: {type(exc).__name__}: {exc}"}
        page_wait(page, wait_ms, jitter=0.3)
        blocker = self.detect_blocker(page)
        if blocker:
            return {"ok": False, "error": blocker, "url": page.url}
        text = ""
        try:
            text = page.evaluate(
                "() => { const m = document.querySelector('main'); "
                "return m ? m.innerText : document.body.innerText; }"
            ) or ""
        except Exception:
            text = ""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return {
            "ok": bool(lines),
            "url": page.url,
            "name": lines[0] if lines else "",
            # 只取前 1200 字：够覆盖名字/职位/地区/当前公司，又不会被动态正文干扰
            "text": text[:1200],
        }

    def _name_follow_state(self, page, name: str) -> dict:
        """按「名字」找这个人的关注按钮，返回它当前的状态。

        为什么不靠 DOM 层级圈定范围：2026-12-03 实测主页上根本没有 h1，
        往上找 section 会一路退到整页，右栏广告和「推荐关注」的按钮都算进来，
        结果第一次试跑把广告主的公司页关注了。
        用名字匹配 aria-label（如「关注Rajeev Jain」「取消关注Rajeev Jain」）
        既精确又不受改版影响。
        """
        state = {"follow": None, "following": False, "label": ""}
        clean = (name or "").replace("'", "").replace('"', "").strip()
        if not clean:
            return state
        try:
            loc = page.locator(f"main button[aria-label*='{clean}']")
            total = min(loc.count(), 8)
        except Exception:
            return state
        for i in range(total):
            el = loc.nth(i)
            try:
                label = (el.get_attribute("aria-label") or "").strip()
                text = (el.inner_text() or "").strip()
            except Exception:
                continue
            blob = f"{label}|{text}"
            if label.startswith("取消关注") or label.startswith("Unfollow") or text in ("已关注", "正在关注", "Following"):
                state["following"] = True
                state["label"] = label or text
                return state
            if (label.startswith("关注") or label.startswith("Follow")) and state["follow"] is None:
                try:
                    if el.is_visible():
                        state["follow"] = el
                        state["label"] = label
                except Exception:
                    pass
        return state

    def _open_more_menu_and_find_follow(self, page, name: str) -> dict:
        """主页上的「关注」有时藏在「更多」下拉里，打开菜单再找一次。"""
        state = {"follow": None, "following": False, "label": ""}
        more = None
        for sel in (
            "main button[aria-label*='更多操作']",
            "main button[aria-label*='More actions']",
            "main button[aria-label*='更多']",
        ):
            loc = page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    more = loc
                    break
            except Exception:
                continue
        if more is None:
            return state
        try:
            self.humanizer.human_click(more)
        except Exception:
            return state
        page_wait(page, 1200, jitter=0.3)
        # 已经关注的人，菜单里是「取消关注」
        for sel in (
            "div[role='menuitem']:has-text('取消关注')",
            "div[role='menuitem']:has-text('Unfollow')",
        ):
            loc = page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    state["following"] = True
                    state["label"] = "取消关注(菜单)"
                    return state
            except Exception:
                continue
        for sel in (
            "div[role='menuitem']:has-text('关注')",
            "div[role='menuitem']:has-text('Follow')",
            "[role='menu'] button:has-text('关注')",
            "[role='menu'] button:has-text('Follow')",
        ):
            loc = page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    state["follow"] = loc
                    state["label"] = "关注(菜单)"
                    return state
            except Exception:
                continue
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return state

    def _menu_follow_marker(self, page) -> str:
        """打开「更多」菜单，看里面是「关注」还是「取消关注」，看完关掉菜单。

        2026-12-07 的坑：有些人（例如 Aquaa Innovations）主页上根本没有独立的
        关注按钮，关注动作是通过「更多 → 关注」完成的。点完之后按钮消失，
        按名字找按钮永远找不到，于是被误判成「状态未变」。
        这种情况只能看菜单里的文案。
        """
        more = None
        for sel in (
            "main button[aria-label*='更多操作']",
            "main button[aria-label*='More actions']",
            "main button[aria-label*='更多']",
        ):
            loc = page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    more = loc
                    break
            except Exception:
                continue
        if more is None:
            return ""
        try:
            self.humanizer.human_click(more)
        except Exception:
            return ""
        page_wait(page, 1000, jitter=0.3)
        state = ""
        for sel, val in (
            ("div[role='menuitem']:has-text('取消关注')", "following"),
            ("div[role='menuitem']:has-text('Unfollow')", "following"),
            ("div[role='menuitem']:has-text('关注')", "follow"),
            ("div[role='menuitem']:has-text('Follow')", "follow"),
        ):
            try:
                if page.locator(sel).first.count():
                    state = val
                    break
            except Exception:
                continue
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        page_wait(page, 600, jitter=0.2)
        return state

    def follow_on_profile(self, page, name: str = "") -> dict:
        """在当前已打开的主页上点关注（不做 Connect / 不发邀请）。"""
        state = self._name_follow_state(page, name)
        if state["following"]:
            return {"success": False, "error": "already_following", "target": name}
        button = state["follow"]
        if button is None:
            # 人脉搜索结果进来的人，主页上往往只给「加为好友」，
            # 「关注」藏在「更多」下拉里。打开菜单再找一次。
            state = self._open_more_menu_and_find_follow(page, name)
            if state["following"]:
                return {"success": False, "error": "already_following", "target": name}
            button = state["follow"]
        if button is None:
            return {"success": False, "error": "主页上没有这个人的关注按钮（可能只能加好友）", "target": name}

        label = state["label"]
        self.humanizer.human_click(button)

        # 验证：先按名字查按钮状态；查不到再打开「更多」菜单看文案。
        # 后者是 2026-12-07 补的：有些主页没有独立关注按钮，动作走菜单，
        # 点完按钮消失，只按名字找会一直判失败（Aquaa Innovations 就是这么丢的）。
        ok = False
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            page_wait(page, 1200, jitter=0.3)
            if self._name_follow_state(page, name)["following"]:
                ok = True
                break
        if not ok and self._menu_follow_marker(page) == "following":
            ok = True

        if not ok:
            shot = self.debug_shot(page, "follow_profile_not_confirmed")
            self.db.log(
                self.name, "follow", "verify_failed",
                {"target": label or name, "url": page.url, "screenshot": shot,
                 "note": "主页点击关注后按钮状态未变，不计配额"},
            )
            return {"success": False, "error": "主页点击关注后状态未变", "screenshot": shot}

        self.db.increment_quota(self.name, "follow")
        self.db.log(
            self.name, "follow", "success",
            {"target": label or name, "url": page.url, "kind": "person",
             "author": name, "via": "profile_precheck"},
        )
        return {"success": True, "target": label or name, "url": page.url,
                "author": name, "kind": "person", "via": "profile_precheck"}

    def profile_activity_url(self, profile_url: str) -> str:
        """把个人主页 URL 换成「动态」页 URL。"""
        url = str(profile_url or "").split("?")[0].rstrip("/")
        if not url:
            return ""
        if "/recent-activity" in url:
            return url
        return f"{url}/recent-activity/all/"

    def comment_on_latest_post(
        self,
        page,
        profile_url: str,
        text: str,
        base_text: str | None = None,
        max_cards: int = 3,
    ) -> dict:
        """打开对方「动态」页，对最新一条能评论的帖子留言。

        2026-12-07 加：三度人脉的主页大多只给「加为好友」、不给「关注」，
        这类人按只关注规则只能跳过——但评论不需要先建立关系，是唯一还能
        在他面前露脸的动作。个人动态页的帖子卡和信息流同构
        （div[role='listitem']），所以直接复用 comment_on_card 的那套
        「输入 → 提交 → 回读评论区」流程，不带第二套实现。
        """
        url = self.profile_activity_url(profile_url)
        if not url:
            return {"success": False, "error": "profile_url_missing"}
        try:
            page.goto(url, timeout=45000)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"动态页打不开：{exc}", "url": url}
        page_wait(page, 1800, jitter=0.4)
        total = self.wait_cards(page, timeout_s=12)
        if not total:
            self.debug_shot(page, "activity_no_cards")
            return {"success": False, "error": "动态页没有帖子", "url": url}

        tried: list[dict] = []
        for idx in range(min(total, max_cards)):
            post = ""
            try:
                post = self.post_text(page, idx)
            except Exception:  # noqa: BLE001
                pass
            res = self.comment_on_card(page, idx, text, base_text=base_text)
            tried.append(
                {"index": idx, "error": res.get("error"), "post": (post or "")[:80]}
            )
            if res.get("success"):
                res.update(
                    {
                        "url": url,
                        "post_index": idx,
                        "post_text": (post or "")[:200],
                    }
                )
                return res
            # 只有「这条没有评论按钮」才换下一条；输入框打不开或提交验证失败
            # 说明页面状态不对，继续连试只会把同一模板发得更乱。
            if "评论按钮" not in str(res.get("error") or ""):
                break
        return {
            "success": False,
            "error": "动态页上没有可评论的帖子",
            "url": url,
            "tried": tried,
        }

    _POST_TEXT_JS = """
    (el) => {
      const sels = ["[data-testid='expandable-text-box']", ".feed-shared-text",
                    ".feed-shared-update-v2__description", "[dir='ltr']"];
      for (const sel of sels) {
        for (const node of el.querySelectorAll(sel)) {
          // [dir='ltr'] 太泛：卡片里别人的评论也带这个属性，
          // 会抓到评论内容当正文。排除位于评论区里的候选节点。
          if (sel === "[dir='ltr']" &&
              node.closest("[class*='comment'], [data-testid*='comment']")) {
            continue;
          }
          const text = (node.innerText || '').trim();
          if (text.length > 20) return text.slice(0, 600);
        }
      }
      const body = (el.innerText || '').trim();
      return body.slice(0, 600);
    }
    """

    _PERMALINK_JS = """
    (el) => {
      const a = el.querySelector("a[href*='/feed/update/'], a[href*='/posts/']");
      return a ? (a.href || "") : "";
    }
    """

    def card_permalink(self, page, index: int) -> str:
        """取帖子详情页链接（转人工待办时用，人工可直接去那条帖子操作）。"""
        try:
            card = page.locator("div[role='listitem']").nth(index)
            return (card.evaluate(self._PERMALINK_JS) or "").strip()
        except Exception:
            return ""

    def post_text(self, page, index: int) -> str:
        """取帖子正文，供评论话题匹配使用。"""
        try:
            card = page.locator("div[role='listitem']").nth(index)
            return (card.evaluate(self._POST_TEXT_JS) or "").strip()
        except Exception:
            return ""

    def count_cards(self, page) -> int:
        try:
            return page.locator("div[role='listitem']").count()
        except Exception:
            return 0

    def wait_cards(self, page, timeout_s: float = 15.0) -> int:
        """等信息流/搜索结果真正把卡片渲染出来，返回卡片数。

        2026-11-26 10:11 和 11-27 10:43 两个上午时段都是 cards_found=0：
        页面 readyState 已经 complete，但结果卡还没插进 DOM，数一次就是 0，
        关注步骤整段空转。所以不能只数一次，要给它渲染时间；超时再刷新一次。
        """
        deadline = time.time() + timeout_s
        count = 0
        while time.time() < deadline:
            count = self.count_cards(page)
            if count > 0:
                return count
            page.wait_for_timeout(500)
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
        except Exception:
            return count
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            count = self.count_cards(page)
            if count > 0:
                return count
            page.wait_for_timeout(500)
        return count

    def find_commentable_index(
        self, page, start: int = 0, max_scan: int = 12
    ) -> int:
        """从 start 开始找到第一张"可评论"的卡片。

        信息流里会混入广告、推荐、系统提示卡，它们没有评论按钮，
        必须跳过，否则会误判为"未找到评论按钮"。
        """
        try:
            cards = page.locator("div[role='listitem']")
            total = cards.count()
        except Exception:
            return -1
        for i in range(start, min(total, start + max_scan)):
            card = cards.nth(i)
            try:
                # 广告 / 推广帖直接跳过
                if self._is_promoted(card):
                    continue
                if (
                    self._first_in(card, _COMMENT_BTN_SELECTORS) is not None
                    or self._first_in(card, _COMMENT_EDITOR_SELECTORS) is not None
                ):
                    return i
            except Exception:
                continue
        return -1
