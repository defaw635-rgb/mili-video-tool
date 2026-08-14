from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .database import Database, now_text
from .path_service import PathService


CORE_DIR = Path(__file__).resolve().parent.parent / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from chapter_directory_models import ChapterDirectoryState  # noqa: E402
from chapter_directory_service import (  # noqa: E402
    ChapterDirectoryValidationError,
    create_chapter_directories as create_core_chapter_directories,
    format_directory_preview,
    prepare_chapter_directory_plan,
)
from material_services import (  # noqa: E402
    MediaMetadata,
    collect_video_files,
    probe_media,
)
from split_models import SplitPlan  # noqa: E402
from split_plan_service import generate_split_plan as generate_core_split_plan  # noqa: E402
from transcription_service import (  # noqa: E402
    MODE_BALANCED,
    TranscriptionConfig,
    TranscriptionResult,
    TranscriptionService,
    parse_keywords,
)


MATERIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS material_items (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    source_path TEXT NOT NULL,
    source_key TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '等待扫描',
    processing_status TEXT NOT NULL DEFAULT '待处理',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    transcript_status TEXT NOT NULL DEFAULT '文案未提取',
    transcript_json TEXT NOT NULL DEFAULT '{}',
    transcript_text TEXT NOT NULL DEFAULT '',
    transcript_user_edited INTEGER NOT NULL DEFAULT 0,
    split_plan_json TEXT NOT NULL DEFAULT '{}',
    chapter_directory_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, source_key)
);
CREATE TABLE IF NOT EXISTS material_jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    item_id TEXT REFERENCES material_items(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '等待中',
    progress REAL NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    input_path TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    parameters_json TEXT NOT NULL DEFAULT '{}',
    log_path TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS material_user_settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    settings_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_material_items_user_updated
    ON material_items(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_material_items_user_status
    ON material_items(user_id, status);
CREATE INDEX IF NOT EXISTS idx_material_jobs_user_created
    ON material_jobs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_material_jobs_status
    ON material_jobs(status);
"""


def _json_load(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(str(value or ""))
    except Exception:
        return fallback


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class MaterialNotFoundError(LookupError):
    pass


class MaterialService:
    """User-isolated persistence and business operations for the material workbench.

    This class deliberately has no FastAPI or Tk dependency.  Routers can use it
    directly and long-running operations can be delegated to MaterialJobManager.
    """

    def __init__(
        self,
        database: Database,
        ffmpeg_path: Path | str,
        ffprobe_path: Path | str,
        path_service: PathService | None = None,
    ):
        self.database = database
        self.ffmpeg_path = Path(ffmpeg_path)
        self.ffprobe_path = Path(ffprobe_path)
        self.paths = path_service

    def initialize(self) -> None:
        with self.database._write_lock, self.database.connection() as connection:
            connection.executescript(MATERIAL_SCHEMA)

    @staticmethod
    def _path_key(path: Path) -> str:
        return os.path.normcase(os.path.normpath(str(path.resolve()))).casefold()

    def validate_source_path(self, value: str | Path) -> Path:
        if self.paths:
            # PathService's ``directory`` argument only enforces a directory
            # when it is true, so false intentionally permits either a file
            # or a directory here.
            path = self.paths.validate(str(value), must_exist=True, directory=False)
        else:
            path = Path(value).expanduser().resolve()
            if not path.exists():
                raise FileNotFoundError(f"素材路径不存在：{path}")
        if not (path.is_file() or path.is_dir()):
            raise ValueError(f"素材路径不是文件或文件夹：{path}")
        return path

    def validate_output_directory(self, value: str | Path, *, must_exist: bool = False) -> Path:
        if self.paths:
            path = self.paths.validate(str(value), must_exist=must_exist, directory=True)
        else:
            path = Path(value).expanduser().resolve()
            if must_exist and not path.is_dir():
                raise FileNotFoundError(f"目录不存在：{path}")
        return path

    def discover_video_files(self, values: Iterable[str | Path]) -> tuple[list[Path], list[str]]:
        sources = [self.validate_source_path(value) for value in values]
        return collect_video_files(sources)

    def _material_row(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        result = dict(row)
        result["metadata"] = _json_load(result.pop("metadata_json", "{}"), {})
        result["transcript"] = _json_load(result.pop("transcript_json", "{}"), {})
        result["split_plan"] = _json_load(result.pop("split_plan_json", "{}"), {})
        result["chapter_directory"] = _json_load(
            result.pop("chapter_directory_json", "{}"), {}
        )
        result["transcript_user_edited"] = bool(result.get("transcript_user_edited"))
        # Friendly aliases used by the pure service implementation and by the
        # browser payload.  The persisted schema keeps the router's names.
        result["transcript_display"] = str(result.get("transcript_text") or "")
        result["transcript_was_edited"] = bool(result.get("transcript_user_edited"))
        return result

    def create_pending_material(self, user_id: int, source: str | Path) -> dict[str, Any]:
        path = self.validate_source_path(source)
        if not path.is_file():
            raise ValueError("素材条目必须对应一个视频文件。")
        item_id = uuid.uuid4().hex
        stamp = now_text()
        key = self._path_key(path)
        self.database.execute(
            """INSERT INTO material_items(
               id,user_id,source_path,source_key,name,status,processing_status,created_at,updated_at)
               VALUES(?,?,?,?,?,'等待扫描','正在读取',?,?)
               ON CONFLICT(user_id,source_key) DO UPDATE SET
                 source_path=excluded.source_path,name=excluded.name,status='等待扫描',
                 processing_status='正在读取',error_message='',updated_at=excluded.updated_at""",
            (item_id, int(user_id), str(path), key, path.name, stamp, stamp),
        )
        row = self.database.fetch_one(
            "SELECT * FROM material_items WHERE user_id=? AND source_key=?", (int(user_id), key)
        )
        return self._material_row(row) or {}

    def ensure_material(self, user_id: int, source: str | Path) -> tuple[dict[str, Any], bool]:
        """Return an existing user-owned item or create a pending one.

        Re-importing an item must not erase an existing transcript, split plan,
        or chapter-directory draft.  Scan jobs use this method to preserve that
        V1 behaviour while still allowing failed files to be retried.
        """
        path = self.validate_source_path(source)
        if not path.is_file():
            raise ValueError("素材条目必须对应一个视频文件。")
        key = self._path_key(path)
        row = self.database.fetch_one(
            "SELECT * FROM material_items WHERE user_id=? AND source_key=?", (int(user_id), key)
        )
        if row:
            return self._material_row(row) or {}, False
        return self.create_pending_material(user_id, path), True

    def probe_and_save(self, user_id: int, source: str | Path, runtime: Any = None) -> dict[str, Any]:
        item, _created = self.ensure_material(user_id, source)
        self.database.execute(
            """UPDATE material_items SET status='等待扫描',processing_status='正在读取',
               error_message='',updated_at=? WHERE id=? AND user_id=?""",
            (now_text(), item["id"], int(user_id)),
        )
        try:
            metadata = probe_media(str(self.ffprobe_path), Path(item["source_path"]), runtime)
            stamp = now_text()
            self.database.execute(
                """UPDATE material_items SET status='可用', processing_status='待处理',
                   metadata_json=?, error_message='', updated_at=? WHERE id=? AND user_id=?""",
                (_json_dump(asdict(metadata)), stamp, item["id"], int(user_id)),
            )
        except Exception as exc:
            self.database.execute(
                """UPDATE material_items SET status='读取失败', processing_status='处理失败',
                   error_message=?, updated_at=? WHERE id=? AND user_id=?""",
                (str(exc).strip() or repr(exc), now_text(), item["id"], int(user_id)),
            )
            raise
        return self.get_material(user_id, item["id"])

    def mark_probe_failed(self, user_id: int, source: str | Path, error: str) -> dict[str, Any]:
        item, _created = self.ensure_material(user_id, source)
        self.database.execute(
            """UPDATE material_items SET status='读取失败', processing_status='处理失败',
               error_message=?, updated_at=? WHERE id=? AND user_id=?""",
            (str(error), now_text(), item["id"], int(user_id)),
        )
        return self.get_material(user_id, item["id"])

    def get_material(self, user_id: int, material_id: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            "SELECT * FROM material_items WHERE id=? AND user_id=?",
            (str(material_id), int(user_id)),
        )
        if not row:
            raise MaterialNotFoundError("素材不存在，或不属于当前账号。")
        return self._material_row(row) or {}

    def list_materials(
        self,
        user_id: int,
        *,
        status: str = "",
        keyword: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where = ["user_id=?"]
        parameters: list[Any] = [int(user_id)]
        if status and status != "全部":
            where.append("(status=? OR processing_status=? OR transcript_status=?)")
            parameters.extend([status, status, status])
        if keyword.strip():
            where.append("(name LIKE ? OR source_path LIKE ?)")
            pattern = f"%{keyword.strip()}%"
            parameters.extend([pattern, pattern])
        parameters.extend([max(1, min(1000, int(limit))), max(0, int(offset))])
        rows = self.database.fetch_all(
            f"SELECT * FROM material_items WHERE {' AND '.join(where)} "
            "ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            tuple(parameters),
        )
        return [self._material_row(row) or {} for row in rows]

    def delete_material(self, user_id: int, material_id: str) -> bool:
        self.get_material(user_id, material_id)
        active = self.database.fetch_one(
            """SELECT id FROM material_jobs WHERE item_id=? AND user_id=?
               AND status IN ('等待中','处理中') LIMIT 1""",
            (str(material_id), int(user_id)),
        )
        if active:
            raise RuntimeError("该素材仍有后台任务，请先取消任务再从列表删除。")
        self.database.execute(
            "DELETE FROM material_items WHERE id=? AND user_id=?", (str(material_id), int(user_id))
        )
        return True

    def user_settings(self, user_id: int) -> dict[str, Any]:
        row = self.database.fetch_one(
            "SELECT settings_json FROM material_user_settings WHERE user_id=?", (int(user_id),)
        )
        return _json_load(row["settings_json"], {}) if row else {}

    def save_user_settings(self, user_id: int, settings: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(settings)
        self.database.execute(
            """INSERT INTO material_user_settings(user_id,settings_json,updated_at) VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 settings_json=excluded.settings_json,updated_at=excluded.updated_at""",
            (int(user_id), _json_dump(payload), now_text()),
        )
        return payload

    @staticmethod
    def transcription_config(value: Mapping[str, Any] | None) -> TranscriptionConfig:
        data = dict(value or {})
        return TranscriptionConfig(
            mode=str(data.get("mode") or MODE_BALANCED),
            selected_model=str(data.get("selected_model") or ""),
            language=str(data.get("language") or "zh"),
            model_paths={
                str(key): str(path)
                for key, path in dict(
                    data.get("model_paths") or data.get("whisper_model_paths") or {}
                ).items()
            },
            device=str(data.get("device") or "cpu"),
            compute_type=str(data.get("compute_type") or "int8"),
            vad_enabled=bool(data.get("vad_enabled", True)),
            add_punctuation=bool(data.get("add_punctuation", True)),
            merge_short_segments=bool(data.get("merge_short_segments", True)),
            remove_fillers=bool(data.get("remove_fillers", False)),
            keywords=parse_keywords(data.get("keywords") or []),
        )

    def set_transcript_state(
        self,
        user_id: int,
        material_id: str,
        status: str,
        error: str = "",
    ) -> None:
        self.get_material(user_id, material_id)
        processing = "正在识别文案" if status in {"等待提取", "正在提取"} else (
            "处理失败" if status == "提取失败" else "待处理"
        )
        self.database.execute(
            """UPDATE material_items SET transcript_status=?, processing_status=?,
               error_message=?, updated_at=? WHERE id=? AND user_id=?""",
            (status, processing, error, now_text(), str(material_id), int(user_id)),
        )

    def transcribe_material(
        self,
        user_id: int,
        material_id: str,
        config_value: Mapping[str, Any] | None,
        runtime: Any,
        temp_audio: Path,
    ) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        metadata = MediaMetadata(**item["metadata"])
        if not metadata.has_audio:
            raise ValueError("当前视频没有音频，无法提取口播文案。")
        config = self.transcription_config(config_value)
        self.set_transcript_state(user_id, material_id, "正在提取")
        service = TranscriptionService(str(self.ffmpeg_path), str(self.ffprobe_path), config)
        result = service.transcribe_video(
            Path(item["source_path"]), temp_audio, float(metadata.duration), runtime
        )
        runtime.check_cancelled()
        self.save_transcription_result(user_id, material_id, result)
        return self.get_transcript(user_id, material_id)

    def save_transcription_result(
        self, user_id: int, material_id: str, result: TranscriptionResult
    ) -> None:
        self.get_material(user_id, material_id)
        status = "文案已提取" if result.quality == "正常" else "文案已提取，但准确率可能较低"
        self.database.execute(
            """UPDATE material_items SET transcript_status=?, transcript_json=?,
               transcript_text=?, transcript_user_edited=0,
               processing_status='待处理', error_message='', updated_at=?
               WHERE id=? AND user_id=?""",
            (
                status,
                _json_dump(result.to_record()),
                result.display_text,
                now_text(),
                str(material_id),
                int(user_id),
            ),
        )

    def get_transcript(self, user_id: int, material_id: str) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        return {
            "material_id": item["id"],
            "status": item["transcript_status"],
            "display_text": item["transcript_text"],
            "was_edited": item["transcript_was_edited"],
            "result": item["transcript"],
        }

    def save_text_segments(
        self, user_id: int, material_id: str, segments: Iterable[Mapping[str, Any]]
    ) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        rows: list[dict[str, Any]] = []
        previous_end = 0.0
        duration = float(item.get("metadata", {}).get("duration") or 0)
        for index, raw in enumerate(segments, start=1):
            text = str(raw.get("text") or "")
            start = max(previous_end, float(raw.get("start", raw.get("start_time", previous_end)) or 0))
            end = float(raw.get("end", raw.get("end_time", start)) or start)
            if duration:
                end = min(duration, end)
            if end < start:
                raise ValueError(f"第 {index} 段结束时间不能早于开始时间。")
            row = dict(raw)
            row.update({"start": start, "end": end, "text": text})
            rows.append(row)
            previous_end = end
        transcript = dict(item["transcript"])
        transcript["segments"] = rows
        visible = "\n".join(row["text"].strip() for row in rows if row["text"].strip())
        self.database.execute(
            """UPDATE material_items SET transcript_json=?,transcript_text=?,
               transcript_user_edited=1,updated_at=? WHERE id=? AND user_id=?""",
            (_json_dump(transcript), visible, now_text(), str(material_id), int(user_id)),
        )
        # Keep chapter drafts user-controlled once created; initialize only
        # when no draft exists, matching ChapterDirectoryState semantics.
        state = ChapterDirectoryState.from_mapping(item["chapter_directory"])
        if state.ensure_from_texts(row["text"] for row in rows):
            self.save_chapter_directory_state(user_id, material_id, state.to_dict())
        return self.get_material(user_id, material_id)

    def save_transcript_edit(self, user_id: int, material_id: str, text: str) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        cleaned = str(text or "").strip()
        transcript = dict(item["transcript"])
        # 手工修改完整文案后，旧识别分段已不再与正文一一对应。
        # 清掉旧分段，避免随后生成章节/拆片时悄悄继续使用过期文案。
        if cleaned != str(item.get("transcript_text") or "").strip():
            transcript["segments"] = []
        self.database.execute(
            """UPDATE material_items SET transcript_text=?, transcript_json=?, transcript_user_edited=1,
               updated_at=? WHERE id=? AND user_id=?""",
            (cleaned, _json_dump(transcript), now_text(), str(material_id), int(user_id)),
        )
        return self.get_transcript(user_id, material_id)

    def clear_transcript(self, user_id: int, material_id: str) -> dict[str, Any]:
        self.get_material(user_id, material_id)
        self.database.execute(
            """UPDATE material_items SET transcript_status='文案未提取', transcript_json='{}',
               transcript_text='',transcript_user_edited=0,
               split_plan_json='{}',updated_at=? WHERE id=? AND user_id=?""",
            (now_text(), str(material_id), int(user_id)),
        )
        return self.get_transcript(user_id, material_id)

    @staticmethod
    def _restore_split_plan(value: Mapping[str, Any] | None, item: dict[str, Any]) -> SplitPlan:
        data = dict(value or {})
        plan = SplitPlan(
            video_path=str(data.get("video_path") or item["source_path"]),
            video_duration=float(data.get("video_duration") or item.get("metadata", {}).get("duration") or 0),
            segments=list(data.get("segments") or []),
            status=str(data.get("status") or "尚未生成"),
            message=str(data.get("message") or ""),
        )
        if data.get("selected_segment_id") is not None:
            plan.select(int(data["selected_segment_id"]))
        return plan

    def _save_split_plan(self, user_id: int, material_id: str, plan: SplitPlan) -> dict[str, Any]:
        payload = plan.to_dict()
        self.database.execute(
            """UPDATE material_items SET split_plan_json=?, processing_status=?,updated_at=?
               WHERE id=? AND user_id=?""",
            (
                _json_dump(payload),
                "拆片方案待确认" if plan.segments else "待处理",
                now_text(),
                str(material_id),
                int(user_id),
            ),
        )
        return payload

    def generate_split_plan(
        self, user_id: int, material_id: str, settings: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        transcript = item["transcript"]
        segments = list(transcript.get("segments") or [])
        options = dict(settings or {})
        options.setdefault(
            "transcript_text",
            item["transcript_text"],
        )
        result = generate_core_split_plan(
            item["source_path"], item.get("metadata", {}).get("duration", 0), segments, options
        )
        if not result.get("success"):
            raise ValueError(str(result.get("message") or "无法生成拆片方案。"))
        plan = SplitPlan(
            video_path=item["source_path"],
            video_duration=float(item.get("metadata", {}).get("duration") or 0),
            segments=result["segments"],
            status="拆片方案待确认",
            message=str(result.get("message") or ""),
        )
        return self._save_split_plan(user_id, material_id, plan)

    def apply_split_action(
        self,
        user_id: int,
        material_id: str,
        action: str,
        values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        plan = self._restore_split_plan(item["split_plan"], item)
        data = dict(values or {})
        if action == "select":
            plan.select(int(data["segment_id"]))
        elif action == "update":
            plan.update_segment(
                int(data["segment_id"]), float(data["start_time"]), float(data["end_time"])
            )
        elif action == "split":
            plan.split_segment(int(data["segment_id"]), float(data["split_time"]))
        elif action == "merge":
            plan.merge_segment(int(data["segment_id"]), int(data.get("direction", 1)))
        elif action == "delete":
            plan.delete_segment(int(data["segment_id"]))
        elif action == "clear":
            plan.clear(str(data.get("message") or ""))
        else:
            raise ValueError(f"不支持的拆片操作：{action}")
        return self._save_split_plan(user_id, material_id, plan)

    def chapter_directory_state(self, user_id: int, material_id: str) -> dict[str, Any]:
        item = self.get_material(user_id, material_id)
        state = ChapterDirectoryState.from_mapping(item["chapter_directory"])
        if not state.project_name:
            state.project_name = f"{Path(item['source_path']).stem}混剪项目"
        texts = [
            str(segment.get("text") or "").strip()
            for segment in list(item["transcript"].get("segments") or [])
        ]
        if not any(texts):
            visible = item["transcript_text"]
            texts = [line.strip() for line in visible.splitlines() if line.strip()]
        state.ensure_from_texts(texts)
        return state.to_dict()

    def save_chapter_directory_state(
        self, user_id: int, material_id: str, value: Mapping[str, Any]
    ) -> dict[str, Any]:
        self.get_material(user_id, material_id)
        state = ChapterDirectoryState.from_mapping(value)
        payload = state.to_dict()
        self.database.execute(
            """UPDATE material_items SET chapter_directory_json=?,updated_at=?
               WHERE id=? AND user_id=?""",
            (_json_dump(payload), now_text(), str(material_id), int(user_id)),
        )
        return payload

    def preview_chapter_directories(
        self,
        user_id: int,
        material_id: str,
        value: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # The browser may send an edited state.  Persisting it before preview
        # makes a later confirmed background creation use the exact previewed
        # version, even when the page is closed in between.
        state = ChapterDirectoryState.from_mapping(
            value if value is not None else self.chapter_directory_state(user_id, material_id)
        )
        if state.base_directory:
            self.validate_output_directory(state.base_directory, must_exist=False)
        plan = prepare_chapter_directory_plan(state)
        self.save_chapter_directory_state(user_id, material_id, state.to_dict())
        return {
            "project_path": str(plan.project_path),
            "project_name": plan.project_name,
            "base_directory": str(plan.base_directory),
            "warnings": list(plan.warnings),
            "preview": format_directory_preview(plan),
            "chapters": [
                {
                    "segment_id": chapter.segment.segment_id,
                    "order": chapter.segment.order,
                    "folder_name": chapter.folder_name,
                    "requested_folder_name": chapter.requested_folder_name,
                    "folder_path": str(chapter.folder_path),
                    "already_exists": chapter.already_exists,
                }
                for chapter in plan.chapters
            ],
            "state": state.to_dict(),
        }

    def create_chapter_directories(
        self,
        user_id: int,
        material_id: str,
        value: Mapping[str, Any] | None = None,
        *,
        log: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        state = ChapterDirectoryState.from_mapping(
            value if value is not None else self.chapter_directory_state(user_id, material_id)
        )
        if state.base_directory:
            self.validate_output_directory(state.base_directory, must_exist=False)
        plan = prepare_chapter_directory_plan(state)
        result = create_core_chapter_directories(plan, log=log)
        state.last_generated_at = now_text()
        state.last_project_path = str(result.project_path)
        state.last_summary = result.summary
        self.save_chapter_directory_state(user_id, material_id, state.to_dict())
        return {
            "project_path": str(result.project_path),
            "created": result.created,
            "existing": result.existing,
            "failed": result.failed,
            "summary": result.summary,
            "records": [record.to_dict() for record in result.records],
            "newly_created_paths": list(result.newly_created_paths),
            "mapping_json_path": result.mapping_json_path,
            "mapping_text_path": result.mapping_text_path,
            "mapping_error": result.mapping_error,
            "state": state.to_dict(),
        }


__all__ = [
    "ChapterDirectoryValidationError",
    "MATERIAL_SCHEMA",
    "MaterialNotFoundError",
    "MaterialService",
]
