from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ServerConfig
from app.database import Database


def main() -> None:
    config = ServerConfig.load(ROOT)
    config.ensure_directories()
    database = Database(config.database_path)
    database.initialize({
        "max_concurrent_jobs": config.max_concurrent_jobs,
        "ffmpeg_threads_per_job": config.ffmpeg_threads_per_job,
    })
    print(f"数据库已就绪：{config.database_path}")


if __name__ == "__main__":
    main()
