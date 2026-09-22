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

TEMP_ROOT = ROOT / "temp_test"
CACHE_ROOT = ROOT / "cache_test"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)
CACHE_ROOT.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TEMP", str(TEMP_ROOT))
os.environ.setdefault("TMP", str(TEMP_ROOT))
os.environ.setdefault("HF_HOME", str(CACHE_ROOT / "huggingface"))
os.environ.setdefault("TRANSFORMERS_CACHE", str(CACHE_ROOT / "transformers"))
os.environ.setdefault("XDG_CACHE_HOME", str(CACHE_ROOT))


def load_test_environment() -> None:
    """Load test-only backend secrets without exposing them to browser JavaScript or Git."""
    path = ROOT / ".env.test"
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("SMARTCUT_"):
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


load_test_environment()

import uvicorn

from app.config import ServerConfig
from app.database import Database


def health_ok(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and payload.get("ok") is True
    except Exception:
        return False


def main() -> int:
    config = ServerConfig.load(ROOT)
    if config.port == 8000:
        raise RuntimeError("测试版拒绝使用正式端口 8000")
    if health_ok(config.port):
        return 0

    server_log_dir = ROOT / "logs_test" / "server"
    server_log_dir.mkdir(parents=True, exist_ok=True)
    log_path = server_log_dir / "server.log"
    log_file = log_path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = log_file
    sys.stderr = log_file

    pid_file = ROOT / "runtime_test" / "server.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    (ROOT / "runtime_test" / "server_url.txt").write_text(
        f"http://127.0.0.1:{config.port}", encoding="utf-8"
    )

    def cleanup() -> None:
        try:
            if pid_file.exists() and pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass

    atexit.register(cleanup)
    print(
        f"\n[{datetime.now().astimezone().isoformat(timespec='seconds')}] "
        f"SmartCut 测试版启动，PID={os.getpid()}，ROOT={ROOT}"
    )

    config.ensure_directories()
    # Separate local service: model loads once and remains resident, while SmartCUT starts immediately.
    from app.tts_process import start as start_tts
    try:
        print("TTS:", start_tts(ROOT))
    except Exception as exc:
        print("TTS service could not start:", type(exc).__name__)
    Database(config.database_path).initialize(
        {
            "max_concurrent_jobs": config.max_concurrent_jobs,
            "ffmpeg_threads_per_job": config.ffmpeg_threads_per_job,
            "deployment_channel": "desktop-test",
        }
    )
    try:
        uvicorn.run(
            "app.main:app",
            host=config.host,
            port=config.port,
            log_level="info",
            access_log=True,
        )
    except Exception:
        print("SmartCut 测试版异常退出：", file=sys.stderr)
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
