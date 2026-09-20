from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ServerConfig
from app.database import Database
from app.path_service import PathService
from app.workspace_service import WorkspaceService


def main() -> int:
    parser = argparse.ArgumentParser(description="验证 SmartCut 测试版素材工作台扫描链路")
    parser.add_argument("project", type=Path)
    parser.add_argument("--user-id", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()

    config = ServerConfig.load(ROOT)
    database = Database(config.database_path)
    database.initialize()
    stored_roots = database.server_setting("allowed_roots", list(config.allowed_roots))
    roots = stored_roots if isinstance(stored_roots, list) else list(config.allowed_roots)
    paths = PathService(roots, include_local_drives=config.include_local_drives)
    workspace = WorkspaceService(
        database=database,
        paths=paths,
        ffmpeg_path=config.ffmpeg_path,
        ffprobe_path=config.ffprobe_path,
        base_dir=config.base_dir,
    )
    workspace.initialize()
    try:
        project = workspace.open_project(args.user_id, str(args.project))
        deadline = time.monotonic() + args.timeout
        scan = workspace.scan_status(args.user_id, int(project["id"]))
        while (scan["running"] or scan["status"] in {"等待扫描", "扫描中"}) and time.monotonic() < deadline:
            time.sleep(0.25)
            scan = workspace.scan_status(args.user_id, int(project["id"]))
        detail = workspace.project_detail(args.user_id, int(project["id"]))
        listed = 0
        for chapter in detail["chapters"]:
            listed += workspace.list_assets(args.user_id, chapter["id"], page_size=100)["total"]
        result = {
            "project": detail["name"],
            "scan": scan,
            "chapter_count": len(detail["chapters"]),
            "chapters": [
                {
                    "name": item["name"],
                    "visuals": item["visual_count"],
                    "audios": item["audio_count"],
                    "usable": item["enabled_visual_count"],
                }
                for item in detail["chapters"]
            ],
            "listed_assets": listed,
            "overview": detail["overview"],
            "database": str(config.database_path),
            "thumbnail_root": str(workspace.thumbnail_root),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if scan["status"] in {"失败", "扫描失败"} or not detail["chapters"]:
            return 2
        return 0
    finally:
        workspace.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
