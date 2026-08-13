# -*- coding: utf-8 -*-
"""分段文案与混剪章节目录的独立数据模型。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Iterable, Mapping
from uuid import uuid4


FOLDER_NAME_SEPARATOR = "-"
DEFAULT_FOLDER_TITLE_LIMIT = 20
MAX_FOLDER_TITLE_LENGTH = 30
WINDOWS_INVALID_NAME_PATTERN = re.compile(r'[\\/:*?"<>|]')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


def new_segment_id() -> str:
    return f"seg_{uuid4().hex[:12]}"


def sanitize_folder_name(
    name: str,
    *,
    fallback: str = "未命名章节",
    max_length: int = MAX_FOLDER_TITLE_LENGTH,
) -> str:
    """返回可用于 Windows 文件夹标题的安全文本，不包含自动序号。"""
    value = WINDOWS_INVALID_NAME_PATTERN.sub(" ", str(name or ""))
    value = re.sub(r"\s+", " ", value).strip().rstrip(". ")
    fallback_value = str(fallback or "").strip()
    if not value:
        value = fallback_value
    if not value:
        return ""
    value = value[: max(1, int(max_length))].rstrip(". ")
    reserved_key = value.split(".", 1)[0].upper()
    if reserved_key in WINDOWS_RESERVED_NAMES:
        value = f"{value}_安全"
    return value or fallback_value


def default_folder_title(text: str) -> str:
    """第一版稳定规则：清理文案后截取前20个字符，不调用AI。"""
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    value = value.rstrip("，。！？；、,.!?;：:…—－_ ")
    value = sanitize_folder_name(value, max_length=DEFAULT_FOLDER_TITLE_LIMIT)
    return value or "未命名章节"


def format_folder_order(order: int) -> str:
    value = max(1, int(order))
    return f"{value:02d}"


def build_folder_name(order: int, folder_title: str) -> str:
    title = sanitize_folder_name(folder_title)
    return f"{format_folder_order(order)}{FOLDER_NAME_SEPARATOR}{title}"


@dataclass(slots=True)
class SegmentedTextDraft:
    segment_id: str
    order: int
    text: str
    folder_title: str
    create_folder: bool = True
    folder_created: bool = False
    folder_path: str = ""
    folder_title_custom: bool = False
    created_folder_name: str = ""
    create_status: str = "待创建"
    create_error: str = ""

    def __post_init__(self):
        self.segment_id = str(self.segment_id or new_segment_id())
        self.order = max(1, int(self.order or 1))
        self.text = str(self.text or "")
        self.folder_title = sanitize_folder_name(
            self.folder_title or default_folder_title(self.text)
        )
        self.folder_path = str(self.folder_path or "")
        self.created_folder_name = str(self.created_folder_name or "")
        self.create_status = str(self.create_status or "待创建")
        self.create_error = str(self.create_error or "")

    @property
    def folder_name(self) -> str:
        return build_folder_name(self.order, self.folder_title)

    @property
    def effective_folder_name(self) -> str:
        if self.folder_created and self.created_folder_name:
            return self.created_folder_name
        return self.folder_name

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["folder_name"] = self.folder_name
        return data

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "SegmentedTextDraft") -> "SegmentedTextDraft":
        if isinstance(value, cls):
            return cls(**{key: val for key, val in value.to_dict().items() if key != "folder_name"})
        return cls(
            segment_id=value.get("segment_id", ""),
            order=value.get("order", 1),
            text=value.get("text", ""),
            folder_title=value.get("folder_title", ""),
            create_folder=bool(value.get("create_folder", True)),
            folder_created=bool(value.get("folder_created", False)),
            folder_path=value.get("folder_path", ""),
            folder_title_custom=bool(value.get("folder_title_custom", False)),
            created_folder_name=value.get("created_folder_name", ""),
            create_status=value.get("create_status", "待创建"),
            create_error=value.get("create_error", ""),
        )


@dataclass(slots=True)
class ChapterDirectoryState:
    project_name: str = ""
    base_directory: str = ""
    segmented_text_draft: list[SegmentedTextDraft] = field(default_factory=list)
    last_generated_at: str = ""
    last_project_path: str = ""
    last_summary: str = ""
    detached_folders: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self.project_name = str(self.project_name or "")
        self.base_directory = str(self.base_directory or "")
        self.segmented_text_draft = [
            SegmentedTextDraft.from_mapping(segment)
            for segment in list(self.segmented_text_draft or [])
        ]
        self.detached_folders = [
            dict(folder)
            for folder in list(self.detached_folders or [])
            if isinstance(folder, Mapping)
        ]
        self.reindex()

    def reindex(self):
        for order, segment in enumerate(self.segmented_text_draft, start=1):
            segment.order = order

    def get(self, segment_id: str) -> SegmentedTextDraft | None:
        return next(
            (segment for segment in self.segmented_text_draft if segment.segment_id == str(segment_id)),
            None,
        )

    def ensure_from_texts(self, texts: Iterable[str]) -> bool:
        """仅在草稿为空时初始化，避免覆盖用户编辑和自定义文件夹标题。"""
        if self.segmented_text_draft:
            return False
        cleaned = [str(text or "").strip() for text in texts if str(text or "").strip()]
        self.segmented_text_draft = [
            SegmentedTextDraft(
                segment_id=new_segment_id(),
                order=index,
                text=text,
                folder_title=default_folder_title(text),
            )
            for index, text in enumerate(cleaned, start=1)
        ]
        return bool(self.segmented_text_draft)

    def insert_after(self, segment_id: str | None, text: str = "") -> SegmentedTextDraft:
        segment = SegmentedTextDraft(
            segment_id=new_segment_id(),
            order=len(self.segmented_text_draft) + 1,
            text=text,
            folder_title=default_folder_title(text),
        )
        if segment_id is None:
            self.segmented_text_draft.append(segment)
        else:
            current = self.get(segment_id)
            index = self.segmented_text_draft.index(current) + 1 if current else len(self.segmented_text_draft)
            self.segmented_text_draft.insert(index, segment)
        self.reindex()
        return segment

    def split_at(self, segment_id: str, offset: int) -> SegmentedTextDraft:
        """在真实字符偏移处拆分，原段保留ID和目录配置，新段使用新ID。"""
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要拆分的分段文案。")
        text = str(segment.text or "")
        split_offset = max(0, min(len(text), int(offset)))
        segment.text = text[:split_offset]
        return self.insert_after(segment_id, text[split_offset:])

    def delete(self, segment_id: str) -> SegmentedTextDraft:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要删除的分段文案。")
        self.segmented_text_draft.remove(segment)
        self.reindex()
        return segment

    def move(self, segment_id: str, direction: int) -> bool:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要调整顺序的分段文案。")
        index = self.segmented_text_draft.index(segment)
        target = index - 1 if direction < 0 else index + 1
        if target < 0 or target >= len(self.segmented_text_draft):
            return False
        self.segmented_text_draft[index], self.segmented_text_draft[target] = (
            self.segmented_text_draft[target], self.segmented_text_draft[index]
        )
        self.reindex()
        return True

    def merge_with_next(self, segment_id: str) -> SegmentedTextDraft:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要合并的分段文案。")
        index = self.segmented_text_draft.index(segment)
        if index + 1 >= len(self.segmented_text_draft):
            raise ValueError("当前分段后面没有可以合并的内容。")
        following = self.segmented_text_draft[index + 1]
        segment.text = f"{segment.text}{following.text}"
        self.segmented_text_draft.pop(index + 1)
        self.reindex()
        return following

    def record_detached_folder(self, segment: SegmentedTextDraft):
        """仅记录已创建目录脱离结构的事实，不触碰磁盘目录。"""
        if not segment.folder_created:
            return
        folder_name = segment.created_folder_name or segment.folder_name
        folder_path = segment.folder_path
        key = (str(folder_path).casefold(), str(folder_name).casefold())
        for record in self.detached_folders:
            existing = (
                str(record.get("folder_path", "")).casefold(),
                str(record.get("folder_name", "")).casefold(),
            )
            if existing == key:
                return
        self.detached_folders.append({
            "segment_id": segment.segment_id,
            "folder_name": folder_name,
            "folder_path": folder_path,
            "status": "已脱离当前分段结构",
        })

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "base_directory": self.base_directory,
            "segmented_text_draft": [segment.to_dict() for segment in self.segmented_text_draft],
            "last_generated_at": self.last_generated_at,
            "last_project_path": self.last_project_path,
            "last_summary": self.last_summary,
            "detached_folders": [dict(folder) for folder in self.detached_folders],
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "ChapterDirectoryState":
        data = dict(value or {})
        return cls(
            project_name=data.get("project_name", ""),
            base_directory=data.get("base_directory", ""),
            segmented_text_draft=data.get("segmented_text_draft", []),
            last_generated_at=data.get("last_generated_at", ""),
            last_project_path=data.get("last_project_path", ""),
            last_summary=data.get("last_summary", ""),
            detached_folders=data.get("detached_folders", []),
        )
