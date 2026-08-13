# -*- coding: utf-8 -*-
"""拆片第一阶段的统一数据模型。

界面、时间轴和后续真实拆片算法都通过这里读写同一份片段数据。
本模块只管理数据与安全校验，不执行任何视频切割。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping


MATERIAL_TASK_STATUSES = (
    "待处理",
    "正在读取",
    "正在识别文案",
    "正在分析拆片点",
    "拆片方案待确认",
    "正在导出",
    "已完成",
    "处理失败",
)

SEGMENT_STATUSES = ("待确认", "已确认", "已修改", "已导出", "导出失败")
MIN_SEGMENT_SECONDS = 0.05
TIME_EPSILON = 0.001


@dataclass(slots=True)
class SplitSegment:
    segment_id: int
    start_time: float
    end_time: float
    duration: float = 0.0
    text: str = ""
    split_reason: str = "模拟数据"
    status: str = "待确认"
    selected: bool = False
    output_path: str = ""

    def __post_init__(self):
        self.segment_id = int(self.segment_id)
        self.start_time = float(self.start_time)
        self.end_time = float(self.end_time)
        self.text = str(self.text or "")
        self.split_reason = str(self.split_reason or "模拟数据")
        self.status = self.status if self.status in SEGMENT_STATUSES else "待确认"
        self.output_path = str(self.output_path or "")
        self.recalculate()

    def recalculate(self):
        self.duration = max(0.0, self.end_time - self.start_time)
        return self.duration

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "SplitSegment") -> "SplitSegment":
        if isinstance(value, cls):
            return cls(**value.to_dict())
        return cls(
            segment_id=value.get("segment_id", 0),
            start_time=value.get("start_time", 0.0),
            end_time=value.get("end_time", 0.0),
            duration=value.get("duration", 0.0),
            text=value.get("text", ""),
            split_reason=value.get("split_reason", "模拟数据"),
            status=value.get("status", "待确认"),
            selected=bool(value.get("selected", False)),
            output_path=value.get("output_path", ""),
        )


@dataclass(slots=True)
class SplitPlan:
    video_path: str = ""
    video_duration: float = 0.0
    segments: list[SplitSegment] = field(default_factory=list)
    status: str = "尚未生成"
    message: str = ""
    selected_segment_id: int | None = None

    def __post_init__(self):
        initial = list(self.segments)
        self.segments = []
        self.video_path = str(self.video_path or "")
        self.video_duration = max(0.0, float(self.video_duration or 0.0))
        if initial:
            self.replace_segments(initial, self.status, self.message)

    @property
    def selected_segment(self) -> SplitSegment | None:
        return self.get(self.selected_segment_id)

    def get(self, segment_id: int | None) -> SplitSegment | None:
        if segment_id is None:
            return None
        return next((segment for segment in self.segments if segment.segment_id == int(segment_id)), None)

    def _ordered(self) -> list[SplitSegment]:
        return sorted(self.segments, key=lambda segment: (segment.start_time, segment.end_time, segment.segment_id))

    def _validate(self, segments: Iterable[SplitSegment]):
        ordered = sorted(segments, key=lambda segment: (segment.start_time, segment.end_time, segment.segment_id))
        seen_ids: set[int] = set()
        previous: SplitSegment | None = None
        for segment in ordered:
            segment.recalculate()
            if segment.segment_id <= 0 or segment.segment_id in seen_ids:
                raise ValueError("片段编号必须是唯一的正整数。")
            if segment.start_time < -TIME_EPSILON:
                raise ValueError("片段开始时间不能为负数。")
            if segment.duration < MIN_SEGMENT_SECONDS - TIME_EPSILON:
                raise ValueError(f"每个片段至少需要 {MIN_SEGMENT_SECONDS:.2f} 秒。")
            if self.video_duration and segment.end_time > self.video_duration + TIME_EPSILON:
                raise ValueError("片段结束时间不能超过视频总时长。")
            if previous and segment.start_time < previous.end_time - TIME_EPSILON:
                raise ValueError("片段时间不能重叠。")
            seen_ids.add(segment.segment_id)
            previous = segment
        return ordered

    def replace_segments(
        self,
        segments: Iterable[Mapping[str, Any] | SplitSegment],
        status: str = "拆片方案待确认",
        message: str = "",
    ):
        converted = [SplitSegment.from_mapping(segment) for segment in segments]
        validated = self._validate(converted)
        self.segments = validated
        self.status = str(status or "拆片方案待确认")
        self.message = str(message or "")
        selected = next((segment for segment in self.segments if segment.selected), None)
        self.select(selected.segment_id if selected else (self.segments[0].segment_id if self.segments else None))

    def clear(self, message: str = ""):
        self.segments.clear()
        self.selected_segment_id = None
        self.status = "尚未生成"
        self.message = str(message or "")

    def select(self, segment_id: int | None) -> SplitSegment | None:
        selected = self.get(segment_id)
        self.selected_segment_id = selected.segment_id if selected else None
        for segment in self.segments:
            segment.selected = bool(selected and segment.segment_id == selected.segment_id)
        return selected

    def segment_at(self, seconds: float) -> SplitSegment | None:
        position = max(0.0, float(seconds or 0.0))
        return next(
            (
                segment
                for segment in self._ordered()
                if segment.start_time - TIME_EPSILON <= position < segment.end_time - TIME_EPSILON
            ),
            None,
        )

    def update_segment(self, segment_id: int, start_time: float, end_time: float) -> SplitSegment:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要修改的片段。")
        start = float(start_time)
        end = float(end_time)
        ordered = self._ordered()
        index = ordered.index(segment)
        previous = ordered[index - 1] if index > 0 else None
        following = ordered[index + 1] if index + 1 < len(ordered) else None
        if start < 0:
            raise ValueError("开始时间不能为负数。")
        if end - start < MIN_SEGMENT_SECONDS:
            raise ValueError("结束时间必须晚于开始时间。")
        if previous and start < previous.end_time - TIME_EPSILON:
            raise ValueError("开始时间不能早于上一片段的结束时间。")
        if following and end > following.start_time + TIME_EPSILON:
            raise ValueError("结束时间不能晚于下一片段的开始时间。")
        if self.video_duration and end > self.video_duration + TIME_EPSILON:
            raise ValueError("结束时间不能超过视频总时长。")
        segment.start_time = start
        segment.end_time = end
        segment.status = "已修改"
        segment.recalculate()
        self.segments = self._validate(self.segments)
        self.select(segment.segment_id)
        self.status = "拆片方案待确认"
        return segment

    def delete_segment(self, segment_id: int) -> SplitSegment:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要删除的片段。")
        ordered = self._ordered()
        index = ordered.index(segment)
        self.segments.remove(segment)
        remaining = self._ordered()
        fallback = remaining[min(index, len(remaining) - 1)] if remaining else None
        self.select(fallback.segment_id if fallback else None)
        self.status = "拆片方案待确认" if remaining else "尚未生成"
        return segment

    def split_segment(self, segment_id: int, split_time: float) -> tuple[SplitSegment, SplitSegment]:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要拆分的片段。")
        split_at = float(split_time)
        if split_at - segment.start_time < MIN_SEGMENT_SECONDS:
            raise ValueError("拆分位置距离片段开始时间过近。")
        if segment.end_time - split_at < MIN_SEGMENT_SECONDS:
            raise ValueError("拆分位置距离片段结束时间过近。")
        original_end = segment.end_time
        segment.end_time = split_at
        segment.status = "已修改"
        segment.split_reason = "手动拆分"
        segment.recalculate()
        next_id = max((item.segment_id for item in self.segments), default=0) + 1
        new_segment = SplitSegment(
            segment_id=next_id,
            start_time=split_at,
            end_time=original_end,
            text=segment.text,
            split_reason="手动拆分",
            status="已修改",
        )
        self.segments.append(new_segment)
        self.segments = self._validate(self.segments)
        self.select(new_segment.segment_id)
        self.status = "拆片方案待确认"
        return segment, new_segment

    def merge_segment(self, segment_id: int, direction: int) -> SplitSegment:
        segment = self.get(segment_id)
        if segment is None:
            raise ValueError("找不到需要合并的片段。")
        ordered = self._ordered()
        index = ordered.index(segment)
        target_index = index - 1 if direction < 0 else index + 1
        if target_index < 0 or target_index >= len(ordered):
            raise ValueError("当前方向没有可以合并的片段。")
        neighbor = ordered[target_index]
        left, right = (neighbor, segment) if neighbor.start_time <= segment.start_time else (segment, neighbor)
        left.end_time = right.end_time
        left.text = "\n".join(value for value in (left.text.strip(), right.text.strip()) if value)
        left.split_reason = "手动合并"
        left.status = "已修改"
        left.recalculate()
        self.segments.remove(right)
        self.segments = self._validate(self.segments)
        self.select(left.segment_id)
        self.status = "拆片方案待确认"
        return left

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_path": self.video_path,
            "video_duration": self.video_duration,
            "segments": [segment.to_dict() for segment in self._ordered()],
            "status": self.status,
            "message": self.message,
            "selected_segment_id": self.selected_segment_id,
        }


@dataclass(slots=True)
class SplitExportSettings:
    output_directory: str = ""
    naming_rule: str = "{原文件名}_片段_{序号}"
    keep_original_audio: bool = True
    export_full_transcript: bool = True
    export_segment_transcript: bool = True
    export_txt: bool = True
    export_srt: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "SplitExportSettings":
        data = dict(value or {})
        return cls(
            output_directory=str(data.get("output_directory", "") or ""),
            naming_rule=str(data.get("naming_rule", "{原文件名}_片段_{序号}") or "{原文件名}_片段_{序号}"),
            keep_original_audio=bool(data.get("keep_original_audio", True)),
            export_full_transcript=bool(data.get("export_full_transcript", True)),
            export_segment_transcript=bool(data.get("export_segment_transcript", True)),
            export_txt=bool(data.get("export_txt", True)),
            export_srt=bool(data.get("export_srt", False)),
        )
