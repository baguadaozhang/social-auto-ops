"""按业主要求清掉 2026-12-01 的「休息日」，并当场给今天排一个时段。

背景：skip_day_probability=0.1，11-30 08:22 规划次日时把 2026-12-01 滚成了休息日，
12-01 00:00 又把 2026-12-02 滚成休息日。业主选择「只清今天」。

做法：
  1. 先用 sqlite backup API 备份数据库（WAL 下不能直接 copy 文件）；
  2. 删掉 detail 里带 "2026-12-01" 的 plan_skip 日志行（has_plan_skip 就是靠它判的）；
  3. 调 DayPlanner.plan_day(today) 排班；若又滚出 skip，删掉再试（最多 3 次）——
     因为业主的意图很明确：今天要有动作；
  4. 打印排出来的时段。

不碰 2026-12-02：那天的休息日保留（业主选择让它继续休）。
"""
from __future__ import annotations

import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import Config  # noqa: E402
from src.database import Database  # noqa: E402
from src.scheduler import DayPlanner  # noqa: E402

TODAY = date.today().isoformat()
DB_PATH = ROOT / "data" / "social.db"


def backup() -> Path:
    dst = ROOT / "data" / f"social.db.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    src = sqlite3.connect(str(DB_PATH))
    out = sqlite3.connect(str(dst))
    with out:
        src.backup(out)
    out.close()
    src.close()
    return dst


def clear_skip(conn: sqlite3.Connection) -> int:
    cur = conn.execute(
        "DELETE FROM logs WHERE platform='linkedin' AND action='plan_skip' AND detail LIKE ?",
        (f'%"{TODAY}"%',),
    )
    conn.commit()
    return cur.rowcount


def main() -> int:
    print(f"backup -> {backup().name}")
    conn = sqlite3.connect(str(DB_PATH))
    print(f"deleted plan_skip rows: {clear_skip(conn)}")
    conn.close()

    cfg = Config.load()
    db = Database(cfg.path("storage.database", "./data/social.db"))
    planner = DayPlanner(cfg, db, "linkedin")

    created = []
    for attempt in range(1, 4):
        created = planner.plan_day(date.today())
        if created:
            break
        conn = sqlite3.connect(str(DB_PATH))
        n = clear_skip(conn)
        conn.close()
        print(f"attempt {attempt}: 又滚出休息日，已删除 {n} 行，重试")

    if not created:
        print("FAILED 三次都没排出来，需要人工看")
        return 1

    for s in created:
        print(f"session #{s['id']} at {s['planned_at']} actions={s['actions']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
