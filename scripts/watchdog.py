"""看门狗：检查 LinkedIn 自动化是否还活着，死了就拉起来。

2026-11-29 的教训：守护进程被 OOM 杀掉后，整整两天（11-28、11-29）
一条动作都没跑，而系统里只有「开机自启」，没有「运行中自愈」。
这个脚本补上后者，由 Windows 计划任务 LinkedIn-Auto-Watchdog 每小时跑一次。

检查两项：
  1. Chrome 调试端口 9222 是否在监听（没有就跑 start_chrome.bat）
  2. 是否存在 `main.py daemon` 的 python 进程（没有就跑 daemon_bg.bat）

每次运行都往 data/logs/watchdog.log 追加一行结论，便于事后核对
「到底是它自己活着，还是看门狗救回来的」。

设计原则：
  - 查不出结论时什么都不做（宁可不动，也不要起第二个守护进程）。
  - 任何异常都吞掉并记日志，绝不让计划任务报错堆积。
"""
from __future__ import annotations

import socket
import subprocess
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "logs" / "watchdog.log"
CREATE_NO_WINDOW = 0x08000000


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    # pythonw 下 sys.stdout 可能为 None，不让日志函数因此抛错
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001
        pass


def chrome_up(port: int = 9222, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def daemon_pids() -> list[int] | None:
    """返回 `main.py daemon` 的进程号；查询本身失败时返回 None（含义是「不知道」）。

    venv 里的 python.exe 只是转发器，真正干活的是它的子进程，
    所以这里可能返回两个 PID，只要非空就算活着。
    """
    ps = (
        "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | "
        "Where-Object { $_.CommandLine -match 'main\\.py' -and $_.CommandLine -match 'daemon' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR 查询进程失败：{type(exc).__name__}: {exc}")
        return None
    if proc.returncode != 0:
        log(f"ERROR 查询进程返回 {proc.returncode}：{(proc.stderr or '')[:200]}")
        return None
    return [int(x) for x in proc.stdout.split() if x.strip().isdigit()]


def launch(bat: str, note: str) -> None:
    path = ROOT / bat
    if not path.exists():
        log(f"ERROR 找不到 {bat}")
        return
    subprocess.Popen(
        ["cmd", "/c", "start", "", "/min", str(path)],
        cwd=str(ROOT),
        creationflags=CREATE_NO_WINDOW,
    )
    log(f"ACTION {note}：已启动 {bat}")


def main() -> int:
    try:
        pids = daemon_pids()
        if pids is None:
            log("SKIP 状态未知，本轮不动（避免起第二个守护进程）")
            return 0

        if not chrome_up():
            log("WARN Chrome 9222 未监听")
            launch("start_chrome.bat", "复活 Chrome")
        else:
            log("OK Chrome 9222 在监听")

        if pids:
            log(f"OK 守护进程存活 pids={pids}")
        else:
            log("DOWN 守护进程不在")
            launch("daemon_bg.bat", "复活守护进程")
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR 未预期异常：{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
