from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ServerConfig
from app.database import Database
from app.mixer_service import MixerService
from app.path_service import PathService
from app.workspace_service import WorkspaceService


def generate_video(ffmpeg: Path, target: Path, color: str, tone: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return
    subprocess.run(
        [
            str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=360x640:d=0.8:r=24",
            "-f", "lavfi", "-i", f"sine=frequency={tone}:duration=0.8",
            "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(target),
        ],
        check=True,
    )


def main() -> int:
    config = ServerConfig.load(ROOT)
    qa_project = ROOT / "temp_test" / "workspace_render_project"
    generate_video(config.ffmpeg_path, qa_project / "01 开头" / "开头.mp4", "0x2864f0", 660)
    generate_video(config.ffmpeg_path, qa_project / "02 展示" / "展示.mp4", "0x16a66a", 880)

    database = Database(config.database_path)
    database.initialize()
    stored = database.server_setting("allowed_roots", list(config.allowed_roots))
    paths = PathService(stored if isinstance(stored, list) else list(config.allowed_roots), include_local_drives=True)
    workspace = WorkspaceService(
        database, paths, config.ffmpeg_path, config.ffprobe_path, config.base_dir
    )
    workspace.initialize()
    try:
        project = workspace.open_project(1, str(qa_project))
        if not project["scan"]["total"] and project["scan"]["status"] not in {"等待扫描", "扫描中"}:
            workspace.refresh_project(1, int(project["id"]))
        deadline = time.monotonic() + 60
        scan = workspace.scan_status(1, int(project["id"]))
        while (scan["running"] or scan["status"] in {"等待扫描", "扫描中"}) and time.monotonic() < deadline:
            time.sleep(0.2)
            scan = workspace.scan_status(1, int(project["id"]))
        detail = workspace.project_detail(1, int(project["id"]))
        for chapter in detail["chapters"]:
            workspace.update_chapter(
                1,
                chapter["id"],
                {
                    "pick_count": 1,
                    "pick_mode": "顺序",
                    "allow_repeat": False,
                    "rules": {
                        "mode": "无配音 固定素材数",
                        "distribution": "严格均衡",
                        "remove_audio": True,
                        "smart_duration": True,
                    },
                },
            )
        manifest = workspace.mix_manifest(1, str(qa_project))
        if not manifest or len(manifest["chapters"]) != 2:
            raise RuntimeError(f"工作台清单异常：{manifest}")
    finally:
        workspace.shutdown()

    output = ROOT / "output" / f"workspace-qa-{datetime.now():%Y%m%d-%H%M%S}"
    job_id = f"workspace-qa-{uuid.uuid4().hex[:8]}"
    progress_rows: list[dict] = []
    service = MixerService(config.ffmpeg_path, config.runtime_dir)
    result = service.run(
        job_id,
        {
            "project_path": str(qa_project),
            "output_path": str(output),
            "versions": 1,
            "width": 360,
            "height": 640,
            "fps": 24,
            "crf": 28,
            "random_seed": 42,
            "bgm_volume": 0.18,
            "bgm_same": True,
            "bgm_start_chapter": 1,
            "chapter_rules": {},
            "workspace_manifest": manifest,
        },
        threading.Event(),
        lambda text: None,
        lambda **values: progress_rows.append(values),
        1,
    )
    outputs = sorted(output.glob("*.mp4"))
    report = {
        "result": result,
        "manifest_chapters": len(manifest["chapters"]),
        "output_dir": str(output),
        "outputs": [str(item) for item in outputs],
        "output_sizes": [item.stat().st_size for item in outputs],
        "progress_events": len(progress_rows),
        "database": str(config.database_path),
        "runtime": str(config.runtime_dir),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if result.get("success") == 1 and len(outputs) == 1 else 2


if __name__ == "__main__":
    raise SystemExit(main())
