"""看门狗：检查 LinkedIn 自动化是否还活着，死了就拉起来。

由 Windows 计划任务 LinkedIn-Auto-Watchdog 每小时跑一次。

两项检查，外加一条身份校验：

  1. Chrome 调试端口 9222 是否在监听；监听它的那个 Chrome 用的是不是
     **本项目的 profile**（`<root>/profiles/linkedin`）。用错了 profile
     就杀掉那个自动化实例，用 start_chrome.bat 重新开。
  2. `main.py daemon` 进程是否存在，而且必须**属于本项目**。
  3. 顺手看 9222 上的 LinkedIn 标签页：若只剩 /login，说明登录态掉了，
     记 WARN（不自动登录——密码登录交给人工，避免触发风控）。

为什么第 2 项要校验归属：2026-11-30 早上发现机器重启后，开机自启指向的是
迁移前的旧副本 `C:\\Users\\...\\WorkBuddy\\...\\social-auto`，起来的守护进程
只会在旧 profile 里"逛街"，而本项目排的 09:24 时段永远不会跑。只看
"有没有 main.py daemon 进程"会把这种情况判成健康——所以必须核对进程属于谁。

设计原则：
  - 查不出结论时什么都不做（宁可不动，也不要起第二个守护进程）。
  - 任何异常都吞掉并记日志，绝不让计划任务报错堆积。
"""
from __future__ import annotations

import json
import socket
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "logs" / "watchdog.log"
PROFILE = ROOT / "profiles" / "linkedin"
PORT = 9222
# 加速器混合端口 + 可执行文件。2026-12-08 加：没有代理时 LinkedIn 会返回
# 一个空白的 add-phone 壳（7KB HTML、0 个控件），任务全被判成「账号被要求
# 手机验证」——而真正的修法只是把加速器拉起来。12-07 21:22 重启后没人管
# 这一步，白等了 11 小时才发现。
PROXY_PORT = 7897
CLASH = Path(r"D:\加速器\Clash Verge\clash-verge.exe")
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


def port_open(port: int = PORT, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _ps_json(script: str):
    """跑一段 PowerShell，把输出当 JSON 解析；失败返回 None。

    先强制输出 UTF-8：默认控制台是 GBK，命令行里带中文路径会被解成乱码，
    中文路径的「属于本项目」比对就会永远失败。
    """
    prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", prefix + script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR PowerShell 失败：{type(exc).__name__}: {exc}")
        return None
    if proc.returncode != 0:
        log(f"ERROR PowerShell 返回 {proc.returncode}：{(proc.stderr or '')[:160]}")
        return None
    text = (proc.stdout or "").strip()
    if not text:
        return []
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        log(f"ERROR 解析 PowerShell 输出失败：{text[:160]}")
        return None


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def chrome_processes() -> list[dict] | None:
    script = (
        "Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -like '*remote-debugging-port=9222*' } | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    data = _ps_json(script)
    return None if data is None else _as_list(data)


def kill_pids(pids: list[int]) -> None:
    if not pids:
        return
    script = "Stop-Process -Id " + ",".join(str(p) for p in pids) + " -Force -ErrorAction SilentlyContinue"
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=CREATE_NO_WINDOW,
    )


def our_chrome(procs: list[dict]) -> list[int]:
    """返回用本项目 profile 起的那批 Chrome PID。"""
    key = str(PROFILE).lower()
    out = []
    for p in procs:
        cmd = (p.get("CommandLine") or "").lower()
        if "--user-data-dir=" in cmd and key in cmd:
            out.append(int(p["ProcessId"]))
    return out


def daemon_pids_with_ancestry() -> list[int]:
    """返回属于本项目（或祖先命令行里带本项目路径）的 `main.py daemon` PID。

    venv 里的 python.exe 只是转发器，真正干活的是它的子进程，
    父进程命令行里带项目路径，所以两层都认。
    """
    script = (
        "$all = Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine; "
        "$all | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'main\\.py' "
        "-and $_.CommandLine -match 'daemon' } | "
        "ForEach-Object { "
        "  $p = $_; $pid2 = $p.ProcessId; "
        "  $chain = @(); "
        "  for ($i = 0; $i -lt 3 -and $pid2; $i++) { "
        "    $cur = $all | Where-Object { $_.ProcessId -eq $pid2 } | Select-Object -First 1; "
        "    if (-not $cur) { break }; "
        "    $chain += ($cur.CommandLine + ' | ' + $cur.Name); "
        "    $pid2 = $cur.ParentProcessId; "
        "  }; "
        "  [pscustomobject]@{ Pid = $p.ProcessId; Chain = ($chain -join ' || ') } "
        "} | ConvertTo-Json -Compress"
    )
    data = _ps_json(script)
    if data is None:
        return None
    key = str(ROOT).lower()
    pids = []
    for item in _as_list(data):
        chain = (item.get("Chain") or "").lower()
        if key in chain:
            pids.append(int(item["Pid"]))
    return pids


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


