from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ServerConfig:
    base_dir: Path
    database_path: Path
    log_dir: Path
    runtime_dir: Path
    ffmpeg_path: Path
    ffprobe_path: Path
    host: str
    port: int
    allowed_roots: tuple[str, ...]
    include_local_drives: bool
    session_hours: int
    max_concurrent_jobs: int
    ffmpeg_threads_per_job: int

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "ServerConfig":
        root = (base_dir or BASE_DIR).resolve()
        path = root / "server_config.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        allowed = tuple(str(item).strip() for item in data.get("allowed_roots", []) if str(item).strip())
        return cls(
            base_dir=root,
            database_path=root / str(data.get("database_path", "data/mixer_web.db")),
            log_dir=root / str(data.get("log_dir", "logs/jobs")),
            runtime_dir=root / str(data.get("runtime_dir", "runtime/jobs")),
            ffmpeg_path=root / str(data.get("ffmpeg_path", "ffmpeg.exe")),
            ffprobe_path=root / str(data.get("ffprobe_path", "ffprobe.exe")),
            host=str(data.get("host", "0.0.0.0")),
            port=max(1, min(65535, int(data.get("port", 8000)))),
            allowed_roots=allowed,
            include_local_drives=bool(data.get("include_local_drives", True)),
            session_hours=max(1, int(data.get("session_hours", 12))),
            max_concurrent_jobs=max(1, int(data.get("max_concurrent_jobs", 3))),
            ffmpeg_threads_per_job=max(1, int(data.get("ffmpeg_threads_per_job", 4))),
        )

    def ensure_directories(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
