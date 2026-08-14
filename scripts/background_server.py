from __future__ import annotations

import atexit
import json
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ServerConfig
from app.database import Database
from scripts.server_launcher import local_ipv4, main as run_uvicorn


def health_ok(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and payload.get("ok") is True
    except Exception:
        return False


def main() -> int:
    config = ServerConfig.load(ROOT)
    if health_ok(config.port):
        return 0

    server_log_dir = ROOT / "logs" / "server"
    server_log_dir.mkdir(parents=True, exist_ok=True)
    log_file = (server_log_dir / "server.log").open("a", encoding="utf-8", buffering=1)
    sys.stdout = log_file
    sys.stderr = log_file

    pid_file = ROOT / "runtime" / "server.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    (ROOT / "runtime" / "server_url.txt").write_text(
        f"http://{local_ipv4()}:{config.port}", encoding="utf-8"
    )

    def cleanup() -> None:
        try:
            if pid_file.exists() and pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass

    atexit.register(cleanup)
    print(f"\n[{datetime.now().astimezone().isoformat(timespec='seconds')}] Windows 后台服务启动，PID={os.getpid()}")

    config.ensure_directories()
    Database(config.database_path).initialize(
        {
            "max_concurrent_jobs": config.max_concurrent_jobs,
            "ffmpeg_threads_per_job": config.ffmpeg_threads_per_job,
        }
    )
    try:
        run_uvicorn()
    except Exception:
        print("后台服务器异常退出：", file=sys.stderr)
        import traceback

        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        cleanup()
        log_file.flush()
        log_file.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
