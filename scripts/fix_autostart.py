"""把开机自启指向正在使用的副本（D:\自动运营领英和fb）。

2026-11-30 早上发现：机器 11-29 22:03 重启后，开机自启拉起的是迁移前的旧副本
C:/Users/.../WorkBuddy/.../social-auto，用的是旧 Chrome profile（已登出）。
结果 9222 上是个"没登录的 LinkedIn"，本项目排好的时段压根不会跑，
而看门狗只看"有没有 main.py daemon"还会判成健康。

2026-12-08 补：先拉加速器，再等代理端口就绪，最后才开浏览器。
12-07 21:22 重启后没人管这一步——7897 不通，LinkedIn 把请求甩到一个
7KB 的空白 add-phone 页，整晚三个时段全被判成「账号要被手机验证」。

这个脚本做三件事：
  1. 备份现有 LinkedIn-Auto.bat；
  2. 用 GBK + CRLF 重写（cmd.exe 按 ANSI 读批处理，中文路径必须 GBK；
     goto/label 只有 CRLF 才可靠）；
  3. 打印写进去的内容，便于人工核对。

跑一次就够，重复跑只会再备份一次。
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

ROOT = Path(r"D:\自动运营领英和fb")
DROP = Path.home() / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
BAT = DROP / "LinkedIn-Auto.bat"
CHROME = Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe"
CLASH = Path(r"D:\加速器\Clash Verge\clash-verge.exe")

TEMPLATE = """@echo off
rem LinkedIn automation autostart - generated, points at the live copy
cd /d "{root}"
rem 2026-12-08: 先把加速器拉起来，等代理端口就绪再开浏览器。
rem 12-07 21:22 重启后没人管这一步：7897 不通，LinkedIn 把请求甩到
rem 空白 add-phone 页，整晚的时段全被判成「账号要被验证」。
tasklist /fi "imagename eq clash-verge.exe" | find /i "clash-verge.exe" >nul
if errorlevel 1 start "" "{clash}"
set /a n=0
:wait_proxy
set /a n+=1
netstat -an | findstr /c:"127.0.0.1:7897" | findstr /i LISTENING >nul 2>&1
if not errorlevel 1 goto proxy_ok
if %n% GEQ 20 goto proxy_ok
ping -n 2 127.0.0.1 >nul
goto wait_proxy
:proxy_ok
start "" "{chrome}" --remote-debugging-port=9222 --user-data-dir="{root}\\profiles\\linkedin" --no-first-run --no-default-browser-check --disable-blink-features=AutomationControlled "https://www.linkedin.com/feed/"
ping -n 9 127.0.0.1 >nul
start "" /min "{root}\\daemon_bg.bat"
"""


def main() -> int:
    if not ROOT.exists():
        print(f"ERROR project root missing: {ROOT}")
        return 1
    if not CHROME.exists():
        print(f"ERROR chrome missing: {CHROME}")
        return 1
    if not CLASH.exists():
        # 加速器换位置了也不该让开机自启整个失败，只提示
        print(f"WARN clash missing: {CLASH}（bat 里仍会尝试启动，找不到就算了）")

    if BAT.exists():
        bak = BAT.with_name(f"LinkedIn-Auto.bat.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(BAT, bak)
        print(f"backup: {bak}")

    text = TEMPLATE.format(root=ROOT, chrome=CHROME, clash=CLASH)
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    BAT.write_bytes(text.encode("gbk"))
    print(f"written: {BAT} ({len(text.encode('gbk'))} bytes)")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
