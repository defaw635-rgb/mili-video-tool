from __future__ import annotations

import getpass
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auth import AuthService
from app.config import ServerConfig
from app.database import Database


def main() -> int:
    config = ServerConfig.load(ROOT)
    config.ensure_directories()
    database = Database(config.database_path)
    database.initialize({
        "max_concurrent_jobs": config.max_concurrent_jobs,
        "ffmpeg_threads_per_job": config.ffmpeg_threads_per_job,
    })
    auth = AuthService(database, config.session_hours)
    print("\n内容部批量混剪平台 · 创建管理员\n")
    username = input("请输入管理员用户名：").strip()
    password = getpass.getpass("请输入管理员密码（至少 8 位）：")
    confirmation = getpass.getpass("请再次输入密码：")
    if password != confirmation:
        print("两次输入的密码不一致，未创建账号。")
        return 1
    try:
        auth.create_user(username, password, is_admin=True)
    except ValueError as exc:
        print(f"创建失败：{exc}")
        return 1
    print(f"\n管理员“{username}”创建完成。现在可以双击 start_server.cmd 启动平台。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

