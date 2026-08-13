# -*- coding: utf-8 -*-
"""拆片方案接口（第一阶段为可替换的模拟实现）。

下一阶段的真实算法应保持 ``generate_split_plan`` 的输入输出契约，
并仅替换本模块内部实现；界面层无需负责拆片计算。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from split_models import MIN_SEGMENT_SECONDS, SplitSegment


def _value(segment: Any, name: str, fallback: Any = None):
    if isinstance(segment, Mapping):
        return segment.get(name, fallback)
    return getattr(segment, name, fallback)


def _transcript_texts(transcript_segments: Iterable[Any]) -> list[str]:
    return [str(_value(segment, "text", "") or "").strip() for segment in transcript_segments]


def generate_split_plan(
    video_path,
    video_duration,
    transcript_segments,
    split_settings=None,
):
    """返回标准化的模拟拆片结果，不读取或切割视频文件。

    返回结构与后续真实算法保持一致：
    ``{"success": bool, "segments": list[dict], "message": str}``。
    """
    try:
        duration = max(0.0, float(video_duration or 0.0))
        settings = dict(split_settings or {})
        source_path = str(Path(video_path)) if video_path else ""
        transcript_items = list(transcript_segments or [])
        fallback_text = str(settings.get("transcript_text", "") or "").strip()
        if not source_path:
            return {"success": False, "segments": [], "message": "请先选择一条视频。"}
        if duration < MIN_SEGMENT_SECONDS:
            return {"success": False, "segments": [], "message": "视频时长无效，无法生成拆片预览。"}
        if not transcript_items and not fallback_text:
            return {
                "success": False,
                "segments": [],
                "message": "尚未生成拆片方案，请先完成文案识别并生成拆片方案。",
            }

        standardized: list[SplitSegment] = []
        for item in transcript_items:
            start = max(0.0, float(_value(item, "start", _value(item, "start_time", 0.0)) or 0.0))
            end = min(duration, float(_value(item, "end", _value(item, "end_time", 0.0)) or 0.0))
            text = str(_value(item, "text", "") or "").strip()
            if end - start < MIN_SEGMENT_SECONDS:
                continue
            if standardized and start < standardized[-1].end_time:
                start = standardized[-1].end_time
            if end - start < MIN_SEGMENT_SECONDS:
                continue
            standardized.append(
                SplitSegment(
                    segment_id=len(standardized) + 1,
                    start_time=start,
                    end_time=end,
                    text=text or "（该时间段暂无文案）",
                    split_reason="模拟数据（文案时间轴）",
                )
            )

        if not standardized:
            requested_count = int(settings.get("mock_segment_count", 3) or 3)
            count = max(1, min(8, requested_count))
            count = min(count, max(1, int(duration / MIN_SEGMENT_SECONDS)))
            texts = [value for value in _transcript_texts(transcript_items) if value]
            if not texts and fallback_text:
                texts = [line.strip() for line in fallback_text.splitlines() if line.strip()]
            for index in range(count):
                start = duration * index / count
                end = duration if index == count - 1 else duration * (index + 1) / count
                text = texts[index] if index < len(texts) else (texts[-1] if texts else "（模拟片段，等待真实算法）")
                standardized.append(
                    SplitSegment(
                        segment_id=index + 1,
                        start_time=start,
                        end_time=end,
                        text=text,
                        split_reason="模拟数据",
                    )
                )

        if not standardized:
            return {"success": False, "segments": [], "message": "没有可用于预览的有效拆片时间。"}
        standardized[0].selected = True
        return {
            "success": True,
            "segments": [segment.to_dict() for segment in standardized],
            "message": "已生成模拟拆片方案；真实视频切割将在下一阶段接入。",
        }
    except Exception as exc:
        return {"success": False, "segments": [], "message": f"模拟拆片方案生成失败：{exc}"}
