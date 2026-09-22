from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .database import Database, now_text
from .path_service import PathAccessError, PathService, path_key


CORE_DIR = Path(__file__).resolve().parent.parent / "core"
import sys

if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from batch_video_mixer import (  # noqa: E402
    AUDIO_EXTS,
    IMAGE_EXTS,
    VIDEO_EXTS,
    probe_media_metadata,
)


SUPPORTED_EXTENSIONS = VIDEO_EXTS | IMAGE_EXTS | AUDIO_EXTS

WORKSPACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    project_path TEXT NOT NULL,
    project_key TEXT NOT NULL,
    name TEXT NOT NULL,
    scan_status TEXT NOT NULL DEFAULT '未扫描',
    scan_total INTEGER NOT NULL DEFAULT 0,
    scan_completed INTEGER NOT NULL DEFAULT 0,
    scan_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_opened_at TEXT NOT NULL,
    UNIQUE(user_id, project_key)
);
CREATE TABLE IF NOT EXISTS workspace_chapters (
    id TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    source_folder TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    pick_count INTEGER NOT NULL DEFAULT 1,
    pick_mode TEXT NOT NULL DEFAULT '随机',
    allow_repeat INTEGER NOT NULL DEFAULT 0,
    position_mode TEXT NOT NULL DEFAULT '固定位置',
    rule_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, name)
);
CREATE TABLE IF NOT EXISTS workspace_assets (
    id TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
    chapter_id TEXT NOT NULL REFERENCES workspace_chapters(id) ON DELETE CASCADE,
    source_path TEXT NOT NULL,
    source_key TEXT NOT NULL,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    duration REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    fps REAL NOT NULL DEFAULT 0,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    file_created_at TEXT NOT NULL DEFAULT '',
    metadata_status TEXT NOT NULL DEFAULT '等待扫描',
    error_message TEXT NOT NULL DEFAULT '',
    thumbnail_path TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(chapter_id, source_key)
);
CREATE INDEX IF NOT EXISTS idx_workspace_projects_user_recent
    ON workspace_projects(user_id, last_opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_workspace_chapters_project_order
    ON workspace_chapters(project_id, sort_order, id);
CREATE INDEX IF NOT EXISTS idx_workspace_assets_chapter_order
    ON workspace_assets(chapter_id, sort_order, added_at, id);
CREATE INDEX IF NOT EXISTS idx_workspace_assets_filters
    ON workspace_assets(chapter_id, media_type, enabled, duration);
"""


class WorkspaceNotFoundError(LookupError):
    pass


class WorkspaceBusyError(RuntimeError):
    pass


def _json_load(value: Any, fallback: Any) -> Any:
    try:
        result = json.loads(str(value or ""))
        return result
    except Exception:
        return fallback


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _media_type(path: Path) -> str:
    suffix = path.suffix.casefold()
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in AUDIO_EXTS:
        return "audio"
    return "video"


def _clean_name(value: str) -> str:
    name = " ".join(str(value or "").strip().split())
    if not name:
        raise ValueError("章节名称不能为空。")
    if any(char in name for char in "\\/:*?\"<>|"):
        raise ValueError("章节名称不能包含 \\/:*?\"<>|。")
    return name[:80]


class WorkspaceService:
    """Persistent, reference-only project workspace used by the desktop test build."""

    def __init__(
        self,
        database: Database,
        paths: PathService,
        ffmpeg_path: Path,
        ffprobe_path: Path,
        base_dir: Path,
    ):
        self.database = database
        self.paths = paths
        self.ffmpeg_path = Path(ffmpeg_path)
        self.ffprobe_path = Path(ffprobe_path)
        self.base_dir = Path(base_dir)
        self.thumbnail_root = self.base_dir / "thumbnails_test"
        self.thumbnail_root.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="smartcut-workspace")
        self._future_lock = threading.RLock()
        self._futures: dict[int, Future] = {}

    def initialize(self) -> None:
        with self.database._write_lock, self.database.connection() as connection:
            connection.executescript(WORKSPACE_SCHEMA)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(workspace_projects)").fetchall()}
            if "source_type" not in columns:
                connection.execute("ALTER TABLE workspace_projects ADD COLUMN source_type TEXT NOT NULL DEFAULT 'manual'")
            if "source_reference" not in columns:
                connection.execute("ALTER TABLE workspace_projects ADD COLUMN source_reference TEXT NOT NULL DEFAULT ''")

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _project(self, user_id: int, *, project_id: int | None = None, project_path: str = "") -> dict[str, Any]:
        if project_id is not None:
            row = self.database.fetch_one(
                "SELECT * FROM workspace_projects WHERE id=? AND user_id=?",
                (int(project_id), int(user_id)),
            )
        else:
            row = self.database.fetch_one(
                "SELECT * FROM workspace_projects WHERE user_id=? AND project_key=?",
                (int(user_id), path_key(project_path)),
            )
        if not row:
            raise WorkspaceNotFoundError("SmartCut 项目尚未建立，请重新选择项目。")
        return row

    def _chapter(self, user_id: int, chapter_id: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT c.*,p.user_id,p.project_path,p.project_key,p.name AS project_name
               FROM workspace_chapters c JOIN workspace_projects p ON p.id=c.project_id
               WHERE c.id=? AND p.user_id=?""",
            (str(chapter_id), int(user_id)),
        )
        if not row:
            raise WorkspaceNotFoundError("章节不存在，或不属于当前账号。")
        return row

    def _asset(self, user_id: int, asset_id: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT a.*,c.name AS chapter_name,p.user_id,p.project_path
               FROM workspace_assets a
               JOIN workspace_projects p ON p.id=a.project_id
               JOIN workspace_chapters c ON c.id=a.chapter_id
               WHERE a.id=? AND p.user_id=?""",
            (str(asset_id), int(user_id)),
        )
        if not row:
            raise WorkspaceNotFoundError("素材不存在，或不属于当前账号。")
        return row

    def _touch_recent_project(self, user_id: int, project: Mapping[str, Any]) -> None:
        output = str((self.base_dir / "output").resolve())
        stamp = now_text()
        self.database.execute(
            """INSERT INTO user_projects(user_id,project_name,project_path,project_key,output_path,last_used_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(user_id,project_key) DO UPDATE SET
                 project_name=excluded.project_name,project_path=excluded.project_path,
                 last_used_at=excluded.last_used_at""",
            (
                int(user_id),
                str(project["name"]),
                str(project["project_path"]),
                str(project["project_key"]),
                output,
                stamp,
            ),
        )

    def open_project(self, user_id: int, project_path: str) -> dict[str, Any]:
        root = self.paths.validate(project_path, must_exist=True, directory=True)
        key = path_key(str(root))
        stamp = now_text()
        project = self.database.fetch_one(
            "SELECT * FROM workspace_projects WHERE user_id=? AND project_key=?",
            (int(user_id), key),
        )
        created = False
        if not project:
            created = True
            project_id = self.database.execute(
                """INSERT INTO workspace_projects(
                   user_id,project_path,project_key,name,scan_status,scan_message,
                   created_at,updated_at,last_opened_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    int(user_id), str(root), key, root.name or str(root), "等待扫描",
                    "正在读取一级章节目录", stamp, stamp, stamp,
                ),
            )
            folders: list[Path] = []
            try:
                folders = sorted(
                    [item for item in root.iterdir() if item.is_dir() and item.name.casefold() != "bgm"],
                    key=lambda item: item.name.casefold(),
                )
            except OSError as exc:
                raise PathAccessError(f"读取项目目录失败：{exc}") from exc
            with self.database._write_lock, self.database.connection() as connection:
                for index, folder in enumerate(folders):
                    connection.execute(
                        """INSERT INTO workspace_chapters(
                           id,project_id,name,source_folder,sort_order,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (uuid.uuid4().hex, project_id, folder.name, str(folder), index, stamp, stamp),
                    )
            project = self._project(user_id, project_id=project_id)
        else:
            self.database.execute(
                "UPDATE workspace_projects SET project_path=?,name=?,last_opened_at=?,updated_at=? WHERE id=?",
                (str(root), root.name or str(root), stamp, stamp, int(project["id"])),
            )
            project = self._project(user_id, project_id=int(project["id"]))
        self._touch_recent_project(user_id, project)
        if created:
            self.schedule_project_scan(user_id, int(project["id"]))
        return self.project_detail(user_id, int(project["id"]))

    def recent_workspaces(self, user_id: int, limit: int = 12) -> list[dict[str, Any]]:
        return self.database.fetch_all(
            """SELECT id,name,project_path,last_opened_at,scan_status
               FROM workspace_projects WHERE user_id=? ORDER BY last_opened_at DESC LIMIT ?""",
            (int(user_id), max(1, min(50, int(limit)))),
        )

    def _bgms(self, root: Path) -> list[dict[str, str]]:
        folder = next((item for item in root.iterdir() if item.is_dir() and item.name.casefold() == "bgm"), None) if root.exists() else None
        if not folder:
            return []
        try:
            paths = sorted(
                [item for item in folder.rglob("*") if item.is_file() and item.suffix.casefold() in AUDIO_EXTS],
                key=lambda item: str(item).casefold(),
            )
        except OSError:
            return []
        return [{"name": item.name, "path": str(item)} for item in paths]

    def project_detail(self, user_id: int, project_id: int) -> dict[str, Any]:
        project = self._project(user_id, project_id=project_id)
        rows = self.database.fetch_all(
            """SELECT c.*,
               SUM(CASE WHEN a.media_type IN ('video','image') THEN 1 ELSE 0 END) AS visual_count,
               SUM(CASE WHEN a.media_type='audio' THEN 1 ELSE 0 END) AS audio_count,
               SUM(CASE WHEN a.enabled=1 AND a.media_type IN ('video','image')
                        AND a.metadata_status!='文件丢失' THEN 1 ELSE 0 END) AS enabled_visual_count,
               SUM(CASE WHEN a.metadata_status='文件丢失' THEN 1 ELSE 0 END) AS missing_count
               FROM workspace_chapters c
               LEFT JOIN workspace_assets a ON a.chapter_id=c.id
               WHERE c.project_id=?
               GROUP BY c.id ORDER BY c.sort_order,c.id""",
            (int(project_id),),
        )
        chapters: list[dict[str, Any]] = []
        for row in rows:
            rules = _json_load(row.pop("rule_json", "{}"), {})
            row["is_enabled"] = bool(row["is_enabled"])
            row["allow_repeat"] = bool(row["allow_repeat"])
            row["visual_count"] = int(row.get("visual_count") or 0)
            row["audio_count"] = int(row.get("audio_count") or 0)
            row["enabled_visual_count"] = int(row.get("enabled_visual_count") or 0)
            row["missing_count"] = int(row.get("missing_count") or 0)
            row["rules"] = rules
            chapters.append(row)
        overview = self._overview(project, chapters)
        return {
            "id": int(project["id"]),
            "name": project["name"],
            "path": project["project_path"],
            "source_type": project.get("source_type") or "manual",
            "source_reference": project.get("source_reference") or "",
            "scan": {
                "status": project["scan_status"],
                "total": int(project["scan_total"]),
                "completed": int(project["scan_completed"]),
                "message": project["scan_message"],
            },
            "chapters": chapters,
            "bgms": self._bgms(Path(project["project_path"])),
            "overview": overview,
        }

    def detail_by_path(self, user_id: int, project_path: str) -> dict[str, Any]:
        project = self._project(user_id, project_path=project_path)
        return self.project_detail(user_id, int(project["id"]))

    def _overview(self, project: Mapping[str, Any], chapters: list[dict[str, Any]]) -> dict[str, Any]:
        enabled = [item for item in chapters if item["is_enabled"]]
        combinations = 1
        min_duration = 0.0
        max_duration = 0.0
        usable_total = 0
        for chapter in enabled:
            usable = int(chapter["enabled_visual_count"])
            usable_total += usable
            pick = max(1, int(chapter["pick_count"]))
            if usable <= 0:
                combinations = 0
            elif chapter["allow_repeat"]:
                combinations *= usable ** pick
            elif usable >= pick:
                combinations *= math.comb(usable, pick)
            else:
                combinations = 0
            combinations = min(combinations, 10**18)
            durations = self.database.fetch_one(
                """SELECT MIN(duration) AS minimum,MAX(duration) AS maximum
                   FROM workspace_assets WHERE chapter_id=? AND enabled=1
                   AND media_type IN ('video','image') AND metadata_status!='文件丢失'""",
                (chapter["id"],),
            ) or {}
            min_duration += float(durations.get("minimum") or 0) * pick
            max_duration += float(durations.get("maximum") or 0) * pick
        return {
            "project_name": project["name"],
            "chapter_count": len(chapters),
            "enabled_chapter_count": len(enabled),
            "usable_assets": usable_total,
            "estimated_combinations": combinations,
            "estimated_duration_min": round(min_duration, 1),
            "estimated_duration_max": round(max_duration, 1),
        }

    def _set_scan_state(
        self,
        project_id: int,
        *,
        status: str,
        message: str,
        total: int | None = None,
        completed: int | None = None,
    ) -> None:
        fields = ["scan_status=?", "scan_message=?", "updated_at=?"]
        values: list[Any] = [status, message, now_text()]
        if total is not None:
            fields.append("scan_total=?")
            values.append(max(0, int(total)))
        if completed is not None:
            fields.append("scan_completed=?")
            values.append(max(0, int(completed)))
        values.append(int(project_id))
        self.database.execute(
            f"UPDATE workspace_projects SET {','.join(fields)} WHERE id=?", tuple(values)
        )

    def _future_running(self, project_id: int) -> bool:
        with self._future_lock:
            future = self._futures.get(int(project_id))
            return bool(future and not future.done())

    def _submit(self, project_id: int, function, *args) -> None:
        with self._future_lock:
            current = self._futures.get(int(project_id))
            if current and not current.done():
                raise WorkspaceBusyError("当前项目正在扫描，请等待完成后再试。")
            self._futures[int(project_id)] = self._executor.submit(function, *args)

    def schedule_project_scan(self, user_id: int, project_id: int) -> None:
        project = self._project(user_id, project_id=project_id)
        chapters = self.database.fetch_all(
            "SELECT id,source_folder FROM workspace_chapters WHERE project_id=? ORDER BY sort_order",
            (int(project_id),),
        )
        sources = [(row["id"], [row["source_folder"]]) for row in chapters if row["source_folder"]]
        self._set_scan_state(project_id, status="等待扫描", message="正在准备素材扫描", total=0, completed=0)
        self._submit(project_id, self._scan_sources, int(user_id), project, sources)

    def refresh_project(self, user_id: int, project_id: int) -> dict[str, Any]:
        project = self._project(user_id, project_id=project_id)
        if self._future_running(int(project_id)):
            raise WorkspaceBusyError("当前项目正在扫描，请等待完成后再试。")
        root = Path(project["project_path"])
        chapter_rows = self.database.fetch_all(
            "SELECT id,name,source_folder FROM workspace_chapters WHERE project_id=?",
            (int(project_id),),
        )
        known = {path_key(row["source_folder"]) for row in chapter_rows if row["source_folder"]}
        by_name = {str(row["name"]).casefold(): row for row in chapter_rows}
        try:
            folders = sorted(
                [item for item in root.iterdir() if item.is_dir() and item.name.casefold() != "bgm"],
                key=lambda item: item.name.casefold(),
            )
        except OSError as exc:
            raise PathAccessError(f"读取项目目录失败：{exc}") from exc
        next_order_row = self.database.fetch_one(
            "SELECT COALESCE(MAX(sort_order),-1)+1 AS value FROM workspace_chapters WHERE project_id=?",
            (int(project_id),),
        ) or {"value": 0}
        next_order = int(next_order_row["value"])
        stamp = now_text()
        with self.database._write_lock, self.database.connection() as connection:
            for folder in folders:
                if path_key(str(folder)) in known:
                    continue
                same_name = by_name.get(folder.name.casefold())
                if same_name and not same_name["source_folder"]:
                    connection.execute(
                        "UPDATE workspace_chapters SET source_folder=?,updated_at=? WHERE id=?",
                        (str(folder), stamp, same_name["id"]),
                    )
                    continue
                if same_name:
                    continue
                connection.execute(
                    """INSERT INTO workspace_chapters(
                       id,project_id,name,source_folder,sort_order,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (uuid.uuid4().hex, int(project_id), folder.name, str(folder), next_order, stamp, stamp),
                )
                next_order += 1
        self.schedule_project_scan(user_id, project_id)
        return self.project_detail(user_id, project_id)

    def _mark_missing_references(self, project_id: int) -> None:
        rows = self.database.fetch_all(
            "SELECT id,source_path,metadata_status FROM workspace_assets WHERE project_id=?",
            (int(project_id),),
        )
        missing = [row for row in rows if not Path(row["source_path"]).is_file()]
        if not missing:
            return
        stamp = now_text()
        with self.database._write_lock, self.database.connection() as connection:
            for row in missing:
                connection.execute(
                    """UPDATE workspace_assets SET metadata_status='文件丢失',
                       error_message='源文件不存在',updated_at=? WHERE id=?""",
                    (stamp, row["id"]),
                )

    def add_paths(self, user_id: int, chapter_id: str, values: Iterable[str]) -> dict[str, Any]:
        chapter = self._chapter(user_id, chapter_id)
        paths = [str(self.paths.validate(value, must_exist=True, directory=False)) for value in values if str(value).strip()]
        if not paths:
            raise ValueError("请选择素材文件或文件夹。")
        project = self._project(user_id, project_id=int(chapter["project_id"]))
        self._set_scan_state(int(project["id"]), status="等待扫描", message="正在准备新增素材", total=0, completed=0)
        self._submit(
            int(project["id"]),
            self._scan_sources,
            int(user_id),
            project,
            [(str(chapter_id), paths)],
        )
        return {"ok": True, "scan": self.scan_status(user_id, int(project["id"]))}

    def _enumerate_media(self, values: Iterable[str]) -> list[Path]:
        result: list[Path] = []
        seen: set[str] = set()
        for raw in values:
            source = Path(raw)
            candidates = [source] if source.is_file() else source.rglob("*")
            try:
                for item in candidates:
                    if not item.is_file() or item.suffix.casefold() not in SUPPORTED_EXTENSIONS:
                        continue
                    key = os.path.normcase(os.path.normpath(str(item.resolve()))).casefold()
                    if key not in seen:
                        seen.add(key)
                        result.append(item)
            except OSError:
                continue
        result.sort(key=lambda item: str(item).casefold())
        return result

    def _scan_sources(
        self,
        user_id: int,
        project: Mapping[str, Any],
        sources: list[tuple[str, list[str]]],
    ) -> None:
        project_id = int(project["id"])
        try:
            grouped = [(chapter_id, self._enumerate_media(values)) for chapter_id, values in sources]
            total = sum(len(items) for _, items in grouped)
            self._set_scan_state(
                project_id,
                status="扫描中",
                message=f"正在扫描 0 / {total}",
                total=total,
                completed=0,
            )
            completed = 0
            for chapter_id, items in grouped:
                for index, path in enumerate(items):
                    asset_id = self._upsert_asset(project_id, chapter_id, path, index)
                    self._probe_asset(asset_id, path, project_id)
                    completed += 1
                    self._set_scan_state(
                        project_id,
                        status="扫描中",
                        message=f"正在扫描 {completed} / {total}",
                        total=total,
                        completed=completed,
                    )
            self._mark_missing_references(project_id)
            self._set_scan_state(
                project_id,
                status="已完成",
                message=f"扫描完成，共 {total} 个素材引用",
                total=total,
                completed=completed,
            )
        except Exception as exc:
            self._set_scan_state(
                project_id,
                status="扫描失败",
                message=str(exc).strip() or repr(exc),
            )

    def _upsert_asset(self, project_id: int, chapter_id: str, path: Path, sort_order: int) -> str:
        source_key = os.path.normcase(os.path.normpath(str(path.resolve()))).casefold()
        existing = self.database.fetch_one(
            "SELECT id FROM workspace_assets WHERE chapter_id=? AND source_key=?",
            (str(chapter_id), source_key),
        )
        stamp = now_text()
        if existing:
            self.database.execute(
                """UPDATE workspace_assets SET source_path=?,name=?,media_type=?,
                   metadata_status=CASE WHEN metadata_status='文件丢失' THEN '等待扫描' ELSE metadata_status END,
                   updated_at=? WHERE id=?""",
                (str(path), path.name, _media_type(path), stamp, existing["id"]),
            )
            return str(existing["id"])
        asset_id = uuid.uuid4().hex
        self.database.execute(
            """INSERT INTO workspace_assets(
               id,project_id,chapter_id,source_path,source_key,name,media_type,
               metadata_status,sort_order,added_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                asset_id, int(project_id), str(chapter_id), str(path), source_key,
                path.name, _media_type(path), "等待扫描", int(sort_order), stamp, stamp,
            ),
        )
        return asset_id

    def _probe_asset(self, asset_id: str, path: Path, project_id: int) -> None:
        if not path.exists():
            self.database.execute(
                "UPDATE workspace_assets SET metadata_status='文件丢失',error_message='源文件不存在',updated_at=? WHERE id=?",
                (now_text(), asset_id),
            )
            return
        self.database.execute(
            "UPDATE workspace_assets SET metadata_status='扫描中',error_message='',updated_at=? WHERE id=?",
            (now_text(), asset_id),
        )
        try:
            metadata = probe_media_metadata(str(self.ffprobe_path), path)
            stat = path.stat()
            thumbnail = self._generate_thumbnail(project_id, asset_id, path, metadata.duration)
            status = "可用" if not metadata.probe_error else "读取失败"
            self.database.execute(
                """UPDATE workspace_assets SET duration=?,width=?,height=?,fps=?,size_bytes=?,
                   file_created_at=?,metadata_status=?,error_message=?,thumbnail_path=?,updated_at=?
                   WHERE id=?""",
                (
                    float(metadata.duration), int(metadata.width), int(metadata.height), float(metadata.fps),
                    int(stat.st_size), datetime.fromtimestamp(stat.st_ctime).astimezone().isoformat(timespec="seconds"),
                    status, str(metadata.probe_error or ""), str(thumbnail or ""), now_text(), asset_id,
                ),
            )
        except Exception as exc:
            self.database.execute(
                """UPDATE workspace_assets SET metadata_status='读取失败',error_message=?,updated_at=?
                   WHERE id=?""",
                (str(exc).strip() or repr(exc), now_text(), asset_id),
            )

    def _generate_thumbnail(
        self, project_id: int, asset_id: str, source: Path, duration: float
    ) -> Path | None:
        if _media_type(source) == "audio":
            return None
        folder = self.thumbnail_root / str(project_id)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{asset_id}.jpg"
        command = [str(self.ffmpeg_path), "-hide_banner", "-loglevel", "error", "-y"]
        if _media_type(source) == "video":
            seek = min(max(float(duration) * 0.2, 0.0), 3.0)
            command += ["-ss", f"{seek:.3f}"]
        command += [
            "-i", str(source), "-frames:v", "1", "-vf",
            "scale=480:270:force_original_aspect_ratio=decrease,pad=480:270:(ow-iw)/2:(oh-ih)/2:color=101828",
            "-q:v", "4", str(target),
        ]
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return target if result.returncode == 0 and target.exists() else None

    def scan_status(self, user_id: int, project_id: int) -> dict[str, Any]:
        project = self._project(user_id, project_id=project_id)
        return {
            "status": project["scan_status"],
            "total": int(project["scan_total"]),
            "completed": int(project["scan_completed"]),
            "message": project["scan_message"],
            "running": self._future_running(int(project["id"])),
        }

    def create_chapter(self, user_id: int, project_id: int, name: str) -> dict[str, Any]:
        project = self._project(user_id, project_id=project_id)
        clean = _clean_name(name)
        duplicate = self.database.fetch_one(
            "SELECT id FROM workspace_chapters WHERE project_id=? AND name=? COLLATE NOCASE",
            (int(project["id"]), clean),
        )
        if duplicate:
            raise ValueError("同名章节已经存在。")
        order = self.database.fetch_one(
            "SELECT COALESCE(MAX(sort_order),-1)+1 AS value FROM workspace_chapters WHERE project_id=?",
            (int(project["id"]),),
        ) or {"value": 0}
        chapter_id = uuid.uuid4().hex
        stamp = now_text()
        self.database.execute(
            """INSERT INTO workspace_chapters(
               id,project_id,name,sort_order,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            (chapter_id, int(project["id"]), clean, int(order["value"]), stamp, stamp),
        )
        return self._chapter(user_id, chapter_id)

    def update_chapter(self, user_id: int, chapter_id: str, changes: Mapping[str, Any]) -> dict[str, Any]:
        chapter = self._chapter(user_id, chapter_id)
        fields: list[str] = []
        values: list[Any] = []
        if "name" in changes:
            name = _clean_name(str(changes["name"]))
            duplicate = self.database.fetch_one(
                "SELECT id FROM workspace_chapters WHERE project_id=? AND name=? COLLATE NOCASE AND id!=?",
                (int(chapter["project_id"]), name, str(chapter_id)),
            )
            if duplicate:
                raise ValueError("同名章节已经存在。")
            fields.append("name=?")
            values.append(name)
        mapping = {
            "is_enabled": ("is_enabled", lambda value: 1 if bool(value) else 0),
            "pick_count": ("pick_count", lambda value: max(1, min(20, int(value)))),
            "pick_mode": ("pick_mode", lambda value: "顺序" if str(value) == "顺序" else "随机"),
            "allow_repeat": ("allow_repeat", lambda value: 1 if bool(value) else 0),
            "position_mode": ("position_mode", lambda value: "随机位置" if str(value) == "随机位置" else "固定位置"),
        }
        for key, (column, normalizer) in mapping.items():
            if key in changes:
                fields.append(f"{column}=?")
                values.append(normalizer(changes[key]))
        if "rules" in changes:
            current = _json_load(chapter.get("rule_json"), {})
            current.update(dict(changes.get("rules") or {}))
            fields.append("rule_json=?")
            values.append(_json_dump(current))
        if not fields:
            return self._chapter(user_id, chapter_id)
        fields.append("updated_at=?")
        values.extend([now_text(), str(chapter_id)])
        self.database.execute(
            f"UPDATE workspace_chapters SET {','.join(fields)} WHERE id=?", tuple(values)
        )
        return self._chapter(user_id, chapter_id)

    def delete_chapter(self, user_id: int, chapter_id: str) -> None:
        self._chapter(user_id, chapter_id)
        self.database.execute("DELETE FROM workspace_chapters WHERE id=?", (str(chapter_id),))

    def clear_chapter(self, user_id: int, chapter_id: str) -> None:
        self._chapter(user_id, chapter_id)
        self.database.execute("DELETE FROM workspace_assets WHERE chapter_id=?", (str(chapter_id),))

    def copy_chapter(self, user_id: int, chapter_id: str, name: str = "") -> dict[str, Any]:
        source = self._chapter(user_id, chapter_id)
        base = _clean_name(name or f"{source['name']} 副本")
        candidate = base
        suffix = 2
        while self.database.fetch_one(
            "SELECT id FROM workspace_chapters WHERE project_id=? AND name=? COLLATE NOCASE",
            (int(source["project_id"]), candidate),
        ):
            candidate = f"{base} {suffix}"
            suffix += 1
        created = self.create_chapter(user_id, int(source["project_id"]), candidate)
        self.update_chapter(
            user_id,
            created["id"],
            {
                "is_enabled": bool(source["is_enabled"]),
                "pick_count": source["pick_count"],
                "pick_mode": source["pick_mode"],
                "allow_repeat": bool(source["allow_repeat"]),
                "position_mode": source["position_mode"],
                "rules": _json_load(source.get("rule_json"), {}),
            },
        )
        assets = self.database.fetch_all(
            "SELECT * FROM workspace_assets WHERE chapter_id=? ORDER BY sort_order,added_at",
            (str(chapter_id),),
        )
        with self.database._write_lock, self.database.connection() as connection:
            for row in assets:
                row["id"] = uuid.uuid4().hex
                row["chapter_id"] = created["id"]
                columns = [key for key in row if key in {
                    "id", "project_id", "chapter_id", "source_path", "source_key", "name", "media_type",
                    "enabled", "duration", "width", "height", "fps", "size_bytes", "file_created_at",
                    "metadata_status", "error_message", "thumbnail_path", "sort_order", "added_at", "updated_at",
                }]
                placeholders = ",".join("?" for _ in columns)
                connection.execute(
                    f"INSERT OR IGNORE INTO workspace_assets({','.join(columns)}) VALUES({placeholders})",
                    tuple(row[column] for column in columns),
                )
        return self._chapter(user_id, created["id"])

    def reorder_chapters(self, user_id: int, project_id: int, chapter_ids: list[str]) -> None:
        self._project(user_id, project_id=project_id)
        existing = self.database.fetch_all(
            "SELECT id FROM workspace_chapters WHERE project_id=? ORDER BY sort_order,id", (int(project_id),)
        )
        expected = {row["id"] for row in existing}
        if set(chapter_ids) != expected or len(chapter_ids) != len(expected):
            raise ValueError("章节排序数据不完整，请刷新后重试。")
        with self.database._write_lock, self.database.connection() as connection:
            for index, chapter_id in enumerate(chapter_ids):
                connection.execute(
                    "UPDATE workspace_chapters SET sort_order=?,updated_at=? WHERE id=?",
                    (index, now_text(), str(chapter_id)),
                )

    def list_assets(
        self,
        user_id: int,
        chapter_id: str,
        *,
        search: str = "",
        media_type: str = "all",
        status: str = "all",
        duration: str = "all",
        sort: str = "default",
        page: int = 1,
        page_size: int = 60,
    ) -> dict[str, Any]:
        self._chapter(user_id, chapter_id)
        where = ["chapter_id=?"]
        parameters: list[Any] = [str(chapter_id)]
        if search.strip():
            where.append("(name LIKE ? OR source_path LIKE ?)")
            pattern = f"%{search.strip()}%"
            parameters.extend([pattern, pattern])
        if media_type in {"video", "image", "audio"}:
            where.append("media_type=?")
            parameters.append(media_type)
        if status == "enabled":
            where.append("enabled=1")
        elif status == "disabled":
            where.append("enabled=0")
        elif status == "missing":
            where.append("metadata_status='文件丢失'")
        if duration == "0-3":
            where.append("duration>=0 AND duration<3")
        elif duration == "3-5":
            where.append("duration>=3 AND duration<5")
        elif duration == "5-10":
            where.append("duration>=5 AND duration<10")
        elif duration == "10+":
            where.append("duration>=10")
        order_map = {
            "name": "name COLLATE NOCASE,added_at,id",
            "duration": "duration,name COLLATE NOCASE,id",
            "created": "file_created_at DESC,name COLLATE NOCASE,id",
            "added": "added_at DESC,id",
            "default": "sort_order,added_at,id",
        }
        order_by = order_map.get(sort, order_map["default"])
        size = max(12, min(100, int(page_size)))
        current_page = max(1, int(page))
        where_sql = " AND ".join(where)
        total_row = self.database.fetch_one(
            f"SELECT COUNT(*) AS count FROM workspace_assets WHERE {where_sql}", tuple(parameters)
        ) or {"count": 0}
        total = int(total_row["count"])
        rows = self.database.fetch_all(
            f"SELECT * FROM workspace_assets WHERE {where_sql} ORDER BY {order_by} LIMIT ? OFFSET ?",
            tuple(parameters + [size, (current_page - 1) * size]),
        )
        items = [self._serialize_asset(row) for row in rows]
        return {
            "items": items,
            "total": total,
            "page": current_page,
            "page_size": size,
            "pages": max(1, math.ceil(total / size)),
        }

    def list_project_assets(
        self,
        user_id: int,
        project_id: int,
        *,
        search: str = "",
        media_type: str = "all",
        status: str = "all",
        duration: str = "all",
        sort: str = "default",
        page: int = 1,
        page_size: int = 60,
    ) -> dict[str, Any]:
        """Return one card per source file across every chapter in a project.

        Workspace assets are chapter associations.  The project pool deliberately
        groups those associations by ``source_key`` so a file used by several
        chapters appears once while retaining the representative asset id used by
        preview and copy-to-chapter operations.
        """
        self._project(user_id, project_id=project_id)
        where = ["a.project_id=?"]
        parameters: list[Any] = [int(project_id)]
        if search.strip():
            where.append("(a.name LIKE ? OR a.source_path LIKE ?)")
            pattern = f"%{search.strip()}%"
            parameters.extend([pattern, pattern])
        if media_type in {"video", "image", "audio"}:
            where.append("a.media_type=?")
            parameters.append(media_type)
        if status == "enabled":
            where.append("a.enabled=1")
        elif status == "disabled":
            where.append("a.enabled=0")
        elif status == "missing":
            where.append("a.metadata_status='文件丢失'")
        if duration == "0-3":
            where.append("a.duration>=0 AND a.duration<3")
        elif duration == "3-5":
            where.append("a.duration>=3 AND a.duration<5")
        elif duration == "5-10":
            where.append("a.duration>=5 AND a.duration<10")
        elif duration == "10+":
            where.append("a.duration>=10")
        order_map = {
            "name": "a.name COLLATE NOCASE,a.added_at,a.id",
            "duration": "a.duration,a.name COLLATE NOCASE,a.id",
            "created": "a.file_created_at DESC,a.name COLLATE NOCASE,a.id",
            "added": "a.added_at DESC,a.id",
            "default": "a.added_at DESC,a.sort_order,a.id",
        }
        rows = self.database.fetch_all(
            f"""SELECT a.*,c.name AS chapter_name,c.sort_order AS chapter_sort
                FROM workspace_assets a
                JOIN workspace_chapters c ON c.id=a.chapter_id
                WHERE {' AND '.join(where)}
                ORDER BY {order_map.get(sort, order_map['default'])}""",
            tuple(parameters),
        )
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row["source_key"])
            group = grouped.setdefault(
                key,
                {
                    "row": row,
                    "chapter_ids": [],
                    "chapter_names": [],
                    "association_ids": [],
                    "enabled": False,
                },
            )
            if row["chapter_id"] not in group["chapter_ids"]:
                group["chapter_ids"].append(row["chapter_id"])
                group["chapter_names"].append(row["chapter_name"])
            group["association_ids"].append(row["id"])
            group["enabled"] = group["enabled"] or bool(row["enabled"])

        items: list[dict[str, Any]] = []
        for group in grouped.values():
            item = self._serialize_asset(group["row"])
            item.update(
                enabled=bool(group["enabled"]),
                chapter_ids=group["chapter_ids"],
                chapter_names=group["chapter_names"],
                association_ids=group["association_ids"],
                assignment_count=len(group["chapter_ids"]),
            )
            items.append(item)
        size = max(12, min(100, int(page_size)))
        current_page = max(1, int(page))
        total = len(items)
        start = (current_page - 1) * size
        return {
            "items": items[start:start + size],
            "total": total,
            "page": current_page,
            "page_size": size,
            "pages": max(1, math.ceil(total / size)),
            "scope": "project",
        }

    def _serialize_asset(self, row: Mapping[str, Any]) -> dict[str, Any]:
        item = dict(row)
        exists = Path(item["source_path"]).exists()
        if not exists:
            item["metadata_status"] = "文件丢失"
        item["enabled"] = bool(item["enabled"])
        item["exists"] = exists
        item["thumbnail_url"] = f"/api/workspace/assets/{item['id']}/thumbnail" if item.get("thumbnail_path") else ""
        item["stream_url"] = f"/api/workspace/assets/{item['id']}/stream"
        return item

    def asset_detail(self, user_id: int, asset_id: str) -> dict[str, Any]:
        return self._serialize_asset(self._asset(user_id, asset_id))

    def asset_file(self, user_id: int, asset_id: str) -> Path:
        row = self._asset(user_id, asset_id)
        path = Path(row["source_path"])
        if not path.exists() or not path.is_file():
            raise FileNotFoundError("素材源文件不存在。")
        return path

    def thumbnail_file(self, user_id: int, asset_id: str) -> Path:
        row = self._asset(user_id, asset_id)
        path = Path(row.get("thumbnail_path") or "")
        try:
            path.resolve().relative_to(self.thumbnail_root.resolve())
        except (OSError, ValueError):
            raise FileNotFoundError("缩略图尚未生成。")
        if not path.exists():
            raise FileNotFoundError("缩略图尚未生成。")
        return path

    def bulk_assets(
        self,
        user_id: int,
        asset_ids: list[str],
        action: str,
        target_chapter_id: str = "",
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(item) for item in asset_ids if str(item)))[:1000]
        if not ids:
            raise ValueError("请先选择素材。")
        rows = [self._asset(user_id, asset_id) for asset_id in ids]
        if action in {"enable", "disable"}:
            value = 1 if action == "enable" else 0
            with self.database._write_lock, self.database.connection() as connection:
                for row in rows:
                    connection.execute(
                        "UPDATE workspace_assets SET enabled=?,updated_at=? WHERE id=?",
                        (value, now_text(), row["id"]),
                    )
        elif action == "remove":
            with self.database._write_lock, self.database.connection() as connection:
                for row in rows:
                    connection.execute("DELETE FROM workspace_assets WHERE id=?", (row["id"],))
        elif action in {"move", "copy"}:
            target = self._chapter(user_id, target_chapter_id)
            for row in rows:
                if int(row["project_id"]) != int(target["project_id"]):
                    raise ValueError("只能在同一项目的章节之间移动或复制素材。")
            with self.database._write_lock, self.database.connection() as connection:
                for row in rows:
                    conflict = connection.execute(
                        "SELECT id FROM workspace_assets WHERE chapter_id=? AND source_key=?",
                        (str(target_chapter_id), row["source_key"]),
                    ).fetchone()
                    if action == "move":
                        if conflict:
                            connection.execute("DELETE FROM workspace_assets WHERE id=?", (row["id"],))
                        else:
                            connection.execute(
                                "UPDATE workspace_assets SET chapter_id=?,updated_at=? WHERE id=?",
                                (str(target_chapter_id), now_text(), row["id"]),
                            )
                    elif not conflict:
                        columns = [key for key in row if key in {
                            "project_id", "source_path", "source_key", "name", "media_type", "enabled",
                            "duration", "width", "height", "fps", "size_bytes", "file_created_at",
                            "metadata_status", "error_message", "thumbnail_path", "sort_order", "added_at", "updated_at",
                        }]
                        values = [row[column] for column in columns]
                        columns = ["id", "chapter_id", *columns]
                        values = [uuid.uuid4().hex, str(target_chapter_id), *values]
                        connection.execute(
                            f"INSERT INTO workspace_assets({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                            tuple(values),
                        )
        else:
            raise ValueError("不支持的批量操作。")
        return {"ok": True, "count": len(rows), "source_deleted": False}

    def relink_asset(self, user_id: int, asset_id: str, new_path: str) -> dict[str, Any]:
        row = self._asset(user_id, asset_id)
        path = self.paths.validate(new_path, must_exist=True, directory=False)
        if not path.is_file() or path.suffix.casefold() not in SUPPORTED_EXTENSIONS:
            raise ValueError("请选择受支持的媒体文件。")
        key = os.path.normcase(os.path.normpath(str(path.resolve()))).casefold()
        self.database.execute(
            """UPDATE workspace_assets SET source_path=?,source_key=?,name=?,media_type=?,
               metadata_status='等待扫描',error_message='',updated_at=? WHERE id=?""",
            (str(path), key, path.name, _media_type(path), now_text(), str(asset_id)),
        )
        self._executor.submit(self._probe_asset, str(asset_id), path, int(row["project_id"]))
        return self.asset_detail(user_id, asset_id)

    def file_picker(self, user_id: int, value: str) -> dict[str, Any]:
        del user_id
        current = self.paths.validate(value, must_exist=True, directory=True)
        folders: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        warnings: list[str] = []
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=True):
                            folders.append({"name": entry.name, "path": str(Path(entry.path)), "kind": "folder"})
                        elif entry.is_file(follow_symlinks=True) and Path(entry.name).suffix.casefold() in SUPPORTED_EXTENSIONS:
                            stat = entry.stat(follow_symlinks=True)
                            media_path = Path(entry.path)
                            files.append(
                                {
                                    "name": entry.name,
                                    "path": str(media_path),
                                    "media_type": _media_type(media_path),
                                    "size": int(stat.st_size),
                                }
                            )
                    except OSError as exc:
                        warnings.append(f"{entry.name}：{exc}")
        except OSError as exc:
            raise PathAccessError(f"读取目录失败：{exc}") from exc
        folders.sort(key=lambda item: item["name"].casefold())
        files.sort(key=lambda item: item["name"].casefold())
        parent = str(current.parent) if current.parent != current else None
        return {
            "current": str(current),
            "parent": parent,
            "folders": folders,
            "files": files,
            "warnings": warnings,
        }

    def mix_manifest(self, user_id: int, project_path: str) -> dict[str, Any] | None:
        try:
            project = self._project(user_id, project_path=project_path)
        except WorkspaceNotFoundError:
            return None
        chapters = self.database.fetch_all(
            """SELECT * FROM workspace_chapters WHERE project_id=? AND is_enabled=1
               ORDER BY sort_order,id""",
            (int(project["id"]),),
        )
        result: list[dict[str, Any]] = []
        for chapter in chapters:
            assets = self.database.fetch_all(
                """SELECT source_path,media_type FROM workspace_assets
                   WHERE chapter_id=? AND enabled=1 AND metadata_status!='文件丢失'
                   ORDER BY sort_order,added_at,id""",
                (chapter["id"],),
            )
            visuals = [row["source_path"] for row in assets if row["media_type"] in {"video", "image"} and Path(row["source_path"]).exists()]
            audios = [row["source_path"] for row in assets if row["media_type"] == "audio" and Path(row["source_path"]).exists()]
            if not visuals and not audios:
                continue
            result.append(
                {
                    "name": chapter["name"],
                    "videos": visuals,
                    "audios": audios,
                    "pick_count": int(chapter["pick_count"]),
                    "pick_mode": chapter["pick_mode"],
                    "allow_repeat": bool(chapter["allow_repeat"]),
                    "position_mode": chapter["position_mode"],
                    "rules": _json_load(chapter["rule_json"], {}),
                }
            )
        return {
            "project_id": int(project["id"]),
            "project_name": project["name"],
            "chapters": result,
            "bgms": [item["path"] for item in self._bgms(Path(project["project_path"]))],
        }
