from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping

from .database import Database, now_text


COPYWRITING_SCHEMA = """
CREATE TABLE IF NOT EXISTS copy_projects (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    original_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '拆解中',
    current_step INTEGER NOT NULL DEFAULT 2,
    settings_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS copy_segments (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES copy_projects(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL,
    name TEXT NOT NULL,
    original_text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, sort_order)
);
CREATE TABLE IF NOT EXISTS copy_versions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES copy_projects(id) ON DELETE CASCADE,
    version_number INTEGER NOT NULL,
    name TEXT NOT NULL,
    version_type TEXT NOT NULL,
    is_locked INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '待编辑',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, version_number)
);
CREATE TABLE IF NOT EXISTS copy_version_segments (
    version_id TEXT NOT NULL REFERENCES copy_versions(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL REFERENCES copy_segments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(version_id, segment_id)
);
CREATE TABLE IF NOT EXISTS copy_version_segment_history (
    id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES copy_versions(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL REFERENCES copy_segments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS copy_tasks (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES copy_projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '等待中',
    progress REAL NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    parameters_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS copy_voice_outputs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES copy_projects(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES copy_versions(id) ON DELETE CASCADE,
    segment_id TEXT NOT NULL REFERENCES copy_segments(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    voice_id TEXT NOT NULL,
    speed REAL NOT NULL,
    audio_path TEXT NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(version_id, segment_id)
);
CREATE TABLE IF NOT EXISTS copy_mix_syncs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES copy_projects(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES copy_versions(id) ON DELETE CASCADE,
    mix_project_id INTEGER,
    mix_project_path TEXT NOT NULL,
    source_project_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, version_id)
);
CREATE INDEX IF NOT EXISTS idx_copy_projects_user_updated ON copy_projects(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_copy_tasks_user_created ON copy_tasks(user_id, created_at DESC);
"""