def linkedin_tabs() -> list[dict] | None:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{PORT}/json/list", timeout=5
        ) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        log(f"WARN 读取 9222 标签页失败：{type(exc).__name__}: {exc}")
        return None
    return [t for t in data if t.get("type") == "page"]


def main() -> int:
    try:
        # ---------- 0. 代理 ----------
        # 放在最前面：代理不通的话，后面 Chrome 和守护进程都"活着"，
        # 但每个时段都会撞上空白页，一天的时段全废。
        if port_open(PROXY_PORT, timeout=1.0):
            log(f"OK 代理 {PROXY_PORT} 在监听")
        else:
            log(f"DOWN 代理 {PROXY_PORT} 没在监听（LinkedIn 会返回空白页）")
            if CLASH.exists():
                try:
                    subprocess.Popen(
                        [str(CLASH)],
                        close_fds=True,
                        # DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB：
                        # 计划任务把每次运行塞进一个作业对象，任务一结束
                        # 就把所有子孙进程清掉——12-08 18:00~22:00 每小时
                        # 都出现一轮「DOWN → 启动 → 就绪」，正是因为上一轮
                        # 拉起的加速器被执行器的清理顺手带走了。
                        creationflags=0x00000008 | 0x01000000,
                    )
                    log(f"LAUNCH 加速器 {CLASH.name}")
                except Exception as exc:  # noqa: BLE001
                    log(f"WARN 加速器启动失败：{type(exc).__name__}: {exc}")
                for _ in range(25):
                    time.sleep(1)
                    if port_open(PROXY_PORT, timeout=0.6):
                        log(f"OK 代理 {PROXY_PORT} 已就绪")
                        break
                else:
                    log(f"WARN 加速器已拉起但 {PROXY_PORT} 仍不通，需人工检查节点/开关")
            else:
                log(f"WARN 找不到加速器可执行文件：{CLASH}")

        # ---------- 1. Chrome ----------
        procs = chrome_processes()
        if procs is None:
            log("SKIP Chrome 状态未知，本轮不动")
            return 0

        if not procs:
            if port_open():
                log(f"WARN 9222 在监听但查不到 Chrome 进程（可能是别的程序占用）")
            else:
                log("DOWN Chrome 9222 不在")
                launch("start_chrome.bat", "复活 Chrome")
        else:
            mine = our_chrome(procs)
            if mine:
                log(f"OK Chrome 9222 用的是本项目 profile（{len(mine)} 个进程）")
            else:
                stale = [int(p["ProcessId"]) for p in procs]
                log(f"WARN 9222 上的 Chrome 不是本项目 profile（pids={stale}），换成本项目的")
                kill_pids(stale)
                import time as _t

                _t.sleep(3)
                launch("start_chrome.bat", "用本项目 profile 重开 Chrome")

        # ---------- 2. 登录态（只看标签页，不碰浏览器） ----------
        tabs = linkedin_tabs()
        if tabs is not None:
            li = [t for t in tabs if "linkedin.com" in (t.get("url") or "")]
            if li and all("/login" in (t.get("url") or "") for t in li):
                log("WARN 9222 上的 LinkedIn 标签页停在 /login，登录态疑似失效，需人工登录")
            elif li:
                log(f"OK LinkedIn 标签页 {len(li)} 个，未见登录墙")

        # ---------- 3. 守护进程 ----------
        pids = daemon_pids_with_ancestry()
        if pids is None:
            log("SKIP 守护进程状态未知，本轮不动（避免起第二个守护进程）")
            return 0
        if pids:
            log(f"OK 守护进程存活 pids={pids}")
        else:
            others = daemon_pids_any()
            if others:
                log(f"WARN 发现别处的 main.py daemon（pids={others}），不是本项目，忽略")
            log("DOWN 本项目守护进程不在")
            launch("daemon_bg.bat", "复活守护进程")
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR 未预期异常：{type(exc).__name__}: {exc}")
    return 0


def daemon_pids_any() -> list[int]:
    """任意路径下的 `main.py daemon`，仅用于日志里说明「别处也有一个」。"""
    script = (
        "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | "
        "Where-Object { $_.CommandLine -match 'main\\.py' -and $_.CommandLine -match 'daemon' } | "
        "Select-Object -ExpandProperty ProcessId | ConvertTo-Json -Compress"
    )
    data = _ps_json(script)
    if data is None:
        return []
    return [int(x) for x in _as_list(data)]


if __name__ == "__main__":
    raise SystemExit(main())
