from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .database import Database, now_text
from .path_service import path_key


DEFAULT_SETTINGS = {
    "versions": 1,
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "crf": 6,
    "random_seed": None,
    "bgm_volume": 0.18,
    "bgm_same": True,
    "bgm_start_chapter": 1,
    "chapter_rules": {},
    "requested_output_path": str(Path(__file__).resolve().parent.parent / "output"),
}


class ProjectService:
    def __init__(self, database: Database):
        self.database = database

    def settings(self, user_id: int, project_path: str) -> dict[str, Any]:
        key = path_key(project_path)
        row = self.database.fetch_one(
            "SELECT settings_json FROM project_settings WHERE user_id=? AND project_key=?", (user_id, key)
        )
        data = {}
        if row:
            try:
                data = json.loads(row["settings_json"])
            except Exception:
                data = {}
        return {**DEFAULT_SETTINGS, **data, "chapter_rules": data.get("chapter_rules", {})}

    def save(self, user_id: int, project_path: str, output_path: str, settings: dict[str, Any]) -> None:
        key = path_key(project_path)
        stamp = now_text()
        name = Path(project_path).name or project_path
        payload = json.dumps(
            {**settings, "requested_output_path": output_path}, ensure_ascii=False
        )
        self.database.execute_many([
            (
                """INSERT INTO user_projects(user_id, project_name, project_path, project_key, output_path, last_used_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id, project_key) DO UPDATE SET project_name=excluded.project_name,
                   project_path=excluded.project_path, output_path=excluded.output_path, last_used_at=excluded.last_used_at""",
                (user_id, name, project_path, key, output_path, stamp),
            ),
            (
                """INSERT INTO project_settings(user_id, project_key, settings_json, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, project_key) DO UPDATE SET settings_json=excluded.settings_json,
                   updated_at=excluded.updated_at""",
                (user_id, key, payload, stamp),
            ),
        ])

    def recent(self, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
        return self.database.fetch_all(
            """SELECT project_name, project_path, output_path, last_used_at FROM user_projects
               WHERE user_id=? ORDER BY last_used_at DESC LIMIT ?""",
            (user_id, max(1, min(50, limit))),
        )

