# -*- coding: utf-8 -*-
"""混剪章节目录的校验、创建和映射文件服务。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Callable
from uuid import uuid4

from chapter_directory_models import (
    FOLDER_NAME_SEPARATOR,
    ChapterDirectoryState,
    SegmentedTextDraft,
    build_folder_name,
    sanitize_folder_name,
)


MAX_SAFE_WINDOWS_PATH = 240
MAPPING_JSON_NAME = "章节映射.json"
MAPPING_TEXT_NAME = "章节说明.txt"


class ChapterDirectoryValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


@dataclass(slots=True)
class PreparedChapterDirectory:
    segment: SegmentedTextDraft
    folder_name: str
    requested_folder_name: str
    folder_path: Path
    already_exists: bool = False


@dataclass(slots=True)
class ChapterDirectoryPlan:
    state: ChapterDirectoryState
    project_name: str
    base_directory: Path
    project_path: Path
    chapters: list[PreparedChapterDirectory]
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ChapterCreateRecord:
    segment_id: str
    order: int
    folder_name: str
    requested_folder_name: str
    text: str
    folder_path: str
    status: str
    error: str = ""

    def to_dict(self):
        return {
            "segment_id": self.segment_id,
            "order": self.order,
            "folder_name": self.folder_name,
            "requested_folder_name": self.requested_folder_name,
            "text": self.text,
            "folder_path": self.folder_path,
            "status": self.status,
            "error": self.error,
        }


@dataclass(slots=True)
class ChapterDirectoryResult:
    project_path: Path
    created: int = 0
    existing: int = 0
    failed: int = 0
    records: list[ChapterCreateRecord] = field(default_factory=list)
    newly_created_paths: list[str] = field(default_factory=list)
    mapping_json_path: str = ""
    mapping_text_path: str = ""
    mapping_error: str = ""

    @property
    def summary(self) -> str:
        return f"新建 {self.created} 个，已存在 {self.existing} 个，失败 {self.failed} 个"


def _existing_writable_parent(path: Path) -> Path | None:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    if current.exists() and current.is_dir():
        return current
    return None


def prepare_chapter_directory_plan(state: ChapterDirectoryState) -> ChapterDirectoryPlan:
    errors: list[str] = []
    warnings: list[str] = []
    raw_project_name = str(state.project_name or "").strip()
    raw_base = str(state.base_directory or "").strip()
    if not raw_project_name:
        errors.append("项目总文件夹名称不能为空。")
    if not raw_base:
        errors.append("请选择章节目录的总保存位置。")
    selected = [segment for segment in state.segmented_text_draft if segment.create_folder]
    if not selected:
        errors.append("请至少勾选一个需要创建的章节。")
    if errors:
        raise ChapterDirectoryValidationError(errors)

    project_name = sanitize_folder_name(raw_project_name, fallback="")
    if not project_name:
        errors.append("项目总文件夹名称清理后为空，请重新填写。")
    elif project_name != raw_project_name:
        warnings.append(f"项目名称含Windows非法字符，实际将使用：{project_name}")
    base_directory = Path(raw_base).expanduser()
    if base_directory.exists() and not base_directory.is_dir():
        errors.append(f"总保存位置不是文件夹：{base_directory}")
    elif not base_directory.exists():
        warnings.append(f"总保存位置尚不存在，确认后将创建：{base_directory}")
    writable_parent = _existing_writable_parent(base_directory)
    if writable_parent is None:
        errors.append(f"找不到可创建目录的上级位置：{base_directory}")
    elif not os.access(writable_parent, os.W_OK):
        errors.append(f"总保存位置不可写：{writable_parent}")

    project_path = base_directory / project_name
    if project_path.is_dir():
        warnings.append("项目总文件夹已经存在，将保留其中全部内容，只创建缺失章节。")
    if len(str(project_path)) > MAX_SAFE_WINDOWS_PATH:
        errors.append(f"项目完整路径过长（{len(str(project_path))}字符），请缩短保存位置或项目名称。")

    chapters: list[PreparedChapterDirectory] = []
    used_names: dict[str, int] = {}
    for segment in selected:
        raw_title = str(segment.folder_title or "").strip()
        if not raw_title:
            errors.append(f"第{segment.order:02d}章文件夹标题为空。")
            continue
        safe_title = sanitize_folder_name(raw_title)
        if not safe_title:
            errors.append(f"第{segment.order:02d}章文件夹标题清理后为空。")
            continue
        requested_name = build_folder_name(segment.order, safe_title)
        actual_name = (
            segment.created_folder_name
            if segment.folder_created and segment.created_folder_name
            else requested_name
        )
        if safe_title != raw_title:
            warnings.append(f"第{segment.order:02d}章含非法字符，实际标题：{safe_title}")
        duplicate_key = actual_name.casefold()
        if duplicate_key in used_names:
            errors.append(
                f"第{segment.order:02d}章与第{used_names[duplicate_key]:02d}章目录重名：{actual_name}"
            )
        else:
            used_names[duplicate_key] = segment.order
        folder_path = Path(segment.folder_path) if segment.folder_created and segment.folder_path else project_path / actual_name
        if len(str(folder_path)) > MAX_SAFE_WINDOWS_PATH:
            errors.append(f"第{segment.order:02d}章完整路径过长：{folder_path}")
        if folder_path.exists() and not folder_path.is_dir():
            warnings.append(
                f"第{segment.order:02d}章目标位置存在同名文件，本章会记录失败，其他章节继续：{folder_path}"
            )
        chapters.append(
            PreparedChapterDirectory(
                segment=segment,
                folder_name=actual_name,
                requested_folder_name=requested_name,
                folder_path=folder_path,
                already_exists=folder_path.is_dir(),
            )
        )
    if errors:
        raise ChapterDirectoryValidationError(errors)
    return ChapterDirectoryPlan(
        state=state,
        project_name=project_name,
        base_directory=base_directory,
        project_path=project_path,
        chapters=chapters,
        warnings=warnings,
    )


def format_directory_preview(plan: ChapterDirectoryPlan) -> str:
    count = len(plan.chapters)
    lines = [f"即将处理 {count} 个章节文件夹：", "", plan.project_name]
    for index, chapter in enumerate(plan.chapters):
        connector = "└─" if index == count - 1 else "├─"
        suffix = "（已存在，保留）" if chapter.already_exists else ""
        if chapter.folder_name != chapter.requested_folder_name:
            suffix = f"（已创建目录保持为：{chapter.folder_name}）"
            display_name = chapter.requested_folder_name
        else:
            display_name = chapter.folder_name
        lines.append(f"{connector} {display_name}{suffix}")
    if plan.warnings:
        lines.extend(("", "注意：", *[f"- {warning}" for warning in plan.warnings]))
    return "\n".join(lines)


def _atomic_write_text(path: Path, text: str):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except Exception:
            pass


def _merged_mapping_records(path: Path, current_records: list[dict]) -> list[dict]:
    previous: list[dict] = []
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            previous = list(payload.get("chapters") or []) if isinstance(payload, dict) else []
        except Exception:
            previous = []
    current_names = {str(record.get("folder_name", "")).casefold() for record in current_records}
    preserved = [
        record for record in previous
        if str(record.get("folder_name", "")).casefold() not in current_names
    ]
    return [*preserved, *current_records]


def create_chapter_directories(
    plan: ChapterDirectoryPlan,
    log: Callable[[str], None] | None = None,
) -> ChapterDirectoryResult:
    emit = log or (lambda _message: None)
    result = ChapterDirectoryResult(project_path=plan.project_path)
    emit("开始生成混剪章节目录")
    emit(f"项目目录：{plan.project_path}")
    emit(f"需要处理 {len(plan.chapters)} 个章节文件夹")
    plan.project_path.mkdir(parents=True, exist_ok=True)

    for chapter in plan.chapters:
        segment = chapter.segment
        try:
            if chapter.folder_path.exists():
                if not chapter.folder_path.is_dir():
                    raise FileExistsError("同名路径是文件，不是文件夹")
                status = "已存在，已保留"
                result.existing += 1
                emit(f"已存在并保留：{chapter.folder_name}")
            else:
                chapter.folder_path.mkdir()
                status = "新建成功"
                result.created += 1
                result.newly_created_paths.append(str(chapter.folder_path))
                emit(f"创建成功：{chapter.folder_name}")
            segment.folder_created = True
            segment.folder_path = str(chapter.folder_path)
            segment.created_folder_name = chapter.folder_name
            segment.create_status = status
            segment.create_error = ""
            record = ChapterCreateRecord(
                segment_id=segment.segment_id,
                order=segment.order,
                folder_name=chapter.folder_name,
                requested_folder_name=chapter.requested_folder_name,
                text=segment.text,
                folder_path=str(chapter.folder_path),
                status=status,
            )
        except Exception as exc:
            result.failed += 1
            segment.create_status = "创建失败"
            segment.create_error = str(exc)
            emit(f"创建失败：{chapter.folder_name}；路径：{chapter.folder_path}；原因：{exc}；可以重试")
            record = ChapterCreateRecord(
                segment_id=segment.segment_id,
                order=segment.order,
                folder_name=chapter.folder_name,
                requested_folder_name=chapter.requested_folder_name,
                text=segment.text,
                folder_path=str(chapter.folder_path),
                status="创建失败",
                error=str(exc),
            )
        result.records.append(record)

    mapping_path = plan.project_path / MAPPING_JSON_NAME
    text_path = plan.project_path / MAPPING_TEXT_NAME
    try:
        current = [record.to_dict() for record in result.records]
        chapters = _merged_mapping_records(mapping_path, current)
        payload = {
            "project_name": plan.project_name,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "folder_separator": FOLDER_NAME_SEPARATOR,
            "chapters": chapters,
        }
        _atomic_write_text(mapping_path, json.dumps(payload, ensure_ascii=False, indent=2))
        description = "\n\n".join(
            f"{record['folder_name']}\n对应文案：{record.get('text', '')}\n状态：{record.get('status', '')}"
            for record in chapters
        )
        _atomic_write_text(text_path, description)
        result.mapping_json_path = str(mapping_path)
        result.mapping_text_path = str(text_path)
        emit("章节映射文件生成成功")
    except Exception as exc:
        result.mapping_error = str(exc)
        emit(f"章节映射文件生成失败：{exc}；已创建的文件夹保持不变")
    emit(f"目录创建完成：{result.summary}")
    return result