def _json(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(str(value or ""))
    except Exception:
        return fallback


def safe_name(value: str, fallback: str = "文案项目", limit: int = 50) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip().rstrip(". ")
    return (text or fallback)[:limit].rstrip(". ")


def split_copy_text(value: str) -> list[str]:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    rows = [part.strip() for part in re.split(r"\n+", text) if part.strip()]
    if len(rows) == 1:
        rows = [part.strip() for part in re.split(r"(?<=[。！？!?；;])", text) if part.strip()]
    return rows


class CopywritingNotFoundError(LookupError):
    pass


class CopywritingService:
    def __init__(self, database: Database, output_root: Path):
        self.database = database
        self.output_root = Path(output_root)

    def initialize(self) -> None:
        self.output_root.mkdir(parents=True, exist_ok=True)
        with self.database.connection() as connection:
            connection.executescript(COPYWRITING_SCHEMA)

    def _project(self, user_id: int, project_id: str) -> dict[str, Any]:
        row = self.database.fetch_one("SELECT * FROM copy_projects WHERE id=? AND user_id=?", (str(project_id), int(user_id)))
        if not row:
            raise CopywritingNotFoundError("文案项目不存在。")
        return row

    def list_projects(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return self.database.fetch_all(
            """SELECT p.*,COUNT(s.id) AS segment_count FROM copy_projects p
               LEFT JOIN copy_segments s ON s.project_id=p.id WHERE p.user_id=?
               GROUP BY p.id ORDER BY p.updated_at DESC LIMIT ?""",
            (int(user_id), max(1, min(200, int(limit)))),
        )

    def create_project(self, user_id: int, title: str, original_text: str) -> dict[str, Any]:
        title = str(title or "").strip() or "未命名文案"
        text = str(original_text or "").strip()
        project_id = uuid.uuid4().hex
        stamp = now_text()
        settings = {
            "rewrite_style": "生活化、亲切自然", "audience": "普通消费者",
            "length_mode": "接近原文（±20%）", "voice_id": "", "speed": 1.0,
            "tts_style": "douyin_ecommerce_natural", "gap_ms": 150, "tts_engine": "cosyvoice",
            "voice_output_root": str(self.output_root),
            "rewrite_outdated": False, "voice_outdated": False,
        }
        self.database.execute(
            "INSERT INTO copy_projects(id,user_id,title,original_text,settings_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (project_id, int(user_id), title[:120], text, json.dumps(settings, ensure_ascii=False), stamp, stamp),
        )
        segments = split_copy_text(text) or [""]
        for order, segment_text in enumerate(segments, 1):
            segment_id = uuid.uuid4().hex
            name = safe_name(segment_text, f"分镜{order}", 16)
            self.database.execute(
                "INSERT INTO copy_segments(id,project_id,sort_order,name,original_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (segment_id, project_id, order, name, segment_text, stamp, stamp),
            )
        for number in range(1, 4):
            version_id = uuid.uuid4().hex
            self.database.execute(
                "INSERT INTO copy_versions(id,project_id,version_number,name,version_type,is_locked,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (version_id, project_id, number, f"版本{number}", "original" if number == 1 else "ai", 1 if number == 1 else 0, "原版已保留" if number == 1 else "待改写", stamp, stamp),
            )
            for segment in self.database.fetch_all("SELECT id,original_text FROM copy_segments WHERE project_id=? ORDER BY sort_order", (project_id,)):
                self.database.execute("INSERT INTO copy_version_segments(version_id,segment_id,text,updated_at) VALUES(?,?,?,?)", (version_id, segment["id"], segment["original_text"], stamp))
        created = self.get_project(user_id, project_id)
        self.write_project_files(user_id, project_id)
        return created

    def duplicate_project(self, user_id: int, project_id: str) -> dict[str, Any]:
        source = self.get_project(user_id, project_id)
        duplicate = self.create_project(user_id, f"{source['title']} - 副本", source["original_text"])
        duplicate = self.replace_segments(user_id, duplicate["id"], source["segments"])
        for source_version, target_version in zip(source["versions"][1:], duplicate["versions"][1:]):
            for source_cell, target_cell in zip(source_version["segments"], target_version["segments"]):
                self.update_version_segment(user_id, target_version["id"], target_cell["segment_id"], source_cell["text"])
        self.update_project(
            user_id, duplicate["id"],
            {"current_step": source["current_step"], "status": "已复制", "settings": source["settings"]},
        )
        self.write_project_files(user_id, duplicate["id"])
        return self.get_project(user_id, duplicate["id"])

    def get_project(self, user_id: int, project_id: str) -> dict[str, Any]:
        project = self._project(user_id, project_id)
        project["settings"] = _json(project.pop("settings_json", "{}"), {})
        project["settings"].setdefault("voice_output_root", str(self.output_root))
        project["segments"] = self.database.fetch_all("SELECT * FROM copy_segments WHERE project_id=? ORDER BY sort_order", (project_id,))
        versions = self.database.fetch_all("SELECT * FROM copy_versions WHERE project_id=? ORDER BY version_number", (project_id,))
        for version in versions:
            version["is_locked"] = bool(version["is_locked"])
            version["segments"] = self.database.fetch_all(
                """SELECT s.id AS segment_id,s.sort_order,s.name,v.text,v.updated_at,
                   (SELECT COUNT(*) FROM copy_version_segment_history h
                    WHERE h.version_id=v.version_id AND h.segment_id=v.segment_id) AS history_count
                   FROM copy_segments s JOIN copy_version_segments v ON v.segment_id=s.id
                   WHERE s.project_id=? AND v.version_id=? ORDER BY s.sort_order""",
                (project_id, version["id"]),
            )
        project["versions"] = versions
        project["voice_outputs"] = self.database.fetch_all("SELECT * FROM copy_voice_outputs WHERE project_id=? ORDER BY version_id,segment_id", (project_id,))
        project["syncs"] = self.database.fetch_all("SELECT * FROM copy_mix_syncs WHERE project_id=? ORDER BY updated_at DESC", (project_id,))
        return project

    def update_project(self, user_id: int, project_id: str, changes: Mapping[str, Any]) -> dict[str, Any]:
        project = self._project(user_id, project_id)
        fields: list[str] = []
        values: list[Any] = []
        if "title" in changes:
            title = str(changes.get("title") or "").strip()
            if not title:
                raise ValueError("项目标题不能为空。")
            fields.append("title=?")
            values.append(title[:120])
        if "current_step" in changes:
            fields.append("current_step=?")
            values.append(max(1, min(5, int(changes["current_step"]))))
        if "status" in changes:
            fields.append("status=?")
            values.append(str(changes["status"])[:30])
        if "settings" in changes:
            settings = _json(project.get("settings_json"), {})
            settings.update(dict(changes.get("settings") or {}))
            fields.append("settings_json=?")
            values.append(json.dumps(settings, ensure_ascii=False))
        if fields:
            fields.append("updated_at=?")
            values.append(now_text())
            values.append(project_id)
            self.database.execute(f"UPDATE copy_projects SET {','.join(fields)} WHERE id=?", tuple(values))
        result = self.get_project(user_id, project_id)
        self.write_project_files(user_id, project_id)
        return result

    def delete_project(self, user_id: int, project_id: str) -> bool:
        self._project(user_id, project_id)
        self.database.execute("DELETE FROM copy_projects WHERE id=?", (project_id,))
        return True

    def replace_segments(self, user_id: int, project_id: str, values: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        self._project(user_id, project_id)
        incoming = list(values)
        if not incoming:
            raise ValueError("至少保留一条分镜。")
        existing = {row["id"]: row for row in self.database.fetch_all("SELECT * FROM copy_segments WHERE project_id=?", (project_id,))}
        before = [(row["id"], int(row["sort_order"]), row["name"], row["original_text"]) for row in sorted(existing.values(), key=lambda item: int(item["sort_order"]))]
        versions = self.database.fetch_all("SELECT id,version_number FROM copy_versions WHERE project_id=?", (project_id,))
        original_version = next(row for row in versions if int(row["version_number"]) == 1)
        keep: list[str] = []
        stamp = now_text()
        for order, item in enumerate(incoming, 1):
            segment_id = str(item.get("id") or "")
            if segment_id not in existing:
                segment_id = uuid.uuid4().hex
            name = safe_name(str(item.get("name") or ""), f"分镜{order}", 30)
            text = str(item.get("original_text") if item.get("original_text") is not None else item.get("text") or "").strip()
            if segment_id in existing:
                self.database.execute("UPDATE copy_segments SET sort_order=?,name=?,original_text=?,updated_at=? WHERE id=?", (order + 10000, name, text, stamp, segment_id))
            else:
                self.database.execute("INSERT INTO copy_segments(id,project_id,sort_order,name,original_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (segment_id, project_id, order + 10000, name, text, stamp, stamp))
                for version in versions:
                    self.database.execute("INSERT INTO copy_version_segments(version_id,segment_id,text,updated_at) VALUES(?,?,?,?)", (version["id"], segment_id, text, stamp))
            self.database.execute(
                """INSERT INTO copy_version_segments(version_id,segment_id,text,updated_at) VALUES(?,?,?,?)
                   ON CONFLICT(version_id,segment_id) DO UPDATE SET text=excluded.text,updated_at=excluded.updated_at""",
                (original_version["id"], segment_id, text, stamp),
            )
            keep.append(segment_id)
        for segment_id in set(existing) - set(keep):
            self.database.execute("DELETE FROM copy_segments WHERE id=?", (segment_id,))
        for order, segment_id in enumerate(keep, 1):
            self.database.execute("UPDATE copy_segments SET sort_order=? WHERE id=?", (order, segment_id))
        after = [(segment_id, order, safe_name(str(incoming[order - 1].get("name") or ""), f"分镜{order}", 30), str(incoming[order - 1].get("original_text") if incoming[order - 1].get("original_text") is not None else incoming[order - 1].get("text") or "").strip()) for order, segment_id in enumerate(keep, 1)]
        settings = _json(self._project(user_id, project_id).get("settings_json"), {})
        if before != after:
            settings.update({"rewrite_outdated": True, "voice_outdated": True})
        self.database.execute("UPDATE copy_projects SET settings_json=?,status='已拆解',updated_at=? WHERE id=?", (json.dumps(settings, ensure_ascii=False), stamp, project_id))
        result = self.get_project(user_id, project_id)
        self.write_project_files(user_id, project_id)
        return result

    def update_version_segment(self, user_id: int, version_id: str, segment_id: str, text: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT v.*,p.user_id FROM copy_versions v JOIN copy_projects p ON p.id=v.project_id
               WHERE v.id=? AND p.user_id=?""", (version_id, int(user_id)),
        )
        if not row:
            raise CopywritingNotFoundError("文案版本不存在。")
        if bool(row["is_locked"]):
            raise ValueError("原版已锁定，请在拆解步骤修改原文。")
        if not self.database.fetch_one("SELECT id FROM copy_segments WHERE id=? AND project_id=?", (segment_id, row["project_id"])):
            raise CopywritingNotFoundError("分镜不存在。")
        stamp = now_text()
        previous = self.database.fetch_one("SELECT text FROM copy_version_segments WHERE version_id=? AND segment_id=?", (version_id, segment_id))
        if previous and previous["text"] != str(text or "").strip():
            self.database.execute(
                "INSERT INTO copy_version_segment_history(id,version_id,segment_id,text,created_at) VALUES(?,?,?,?,?)",
                (uuid.uuid4().hex, version_id, segment_id, previous["text"], stamp),
            )
        self.database.execute(
            """INSERT INTO copy_version_segments(version_id,segment_id,text,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(version_id,segment_id) DO UPDATE SET text=excluded.text,updated_at=excluded.updated_at""",
            (version_id, segment_id, str(text or "").strip(), stamp),
        )
        self.database.execute("UPDATE copy_versions SET status='已编辑',updated_at=? WHERE id=?", (stamp, version_id))
        project = self._project(user_id, row["project_id"])
        settings = _json(project.get("settings_json"), {})
        settings["voice_outdated"] = True
        self.database.execute("UPDATE copy_projects SET settings_json=?,updated_at=? WHERE id=?", (json.dumps(settings, ensure_ascii=False), stamp, row["project_id"]))
        result = self.get_project(user_id, row["project_id"])
        self.write_project_files(user_id, row["project_id"])
        return result

    def restore_previous_version_segment(self, user_id: int, version_id: str, segment_id: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT v.project_id,v.is_locked FROM copy_versions v JOIN copy_projects p ON p.id=v.project_id
               WHERE v.id=? AND p.user_id=?""", (version_id, int(user_id)),
        )
        if not row:
            raise CopywritingNotFoundError("文案版本不存在。")
        if bool(row["is_locked"]):
            raise ValueError("原版已锁定。")
        history = self.database.fetch_one(
            """SELECT id,text FROM copy_version_segment_history
               WHERE version_id=? AND segment_id=? ORDER BY rowid DESC LIMIT 1""",
            (version_id, segment_id),
        )
        if not history:
            raise ValueError("当前单元格没有可恢复的历史版本。")
        result = self.update_version_segment(user_id, version_id, segment_id, history["text"])
        self.database.execute("DELETE FROM copy_version_segment_history WHERE id=?", (history["id"],))
        return result

    def version(self, user_id: int, project_id: str, version_id: str) -> dict[str, Any]:
        self._project(user_id, project_id)
        project = self.get_project(user_id, project_id)
        result = next((item for item in project["versions"] if item["id"] == version_id), None)
        if not result:
            raise CopywritingNotFoundError("文案版本不存在。")
        return result

    def create_task(self, user_id: int, project_id: str, kind: str, parameters: Mapping[str, Any]) -> str:
        self._project(user_id, project_id)
        active = self.database.fetch_one("SELECT id FROM copy_tasks WHERE project_id=? AND kind=? AND status IN ('等待中','处理中')", (project_id, kind))
        if active:
            raise RuntimeError(f"已有正在执行的{kind}任务，请勿重复提交。")
        task_id = uuid.uuid4().hex
        stamp = now_text()
        self.database.execute(
            "INSERT INTO copy_tasks(id,user_id,project_id,kind,parameters_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (task_id, int(user_id), project_id, kind, json.dumps(dict(parameters), ensure_ascii=False), stamp, stamp),
        )
        return task_id

    def update_task(self, task_id: str, **changes: Any) -> None:
        allowed = {"status", "progress", "message", "result_json", "error_message", "cancel_requested", "started_at", "finished_at"}
        fields: list[str] = []
        values: list[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            fields.append(f"{key}=?")
            values.append(json.dumps(value, ensure_ascii=False) if key == "result_json" and not isinstance(value, str) else value)
        if fields:
            fields.append("updated_at=?")
            values.extend([now_text(), task_id])
            self.database.execute(f"UPDATE copy_tasks SET {','.join(fields)} WHERE id=?", tuple(values))

    def task(self, user_id: int, task_id: str) -> dict[str, Any]:
        row = self.database.fetch_one("SELECT * FROM copy_tasks WHERE id=? AND user_id=?", (task_id, int(user_id)))
        if not row:
            raise CopywritingNotFoundError("任务不存在。")
        row["parameters"] = _json(row.pop("parameters_json", "{}"), {})
        row["result"] = _json(row.pop("result_json", "{}"), {})
        return row

    def tasks(self, user_id: int, project_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM copy_tasks WHERE user_id=?"
        params: list[Any] = [int(user_id)]
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        rows = self.database.fetch_all(sql, tuple(params))
        for row in rows:
            row["parameters"] = _json(row.pop("parameters_json", "{}"), {})
            row["result"] = _json(row.pop("result_json", "{}"), {})
        return rows

    def project_directory(self, user_id: int, project_id: str) -> Path:
        project = self._project(user_id, project_id)
        settings = _json(project.get("settings_json"), {})
        output_root = Path(str(settings.get("voice_output_root") or self.output_root))
        path = output_root / f"{safe_name(project['title'])}_{project_id[:8]}"
        if not path.exists():
            for marker in output_root.glob(f"*_{project_id[:8]}/project.json"):
                try:
                    saved = json.loads(marker.read_text(encoding="utf-8"))
                    if str(saved.get("id")) == str(project_id):
                        return marker.parent
                except (OSError, ValueError):
                    continue
        path.mkdir(parents=True, exist_ok=True)
        return path

    def version_directory(self, user_id: int, project_id: str, version: Mapping[str, Any]) -> Path:
        project = self._project(user_id, project_id)
        path = self.project_directory(user_id, project_id) / f"{safe_name(project['title'])}_V{int(version['version_number'])}"
        if not path.exists():
            existing = [item for item in path.parent.glob(f"*_V{int(version['version_number'])}") if item.is_dir()]
            if len(existing) == 1:
                return existing[0]
        path.mkdir(parents=True, exist_ok=True)
        return path

    def combined_directory(self, user_id: int, project_id: str) -> Path:
        project = self._project(user_id, project_id)
        path = self.project_directory(user_id, project_id) / f"{safe_name(project['title'])}_多版本混剪"
        if not path.exists():
            existing = [item for item in path.parent.glob("*_多版本混剪") if item.is_dir()]
            if len(existing) == 1:
                return existing[0]
        path.mkdir(parents=True, exist_ok=True)
        return path

    def combined_segment_directory(self, user_id: int, project_id: str, segment: Mapping[str, Any]) -> Path:
        root = self.combined_directory(user_id, project_id)
        target = root / f"{int(segment['sort_order']):02d}_{safe_name(segment['name'], '未命名章节', 30)}"
        if not target.exists():
            for candidate in root.iterdir():
                metadata = candidate / "metadata.json"
                if not candidate.is_dir() or not metadata.is_file():
                    continue
                try:
                    payload = json.loads(metadata.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if str(payload.get("segment_id") or "") == str(segment["id"]):
                    candidate.rename(target)
                    break
        target.mkdir(parents=True, exist_ok=True)
        return target

    def segment_directory(self, user_id: int, project_id: str, version: Mapping[str, Any], segment: Mapping[str, Any]) -> Path:
        root = self.version_directory(user_id, project_id, version)
        target = root / f"{int(segment['sort_order']):02d}_{safe_name(segment['name'], '未命名章节', 30)}"
        if not target.exists():
            for candidate in root.iterdir():
                metadata = candidate / "metadata.json"
                if not candidate.is_dir() or not metadata.is_file():
                    continue
                try:
                    payload = json.loads(metadata.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if str(payload.get("segment_id") or "") == str(segment["segment_id"]):
                    candidate.rename(target)
                    break
        target.mkdir(parents=True, exist_ok=True)
        return target

    def write_project_files(self, user_id: int, project_id: str) -> Path:
        project = self.get_project(user_id, project_id)
        root = self.project_directory(user_id, project_id)
        (root / "原始文案.txt").write_text(project["original_text"], encoding="utf-8")
        manifest = {
            "id": project["id"], "title": project["title"], "status": project["status"],
            "current_step": project["current_step"], "settings": project["settings"],
            "created_at": project["created_at"], "updated_at": project["updated_at"],
            "segments": [{"id": row["id"], "order": row["sort_order"], "name": row["name"], "original_text": row["original_text"]} for row in project["segments"]],
            "versions": [{"id": row["id"], "number": row["version_number"], "name": row["name"], "type": row["version_type"]} for row in project["versions"]],
        }
        (root / "project.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return root

    def record_voice(self, project_id: str, version_id: str, segment_id: str, provider: str, voice_id: str, speed: float, audio_path: Path, status: str = "已完成", error: str = "") -> None:
        self.database.execute(
            """INSERT INTO copy_voice_outputs(id,project_id,version_id,segment_id,provider,voice_id,speed,audio_path,status,error_message,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(version_id,segment_id) DO UPDATE SET
               provider=excluded.provider,voice_id=excluded.voice_id,speed=excluded.speed,audio_path=excluded.audio_path,
               status=excluded.status,error_message=excluded.error_message,updated_at=excluded.updated_at""",
            (uuid.uuid4().hex, project_id, version_id, segment_id, provider, voice_id, float(speed), str(audio_path), status, error, now_text()),
        )

    def record_sync(self, project_id: str, version_id: str, mix_project_id: int | None, mix_path: str, source_path: str, status: str, message: str = "") -> None:
        self.database.execute(
            """INSERT INTO copy_mix_syncs(id,project_id,version_id,mix_project_id,mix_project_path,source_project_path,status,message,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,version_id) DO UPDATE SET
               mix_project_id=excluded.mix_project_id,mix_project_path=excluded.mix_project_path,
               source_project_path=excluded.source_project_path,status=excluded.status,message=excluded.message,updated_at=excluded.updated_at""",
            (uuid.uuid4().hex, project_id, version_id, mix_project_id, mix_path, source_path, status, message, now_text()),
        )
