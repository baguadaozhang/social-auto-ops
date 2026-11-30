"""把开机自启指向正在使用的副本（D:\\自动运营领英和fb）。

2026-11-30 早上发现：机器 11-29 22:03 重启后，开机自启拉起的是迁移前的旧副本
C:\\Users\\...\\WorkBuddy\\...\\social-auto，用的是旧 Chrome profile（已登出）。
结果 9222 上是个"没登录的 LinkedIn"，本项目排好的时段压根不会跑，
而看门狗只看"有没有 main.py daemon"还会判成健康。

这个脚本做两件事：
  1. 备份现有 LinkedIn-Auto.bat；
  2. 用 GBK + CRLF 重写（cmd.exe 按 ANSI 读批处理，中文路径必须 GBK）。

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

TEMPLATE = """@echo off
rem LinkedIn automation autostart - generated, points at the live copy
cd /d "{root}"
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

    if BAT.exists():
        bak = BAT.with_name(f"LinkedIn-Auto.bat.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(BAT, bak)
        print(f"backup: {bak}")

    text = TEMPLATE.format(root=ROOT, chrome=CHROME).replace("\n", "\r\n")
    BAT.write_bytes(text.encode("gbk"))
    print(f"written: {BAT} ({len(text.encode('gbk'))} bytes)")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
