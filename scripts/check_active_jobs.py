from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


ACTIVE_STATUSES = ("\u51c6\u5907\u4e2d", "\u8fd0\u884c\u4e2d")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check_active_jobs.py DATABASE", file=sys.stderr)
        return 2
    database = Path(sys.argv[1])
    if not database.exists():
        print(0)
        return 0
    with sqlite3.connect(database) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN (?, ?)",
            ACTIVE_STATUSES,
        ).fetchone()[0]
    print(int(count))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

