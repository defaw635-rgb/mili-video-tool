from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path


def load_json(value: str) -> dict:
    try:
        payload = json.loads(value or "{}")
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an isolated SmartCut test database.")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    source = args.source.resolve()
    target = args.target.resolve()
    output = args.output.resolve()
    if target.exists():
        raise SystemExit(f"拒绝覆盖已存在的测试数据库：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)

    source_db = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    target_db = sqlite3.connect(target)
    try:
        source_db.backup(target_db)
        target_db.execute("DELETE FROM sessions")
        target_db.execute("UPDATE user_projects SET output_path=?", (str(output),))

        for row_id, raw in target_db.execute("SELECT id, settings_json FROM project_settings"):
            settings = load_json(raw)
            settings["requested_output_path"] = str(output)
            settings["output_path"] = str(output)
            target_db.execute(
                "UPDATE project_settings SET settings_json=? WHERE id=?",
                (json.dumps(settings, ensure_ascii=False), row_id),
            )

        material_output = output / "material"
        chapter_output = output / "chapters"
        split_output = output / "splits"
        for folder in (material_output, chapter_output, split_output):
            folder.mkdir(parents=True, exist_ok=True)
        for user_id, raw in target_db.execute("SELECT user_id, settings_json FROM material_user_settings"):
            settings = load_json(raw)
            settings["material_output_dir"] = str(material_output)
            settings["chapter_base_directory"] = str(chapter_output)
            split_settings = dict(settings.get("split_export_settings") or {})
            split_settings["output_directory"] = str(split_output)
            settings["split_export_settings"] = split_settings
            target_db.execute(
                "UPDATE material_user_settings SET settings_json=? WHERE user_id=?",
                (json.dumps(settings, ensure_ascii=False), user_id),
            )

        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for key, value in (
            ("max_concurrent_jobs", 1),
            ("ffmpeg_threads_per_job", 2),
            ("deployment_channel", "desktop-test"),
        ):
            target_db.execute(
                """INSERT INTO server_settings(key,value,updated_at) VALUES(?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, json.dumps(value, ensure_ascii=False), stamp),
            )
        target_db.commit()
        integrity = target_db.execute("PRAGMA integrity_check").fetchone()[0]
        users = target_db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        projects = target_db.execute("SELECT COUNT(*) FROM user_projects").fetchone()[0]
        print(json.dumps({"integrity": integrity, "users": users, "projects": projects}, ensure_ascii=False))
    finally:
        source_db.close()
        target_db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
