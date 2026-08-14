# -*- coding: utf-8 -*-
"""素材处理工作台、任务记录和全局设置页面。"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import ctypes
from ctypes import wintypes
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
import tkinter as tk

import customtkinter as ctk

from chapter_directory_models import (
    FOLDER_NAME_SEPARATOR,
    ChapterDirectoryState,
    SegmentedTextDraft,
    build_folder_name,
    default_folder_title,
    sanitize_folder_name,
)
from chapter_directory_service import (
    ChapterDirectoryValidationError,
    create_chapter_directories,
    format_directory_preview,
    prepare_chapter_directory_plan,
)
from material_services import (
    FFmpegMaterialProcessor,
    FasterWhisperAdapter,
    MediaMetadata,
    OutputWorkspace,
    SubtitleRegion,
    TranscriptSegment,
    collect_video_files,
    calculate_contain_rect,
    export_transcript,
    extract_share_urls,
    format_transcript_display,
    import_to_chapter,
    normalize_media_path,
    probe_media,
)
from split_models import MATERIAL_TASK_STATUSES, SplitExportSettings, SplitPlan
from split_plan_service import generate_split_plan
from transcription_service import (
    DEFAULT_COMPUTE_TYPE,
    DEFAULT_LANGUAGE,
    ENGINE_WHISPER,
    MODE_ACCURATE,
    MODE_BALANCED,
    MODE_SPEED,
    SUPPORTED_MODELS,
    AudioDiagnostics,
    DetailedSegment,
    TranscriptionConfig,
    TranscriptionResult,
    TranscriptionService,
    detect_whisper_model_type,
    parse_keywords,
)

try:
    from PIL import Image, ImageTk
except Exception:
    Image = ImageTk = None


BG = "#F5F5F7"
CARD = "#FFFFFF"
SOFT = "#F7F7FA"
TEXT = "#1D1D1F"
MUTED = "#6E6E73"
BLUE = "#007AFF"
GREEN = "#087443"
RED = "#C9342F"


def _button(parent, text, command, primary=False, width=110):
    return ctk.CTkButton(
        parent, text=text, command=command, width=width, height=38, corner_radius=13,
        fg_color=BLUE if primary else "#FFFFFF",
        hover_color="#0066D6" if primary else "#EDEDF2",
        text_color="#FFFFFF" if primary else TEXT,
        font=("Microsoft YaHei UI", 12, "bold" if primary else "normal"),
    )


def _label(parent, text="", size=12, bold=False, color=TEXT, **kwargs):
    return ctk.CTkLabel(
        parent, text=text, text_color=color,
        font=("Microsoft YaHei UI", size, "bold" if bold else "normal"), **kwargs
    )


class _FutureMaterialWorkbenchPage(ctk.CTkFrame):
    def __init__(self, parent, app, task_queue):
        super().__init__(parent, fg_color=BG, corner_radius=0)
        self.app = app
        self.task_queue = task_queue
        self.items: dict[str, MediaMetadata] = {}
        self.selected_path = ""
        self.segments: list[TranscriptSegment] = []
        self.region: SubtitleRegion | None = None
        self.preview_photo = None
        self.preview_image_size = (1, 1)
        self.preview_offset = (0, 0)
        self.drag_start = None
        self.current_task_id = ""
        self._build()
        self.after(180, self._poll_events)

    def _build(self):
        title = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        title.pack(fill="x", padx=24, pady=(18, 12))
        _label(title, "素材处理工作台", 26, True).pack(side="left")
        self.status_var = tk.StringVar(value="可导入本地视频或解析分享文本")
        _label(title, textvariable=self.status_var, color=MUTED).pack(side="left", padx=18)

        columns = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        columns.pack(fill="both", expand=True, padx=24)
        self.left = ctk.CTkFrame(columns, fg_color=CARD, corner_radius=20, width=300)
        self.left.pack(side="left", fill="y", padx=(0, 14))
        self.left.pack_propagate(False)
        self.middle = ctk.CTkFrame(columns, fg_color=CARD, corner_radius=20, width=350)
        self.middle.pack(side="left", fill="y", padx=(0, 14))
        self.middle.pack_propagate(False)
        self.right = ctk.CTkFrame(columns, fg_color=CARD, corner_radius=20)
        self.right.pack(side="left", fill="both", expand=True)
        self._build_import_panel()
        self._build_list_panel()
        self._build_work_panel()
        self._build_task_bar()

    def _build_import_panel(self):
        _label(self.left, "导入素材", 18, True).pack(anchor="w", padx=18, pady=(18, 8))
        row = ctk.CTkFrame(self.left, fg_color="transparent")
        row.pack(fill="x", padx=14)
        _button(row, "导入文件", self.pick_files, True, 82).pack(side="left", padx=3)
        _button(row, "导入文件夹", self.pick_folder, False, 92).pack(side="left", padx=3)
        drop = ctk.CTkFrame(self.left, fg_color=SOFT, corner_radius=14, height=64)
        drop.pack(fill="x", padx=18, pady=10)
        drop.pack_propagate(False)
        _label(
            drop, "可多选；重复文件会自动跳过\n也可把资源管理器路径粘贴到下方",
            color=MUTED, justify="center",
        ).pack(expand=True)
        self.path_entry = ctk.CTkEntry(self.left, height=36, border_width=0, fg_color=SOFT, placeholder_text="粘贴本地文件或文件夹路径")
        self.path_entry.pack(fill="x", padx=18)
        _button(self.left, "导入粘贴路径", self.import_pasted_path, False, 130).pack(anchor="e", padx=18, pady=(8, 16))

        _label(self.left, "抖音分享文本 / 链接", 15, True).pack(anchor="w", padx=18)
        self.share_text = ctk.CTkTextbox(self.left, height=118, corner_radius=12, fg_color=SOFT, border_width=0)
        self.share_text.pack(fill="x", padx=18, pady=(8, 8))
        url_row = ctk.CTkFrame(self.left, fg_color="transparent")
        url_row.pack(fill="x", padx=14)
        _button(url_row, "解析链接", self.parse_links, True, 82).pack(side="left", padx=3)
        _button(url_row, "绑定本地文件", self.bind_link_file, False, 104).pack(side="left", padx=3)
        self.link_result = ctk.CTkTextbox(self.left, height=130, corner_radius=12, fg_color=SOFT, border_width=0)
        self.link_result.pack(fill="both", expand=True, padx=18, pady=(10, 18))
        self.link_result.insert("1.0", "阶段一仅解析分享文本并保留任务入口；请只处理已获授权素材。")

    def _build_list_panel(self):
        head = ctk.CTkFrame(self.middle, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(18, 8))
        _label(head, "素材列表", 18, True).pack(side="left")
        self.count_var = tk.StringVar(value="0 条")
        _label(head, textvariable=self.count_var, color=MUTED).pack(side="right")
        self.material_list = ctk.CTkScrollableFrame(self.middle, fg_color=SOFT, corner_radius=14)
        self.material_list.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.detail_var = tk.StringVar(value="选择素材后显示时长、分辨率、帧率、大小与编码。")
        _label(
            self.middle, textvariable=self.detail_var, color=MUTED,
            justify="left", anchor="w", wraplength=310,
        ).pack(fill="x", padx=18, pady=(0, 18))

    def _build_work_panel(self):
        self.tabs = ctk.CTkTabview(self.right, fg_color=CARD, corner_radius=18)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=10)
        for name in ("口播文案", "字幕区域", "处理输出"):
            self.tabs.add(name)
        self._build_transcript_tab(self.tabs.tab("口播文案"))
        self._build_region_tab(self.tabs.tab("字幕区域"))
        self._build_output_tab(self.tabs.tab("处理输出"))

    def _build_transcript_tab(self, tab):
        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(fill="x", padx=10, pady=(12, 8))
        self.language_var = tk.StringVar(value=self.app.config_data.get("material_language", "zh"))
        ctk.CTkOptionMenu(row, values=["zh", "en", "auto"], variable=self.language_var, width=90).pack(side="left")
        _button(row, "提取并识别", self.start_transcription, True, 110).pack(side="left", padx=8)
        _button(row, "清空重录", self.clear_transcript, False, 90).pack(side="left")
        self.transcript_text = ctk.CTkTextbox(tab, corner_radius=14, fg_color=SOFT, border_width=0)
        self.transcript_text.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        exports = ctk.CTkFrame(tab, fg_color="transparent")
        exports.pack(fill="x", padx=10, pady=(0, 12))
        _button(exports, "导出 TXT / SRT / JSON", self.export_current_transcript, False, 160).pack(side="right")

    def _build_region_tab(self, tab):
        controls = ctk.CTkFrame(tab, fg_color="transparent")
        controls.pack(fill="x", padx=10, pady=(12, 6))
        _button(controls, "加载当前画面", self.load_preview_frame, True, 110).pack(side="left")
        _button(controls, "清除选区", self.clear_region, False, 88).pack(side="left", padx=8)
        self.position_var = tk.StringVar(value="时间：0.0 秒")
        _label(controls, textvariable=self.position_var, color=MUTED).pack(side="right")
        self.position_slider = ctk.CTkSlider(tab, from_=0, to=1, command=self._position_changed)
        self.position_slider.set(0)
        self.position_slider.pack(fill="x", padx=12, pady=(0, 8))
        self.preview_canvas = tk.Canvas(tab, bg="#202124", highlightthickness=0, cursor="crosshair")
        self.preview_canvas.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.preview_canvas.bind("<ButtonPress-1>", self._region_start)
        self.preview_canvas.bind("<B1-Motion>", self._region_drag)
        self.preview_canvas.bind("<ButtonRelease-1>", self._region_end)
        self.region_var = tk.StringVar(value="在画面上拖动鼠标框选字幕区域。")
        _label(tab, textvariable=self.region_var, color=MUTED).pack(anchor="w", padx=12, pady=(0, 10))

    def _build_output_tab(self, tab):
        form = ctk.CTkFrame(tab, fg_color=SOFT, corner_radius=16)
        form.pack(fill="x", padx=10, pady=(12, 10))
        self.mode_var = tk.StringVar(value="区域模糊")
        self.ratio_var = tk.StringVar(value="9:16（1080×1920）")
        self.start_var = tk.StringVar(value="0")
        self.duration_var = tk.StringVar(value="")
        labels = [
            ("处理方式", ctk.CTkOptionMenu(form, values=["区域模糊", "裁切并缩放", "纯色遮盖", "叠加素材"], variable=self.mode_var)),
            ("输出画幅", ctk.CTkOptionMenu(form, values=["9:16（1080×1920）", "3:4（1080×1440）"], variable=self.ratio_var)),
            ("起始秒", ctk.CTkEntry(form, textvariable=self.start_var, width=110, border_width=0)),
            ("处理时长（留空为全部）", ctk.CTkEntry(form, textvariable=self.duration_var, width=110, border_width=0)),
        ]
        for index, (text, widget) in enumerate(labels):
            _label(form, text, bold=True).grid(row=index, column=0, sticky="w", padx=14, pady=8)
            widget.grid(row=index, column=1, sticky="ew", padx=14, pady=8)
        form.grid_columnconfigure(1, weight=1)
        self.overlay_var = tk.StringVar(value="")
        cover = ctk.CTkFrame(tab, fg_color="transparent")
        cover.pack(fill="x", padx=10)
        ctk.CTkEntry(cover, textvariable=self.overlay_var, border_width=0, fg_color=SOFT, placeholder_text="叠加素材路径（仅叠加模式）").pack(side="left", fill="x", expand=True)
        _button(cover, "选择", self.pick_overlay, False, 64).pack(side="left", padx=(8, 0))
        actions = ctk.CTkFrame(tab, fg_color="transparent")
        actions.pack(fill="x", padx=10, pady=12)
        _button(actions, "生成 3 秒预览", lambda: self.start_processing(True), False, 120).pack(side="left")
        _button(actions, "处理完整视频", lambda: self.start_processing(False), True, 120).pack(side="left", padx=8)
        _button(actions, "加入混剪章节", self.add_to_chapter, False, 120).pack(side="left")
        self.output_var = tk.StringVar(value="输出文件不会覆盖原视频。")
        _label(tab, textvariable=self.output_var, color=MUTED, wraplength=620, justify="left").pack(anchor="w", padx=12)

    def _build_task_bar(self):
        bar = ctk.CTkFrame(self, fg_color=CARD, corner_radius=16, height=76)
        bar.pack(fill="x", padx=24, pady=(12, 18))
        bar.pack_propagate(False)
        self.task_var = tk.StringVar(value="任务队列空闲")
        _label(bar, textvariable=self.task_var, bold=True).pack(side="left", padx=18)
        self.progress = ctk.CTkProgressBar(bar, width=280)
        self.progress.set(0)
        self.progress.pack(side="left", padx=12)
        _button(bar, "取消当前任务", self.cancel_current_task, False, 110).pack(side="right", padx=18)

    def pick_files(self):
        paths = filedialog.askopenfilenames(
            title="选择视频素材",
            filetypes=[("视频文件", "*.mp4 *.mov *.mkv *.avi *.m4v *.webm *.ts"), ("所有文件", "*.*")],
        )
        self.import_paths([Path(x) for x in paths])

    def pick_folder(self):
        path = filedialog.askdirectory(title="选择素材文件夹")
        if path:
            self.import_paths([Path(path)])

    def import_pasted_path(self):
        raw = self.path_entry.get().strip().strip('"')
        if raw:
            self.import_paths([Path(raw)])

    def import_paths(self, paths):
        files, errors = collect_video_files(paths)
        ffprobe = self.app.material_ffprobe()
        added = 0
        for path in files:
            key = os.path.normcase(str(path))
            if key in self.items:
                continue
            try:
                self.items[key] = probe_media(ffprobe, path)
                added += 1
            except Exception as exc:
                errors.append(f"{path.name}：{exc}")
        self.render_materials()
        if added:
            self.status_var.set(f"已导入 {added} 条素材")
        if errors:
            messagebox.showwarning("部分素材未导入", "\n".join(errors[:12]))

    def render_materials(self):
        for child in self.material_list.winfo_children():
            child.destroy()
        self.count_var.set(f"{len(self.items)} 条")
        for key, item in self.items.items():
            selected = item.path == self.selected_path
            button = ctk.CTkButton(
                self.material_list,
                text=f"{item.name}\n{item.duration:.1f}s · {item.resolution} · {item.codec}",
                command=lambda value=key: self.select_material(value),
                height=58, anchor="w", corner_radius=12,
                fg_color="#E8F2FF" if selected else CARD,
                hover_color="#E8F2FF", text_color=TEXT,
                font=("Microsoft YaHei UI", 11, "bold" if selected else "normal"),
            )
            button.pack(fill="x", pady=4)

    def select_material(self, key):
        item = self.items[key]
        self.selected_path = item.path
        self.position_slider.configure(to=max(0.1, item.duration))
        self.position_slider.set(0)
        self.detail_var.set(
            f"{item.name}\n时长 {item.duration:.2f} 秒\n分辨率 {item.resolution} · {item.fps:g} fps\n"
            f"大小 {item.size / 1024 / 1024:.2f} MB · {item.codec}\n音频：{'有' if item.has_audio else '无'}"
        )
        self.render_materials()

    def selected_metadata(self) -> MediaMetadata | None:
        return next((x for x in self.items.values() if x.path == self.selected_path), None)

    def parse_links(self):
        urls = extract_share_urls(self.share_text.get("1.0", "end"))
        self.link_result.delete("1.0", "end")
        if not urls:
            self.link_result.insert("1.0", "未识别到有效 HTTP(S) 链接。")
            return
        self.link_result.insert("1.0", "\n".join(f"{i}. 等待绑定本地文件\n   {url}" for i, url in enumerate(urls, 1)))
        self.status_var.set(f"已提取 {len(urls)} 个不重复链接")

    def bind_link_file(self):
        self.pick_files()

    def start_transcription(self):
        item = self.selected_metadata()
        if not item:
            messagebox.showinfo("请选择素材", "请先在素材列表中选择一条视频。")
            return
        settings = self.app.config_data
        adapter = FasterWhisperAdapter(settings.get("asr_model_path", ""))
        ready, reason = adapter.available()
        if not ready:
            messagebox.showwarning("本地识别尚不可用", reason)
            return
        workspace = OutputWorkspace(Path(settings.get("material_output_dir") or Path(__file__).with_name("material_outputs")))
        folder = workspace.item_dir(Path(item.path))
        audio = folder / "audio.wav"
        segments_json = folder / "transcript.json"
        processor = FFmpegMaterialProcessor(self.app.material_ffmpeg(), self.app.material_ffprobe())

        def job(runtime):
            runtime.update(0.1, "正在提取音频")
            processor.extract_audio(Path(item.path), audio, runtime)
            runtime.update(0.4, "正在进行本地语音识别")
            segments = adapter.transcribe(audio, self.language_var.get(), runtime)
            segments_json.write_text(json.dumps([asdict(x) for x in segments], ensure_ascii=False, indent=2), encoding="utf-8")
            workspace.write_source_record(folder, Path(item.path), operation="transcription")
            runtime.update(0.95, "正在保存识别结果")
            return segments_json

        self.current_task_id = self.task_queue.submit("转写", f"识别 {item.name}", job, input_path=item.path)
        self._watch_task(self.current_task_id, self._load_transcript_result)

    def _load_transcript_result(self, record):
        rows = json.loads(Path(record.output_path).read_text(encoding="utf-8"))
        self.segments = [TranscriptSegment(**x) for x in rows]
        self.transcript_text.delete("1.0", "end")
        self.transcript_text.insert("1.0", "\n".join(x.text for x in self.segments))
        self.tabs.set("口播文案")

    def clear_transcript(self):
        self.segments = []
        self.transcript_text.delete("1.0", "end")

    def _edited_segments(self):
        lines = [x.strip() for x in self.transcript_text.get("1.0", "end").splitlines() if x.strip()]
        if not lines:
            return []
        if len(lines) == len(self.segments):
            return [TranscriptSegment(old.start, old.end, text) for old, text in zip(self.segments, lines)]
        item = self.selected_metadata()
        duration = item.duration if item else max(1.0, len(lines) * 2)
        step = duration / len(lines)
        return [TranscriptSegment(i * step, min(duration, (i + 1) * step), text) for i, text in enumerate(lines)]

    def export_current_transcript(self):
        item = self.selected_metadata()
        segments = self._edited_segments()
        if not item or not segments:
            messagebox.showinfo("没有可导出内容", "请选择素材并输入或识别口播文案。")
            return
        folder = OutputWorkspace(Path(self.app.config_data.get("material_output_dir") or Path(__file__).with_name("material_outputs"))).item_dir(Path(item.path))
        paths = export_transcript(segments, folder, f"{Path(item.path).stem}_文案")
        self.segments = segments
        self.output_var.set("已导出：" + "、".join(str(x) for x in paths.values()))

    def _position_changed(self, value):
        self.position_var.set(f"时间：{float(value):.1f} 秒")

    def load_preview_frame(self):
        item = self.selected_metadata()
        if not item:
            messagebox.showinfo("请选择素材", "请先选择视频。")
            return
        folder = OutputWorkspace(Path(self.app.config_data.get("material_output_dir") or Path(__file__).with_name("material_outputs"))).item_dir(Path(item.path))
        image_path = folder / "preview_frame.jpg"
        processor = FFmpegMaterialProcessor(self.app.material_ffmpeg(), self.app.material_ffprobe())
        seconds = float(self.position_slider.get())
        self.current_task_id = self.task_queue.submit(
            "预览帧", f"读取 {item.name} 画面",
            lambda runtime: processor.snapshot(Path(item.path), seconds, image_path, runtime),
            input_path=item.path,
        )
        self._watch_task(self.current_task_id, self._show_preview_image)

    def _show_preview_image(self, record):
        if not Image or not ImageTk:
            self.region_var.set("当前运行环境缺少 Pillow，无法显示预览图。")
            return
        image = Image.open(record.output_path)
        canvas_width = max(320, self.preview_canvas.winfo_width())
        canvas_height = max(260, self.preview_canvas.winfo_height())
        scale = min(canvas_width / image.width, canvas_height / image.height)
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        shown = image.resize(size)
        self.preview_photo = ImageTk.PhotoImage(shown)
        ox, oy = (canvas_width - size[0]) // 2, (canvas_height - size[1]) // 2
        self.preview_image_size = size
        self.preview_offset = (ox, oy)
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(ox, oy, image=self.preview_photo, anchor="nw", tags="frame")
        self._draw_region()

    def _region_start(self, event):
        self.drag_start = (event.x, event.y)

    def _region_drag(self, event):
        if not self.drag_start:
            return
        self.preview_canvas.delete("selection")
        x0, y0 = self.drag_start
        self.preview_canvas.create_rectangle(x0, y0, event.x, event.y, outline="#00D084", width=3, tags="selection")

    def _region_end(self, event):
        item = self.selected_metadata()
        if not item or not self.drag_start:
            return
        x0, y0 = self.drag_start
        x1, y1 = event.x, event.y
        ox, oy = self.preview_offset
        shown_w, shown_h = self.preview_image_size
        left, right = sorted((max(ox, min(x0, ox + shown_w)), max(ox, min(x1, ox + shown_w))))
        top, bottom = sorted((max(oy, min(y0, oy + shown_h)), max(oy, min(y1, oy + shown_h))))
        if right - left < 3 or bottom - top < 3:
            return
        self.region = SubtitleRegion(
            round((left - ox) * item.width / shown_w),
            round((top - oy) * item.height / shown_h),
            round((right - left) * item.width / shown_w),
            round((bottom - top) * item.height / shown_h),
        ).clamped(item.width, item.height)
        self.drag_start = None
        self.region_var.set(f"原视频坐标：x={self.region.x}, y={self.region.y}, 宽={self.region.width}, 高={self.region.height}")

    def _draw_region(self):
        if not self.region:
            return
        item = self.selected_metadata()
        if not item:
            return
        ox, oy = self.preview_offset
        sw, sh = self.preview_image_size
        x0 = ox + self.region.x * sw / item.width
        y0 = oy + self.region.y * sh / item.height
        x1 = x0 + self.region.width * sw / item.width
        y1 = y0 + self.region.height * sh / item.height
        self.preview_canvas.create_rectangle(x0, y0, x1, y1, outline="#00D084", width=3, tags="selection")

    def clear_region(self):
        self.region = None
        self.preview_canvas.delete("selection")
        self.region_var.set("在画面上拖动鼠标框选字幕区域。")

    def pick_overlay(self):
        path = filedialog.askopenfilename(title="选择叠加图片或视频")
        if path:
            self.overlay_var.set(path)

    def start_processing(self, preview: bool):
        item = self.selected_metadata()
        if not item:
            messagebox.showinfo("请选择素材", "请先选择一条视频。")
            return
        if self.mode_var.get() != "裁切并缩放" and not self.region:
            messagebox.showinfo("请框选字幕区域", "请先在“字幕区域”页加载画面并框选区域。")
            return
        try:
            start = max(0.0, float(self.start_var.get() or 0))
            duration = 3.0 if preview else (float(self.duration_var.get()) if self.duration_var.get().strip() else None)
        except ValueError:
            messagebox.showwarning("参数不正确", "起始时间和处理时长必须是数字。")
            return
        width, height = (1080, 1440) if self.ratio_var.get().startswith("3:4") else (1080, 1920)
        workspace = OutputWorkspace(Path(self.app.config_data.get("material_output_dir") or Path(__file__).with_name("material_outputs")))
        folder = workspace.item_dir(Path(item.path))
        suffix = "3秒预览" if preview else "处理完成"
        output = folder / f"{Path(item.path).stem}_{suffix}.mp4"
        processor = FFmpegMaterialProcessor(self.app.material_ffmpeg(), self.app.material_ffprobe())

        def job(runtime):
            runtime.update(0.05, "正在启动 FFmpeg")
            result = processor.process(
                Path(item.path), output, item, runtime, region=self.region, mode=self.mode_var.get(),
                target_width=width, target_height=height, start=start, duration=duration,
                overlay_path=self.overlay_var.get().strip(),
            )
            workspace.write_source_record(
                folder, Path(item.path), operation="preview" if preview else "process",
                mode=self.mode_var.get(), region=asdict(self.region) if self.region else None,
                target=[width, height], start=start, duration=duration,
            )
            return result

        self.current_task_id = self.task_queue.submit("预览" if preview else "视频处理", f"{suffix}：{item.name}", job, input_path=item.path)
        self._watch_task(self.current_task_id, lambda record: self.output_var.set(f"已输出：{record.output_path}"))

    def add_to_chapter(self):
        output = self.output_var.get().replace("已输出：", "").strip()
        if not output or not Path(output).is_file():
            path = filedialog.askopenfilename(title="选择已处理视频", filetypes=[("MP4", "*.mp4"), ("视频", "*.*")])
            output = path or ""
        if not output:
            return
        chapter = filedialog.askdirectory(title="选择目标混剪章节文件夹")
        if not chapter:
            return
        try:
            target, _record = import_to_chapter(Path(output), Path(chapter), move=False, source_record={"origin": "素材处理工作台"})
            self.output_var.set(f"已复制到混剪章节：{target}")
            self.app.refresh_batch_after_material_import(Path(chapter))
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def cancel_current_task(self):
        if self.current_task_id:
            self.task_queue.cancel(self.current_task_id)

    def _watch_task(self, task_id, on_success):
        def check():
            record = self.task_queue.records.get(task_id)
            if not record:
                return
            if record.status == "已完成":
                try:
                    on_success(record)
                except Exception as exc:
                    messagebox.showerror("读取结果失败", str(exc))
                return
            if record.status in {"失败", "已取消"}:
                messagebox.showwarning(record.status, record.message)
                return
            self.after(250, check)
        self.after(250, check)

    def _poll_events(self):
        records = self.task_queue.list_records()
        active = next((x for x in records if x.status in {"等待中", "处理中"}), None)
        if active:
            self.task_var.set(f"{active.status} · {active.title} · {active.message}")
            self.progress.set(active.progress)
            self.current_task_id = active.id
        else:
            self.task_var.set("任务队列空闲" if not records else f"最近任务：{records[0].status} · {records[0].title}")
            self.progress.set(0 if not records else records[0].progress)
        self.after(300, self._poll_events)


@dataclass
class MaterialScanItem:
    path: Path
    key: str
    status: str = "等待扫描"
    processing_status: str = "待处理"
    metadata: MediaMetadata | None = None
    error: str = ""
    task_id: str = ""
    transcript_status: str = "文案未提取"
    transcript_engine: str = ENGINE_WHISPER
    transcript_model: str = "small"
    transcript_language: str = DEFAULT_LANGUAGE
    transcript_keywords: list[str] = None
    transcript_raw: str = ""
    transcript_segments: list[DetailedSegment] = None
    transcript_display: str = ""
    transcript_user_edited: str = ""
    transcript_was_edited: bool = False
    transcript_quality: str = ""
    transcript_quality_messages: list[str] = None
    audio_diagnostics: dict = None
    transcript_prompt: str = ""
    transcript_elapsed: float = 0.0
    transcript_config: dict = None
    transcript_updated_at: str = ""
    transcript_error: str = ""
    transcript_task_id: str = ""
    split_plan: SplitPlan | None = None
    split_error: str = ""
    chapter_directory: ChapterDirectoryState | None = None

    def __post_init__(self):
        self.transcript_keywords = list(self.transcript_keywords or [])
        self.transcript_segments = list(self.transcript_segments or [])
        self.transcript_quality_messages = list(self.transcript_quality_messages or [])
        self.audio_diagnostics = dict(self.audio_diagnostics or {})
        self.transcript_config = dict(self.transcript_config or {})
        if self.processing_status not in MATERIAL_TASK_STATUSES:
            self.processing_status = "待处理"
        if self.split_plan is None:
            self.split_plan = SplitPlan(video_path=str(self.path))
        if self.chapter_directory is None:
            self.chapter_directory = ChapterDirectoryState()


class WindowsMciPreview:
    """使用 Windows 自带 MCI 在 Tk 画布内播放，不引入大型视频依赖。"""

    def __init__(self, canvas):
        self.canvas = canvas
        self.alias = f"material_{id(self)}"
        self.opened = False
        self.playing = False
        self.path = ""
        self.source_width = 1.0
        self.source_height = 1.0
        self.last_rect = (0, 0, 1, 1)

    def _send(self, command: str, result=False):
        if os.name != "nt":
            raise RuntimeError("内嵌预览当前仅支持 Windows。")
        buffer = ctypes.create_unicode_buffer(512)
        code = ctypes.windll.winmm.mciSendStringW(command, buffer, len(buffer), 0)
        if code:
            error = ctypes.create_unicode_buffer(512)
            ctypes.windll.winmm.mciGetErrorStringW(code, error, len(error))
            raise RuntimeError(error.value or f"MCI 错误 {code}")
        return buffer.value if result else ""

    def open(self, path: Path, source_width: float, source_height: float):
        self.close()
        self.canvas.update_idletasks()
        command = (
            f'open "{str(path)}" type mpegvideo alias {self.alias} '
            f"style child parent {self.canvas.winfo_id()}"
        )
        self._send(command)
        self.opened = True
        self.path = str(path)
        self.source_width = max(1.0, float(source_width))
        self.source_height = max(1.0, float(source_height))
        self.resize()
        self.seek(0)

    def resize(self):
        if self.opened:
            width = max(10, self.canvas.winfo_width())
            height = max(10, self.canvas.winfo_height())
            x, y, display_width, display_height = calculate_contain_rect(
                width,
                height,
                self.source_width,
                self.source_height,
            )
            self.last_rect = (x, y, display_width, display_height)
            try:
                self._send(
                    f"put {self.alias} window at {x} {y} {display_width} {display_height}"
                )
            except Exception:
                pass

    def play(self):
        if not self.opened:
            return
        self._send(f"play {self.alias}")
        self.playing = True

    def pause(self):
        if not self.opened:
            return
        self._send(f"pause {self.alias}")
        self.playing = False

    def seek(self, seconds: float):
        if not self.opened:
            return
        was_playing = self.playing
        self._send(f"seek {self.alias} to {max(0, round(seconds * 1000))}")
        if was_playing:
            self.play()

    def position(self) -> float:
        if not self.opened:
            return 0.0
        try:
            return float(self._send(f"status {self.alias} position", True) or 0) / 1000
        except Exception:
            return 0.0

    def volume(self, value: float):
        if self.opened:
            self._send(f"setaudio {self.alias} volume to {max(0, min(1000, round(value * 10)))}")

    def close(self):
        if self.opened:
            try:
                self._send(f"close {self.alias}")
            except Exception:
                pass
        self.opened = False
        self.playing = False
        self.path = ""


class MaterialWorkbenchPage(ctk.CTkFrame):
    """第一阶段第1次任务：本地导入、后台探测、任务列表和基础预览。"""

    FAILURE_STATES = {"读取失败", "文件已丢失", "已取消"}

    def __init__(self, parent, app, task_queue):
        super().__init__(parent, fg_color=BG, corner_radius=0)
        self.app = app
        self.task_queue = task_queue
        self.migration_message = self._migrate_legacy_transcription_config()
        self.items: dict[str, MaterialScanItem] = {}
        self.scan_results: dict[str, MediaMetadata] = {}
        self.scan_diagnostics: dict[str, str] = {}
        self.transcript_results: dict[str, TranscriptionResult] = {}
        self.transcription_lock = threading.Lock()
        self.active_transcript_task_id = ""
        self.transcript_started_at = 0.0
        self.suppress_transcript_edit = False
        self.selected_keys: set[str] = set()
        self.current_key = ""
        self.last_signature = None
        self.preview_player = None
        self.preview_dragging = False
        self.preview_resize_after_id = None
        self.preview_stop_at = None
        self.split_segment_widgets = {}
        self.segmented_text_widgets = {}
        self.chapter_folder_widgets = {}
        self.segmented_edit_sessions = {}
        self.segmented_structure_busy = False
        self.segmented_ime_activity = {}
        self.chapter_directory_generation_active = False
        self.chapter_directory_save_after_id = None
        self.last_chapter_directory_result = None
        self.suppress_chapter_directory_sync = False
        self.chapter_directory_events = queue.Queue()
        self.search_var = tk.StringVar()
        self.filter_var = tk.StringVar(value="全部")
        self.status_var = tk.StringVar(value="等待导入视频")
        self.stats_var = tk.StringVar(value="共 0 条 · 可用 0 条 · 失败 0 条")
        self.current_time_var = tk.StringVar(value="00:00 / 00:00")
        self.transcript_count_var = tk.StringVar(value="0 字")
        self.transcript_notice_var = tk.StringVar(value="选中一条有声音的视频，点击“提取视频文案”")
        self.transcript_mode_var = tk.StringVar(value=MODE_BALANCED)
        self.transcript_model_var = tk.StringVar(value="small")
        self.vad_enabled_var = tk.BooleanVar(value=True)
        self.add_punctuation_var = tk.BooleanVar(value=True)
        self.merge_segments_var = tk.BooleanVar(value=True)
        self.remove_fillers_var = tk.BooleanVar(value=False)
        self.lexicon_var = tk.StringVar(value="不使用词库")
        self.transcript_config_var = tk.StringVar(value="当前识别：faster-whisper / small / 中文 / CPU int8")
        self.model_status_var = tk.StringVar(value="模型状态：未配置")
        self.transcript_quality_var = tk.StringVar(value="尚未识别")
        self.split_notice_var = tk.StringVar(
            value="尚未生成拆片方案，请先完成文案识别并生成拆片方案。"
        )
        self.selected_segment_var = tk.StringVar(value="当前片段：未选择")
        self.split_start_var = tk.StringVar(value="0.000")
        self.split_end_var = tk.StringVar(value="0.000")
        self.split_playhead_var = tk.StringVar(value="播放位置 00:00")
        self.export_notice_var = tk.StringVar(value="请先生成并确认拆片方案。")
        self.chapter_project_name_var = tk.StringVar()
        self.chapter_base_directory_var = tk.StringVar()
        self.chapter_project_path_var = tk.StringVar(value="最终项目路径：尚未设置")
        self.chapter_directory_status_var = tk.StringVar(
            value="根据当前分段文案建立混剪章节文件夹，文件夹名称不会修改文案正文。"
        )
        self.segmented_edit_status_var = tk.StringVar(value="当前分段修改已保存")
        self.split_export_settings = SplitExportSettings.from_mapping(
            self.app.config_data.get("split_export_settings")
        )
        self.split_output_dir_var = tk.StringVar(
            value=self.split_export_settings.output_directory
            or str(self.app.config_data.get("output_dir", "") or "")
        )
        self.split_naming_var = tk.StringVar(value=self.split_export_settings.naming_rule)
        self.split_keep_audio_var = tk.BooleanVar(value=self.split_export_settings.keep_original_audio)
        self.split_export_full_text_var = tk.BooleanVar(value=self.split_export_settings.export_full_transcript)
        self.split_export_segment_text_var = tk.BooleanVar(value=self.split_export_settings.export_segment_transcript)
        self.split_export_txt_var = tk.BooleanVar(value=self.split_export_settings.export_txt)
        self.split_export_srt_var = tk.BooleanVar(value=self.split_export_settings.export_srt)
        self.settings_expanded = False
        self.loaded_project_key = ""
        self.model_paths = dict(self.app.config_data.get("whisper_model_paths") or {})
        saved_lexicons = self.app.config_data.get("product_lexicons")
        self.product_lexicons = (
            dict(saved_lexicons)
            if isinstance(saved_lexicons, dict)
            else self._default_lexicons()
        )
        self.detail_vars = {name: tk.StringVar(value="—") for name in (
            "文件名", "文件路径", "时长", "分辨率", "帧率", "文件大小",
            "视频编码", "是否有音频", "音频编码", "修改时间", "当前状态",
        )}
        self._build_phase_one()
        self.after(180, self._poll_scans)

    def _build_phase_one(self):
        header = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        header.pack(fill="x", padx=24, pady=(14, 10))
        _label(header, "素材处理工作台", 25, True).pack(side="left")
        _label(header, textvariable=self.stats_var, color=MUTED).pack(side="left", padx=18)
        _button(header, "添加视频", self.add_videos, True, 92).pack(side="right")
        _button(header, "添加文件夹", self.add_folder, False, 100).pack(side="right", padx=8)
        _button(header, "清空列表", self.clear_all, False, 88).pack(side="right")

        body = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        body.pack(fill="both", expand=True, padx=24, pady=(0, 16))

        # 页面主体按 20% : 30% : 50% 分配：素材列表、视频预览、操作设置。
        # 第二行仅供左侧 50% 的扫描进度与任务日志使用，右侧操作区跨两行。
        body.grid_rowconfigure(0, weight=1)
        body.grid_rowconfigure(1, weight=0, minsize=106)
        body.grid_columnconfigure(0, weight=2, uniform="material_workspace", minsize=0)
        body.grid_columnconfigure(1, weight=3, uniform="material_workspace", minsize=0)
        body.grid_columnconfigure(2, weight=5, uniform="material_workspace", minsize=0)
        self.workspace_body = body

        self.list_panel = ctk.CTkFrame(body, fg_color=CARD, corner_radius=20)
        self.list_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.preview_panel = ctk.CTkFrame(body, fg_color=CARD, corner_radius=20)
        self.preview_panel.grid(row=0, column=1, sticky="nsew", padx=6)
        self.info_panel = ctk.CTkFrame(body, fg_color=CARD, corner_radius=20)
        self.info_panel.grid(row=0, column=2, rowspan=2, sticky="nsew", padx=(6, 0))
        self._build_scan_list()
        self._build_basic_preview()
        self._build_info()
        self._build_bottom_status()

    def _build_scan_list(self):
        _label(self.list_panel, "素材任务列表", 18, True).pack(anchor="w", padx=16, pady=(16, 8))
        tools = ctk.CTkFrame(self.list_panel, fg_color="transparent")
        tools.pack(fill="x", padx=14)
        ctk.CTkEntry(
            tools, textvariable=self.search_var, placeholder_text="按文件名搜索",
            width=110, height=34, border_width=0, fg_color=SOFT,
        ).pack(side="left", fill="x", expand=True)
        ctk.CTkOptionMenu(
            tools, values=["全部", "可用", "失败", *MATERIAL_TASK_STATUSES], variable=self.filter_var,
            width=78, height=34, command=lambda _v: self.render_list(),
        ).pack(side="left", padx=(8, 0))
        self.search_var.trace_add("write", lambda *_args: self.render_list())
        actions = ctk.CTkFrame(self.list_panel, fg_color="transparent")
        actions.pack(fill="x", padx=12, pady=8)
        actions.grid_columnconfigure((0, 1), weight=1)
        _button(actions, "删除选中", self.delete_selected, False, 76).grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        _button(actions, "重读失败", self.retry_failed, False, 76).grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        _button(actions, "打开位置", self.open_selected_folder, False, 76).grid(
            row=1, column=0, columnspan=2, sticky="ew", padx=2, pady=2
        )
        self.scan_list = ctk.CTkScrollableFrame(self.list_panel, fg_color=SOFT, corner_radius=14)
        self.scan_list.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        _label(
            self.scan_list, "点击“添加视频”或“添加文件夹”开始。\n文件夹会递归扫描，但会跳过输出、缓存、备份等目录。",
            color=MUTED, justify="center", wraplength=190,
        ).pack(pady=40)

    def _build_basic_preview(self):
        _label(self.preview_panel, "视频基础预览", 18, True).pack(anchor="w", padx=16, pady=(16, 8))
        _label(
            self.preview_panel,
            "预览保持原视频比例，深色留白不会写入视频。",
            11,
            False,
            MUTED,
        ).pack(anchor="w", padx=16, pady=(0, 7))
        self.video_canvas = tk.Canvas(self.preview_panel, bg="#202124", highlightthickness=0)
        self.video_canvas.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        self.video_canvas.create_text(
            240, 180, text="选择一条可用视频开始预览", fill="#D5D5DA",
            font=("Microsoft YaHei UI", 14), tags="placeholder",
        )
        self.video_canvas.bind("<Configure>", self._preview_resized)
        self.preview_player = WindowsMciPreview(self.video_canvas)
        control = ctk.CTkFrame(self.preview_panel, fg_color=SOFT, corner_radius=14)
        control.pack(fill="x", padx=14, pady=(0, 14))
        _button(control, "播放", self.play_video, True, 60).pack(side="left", padx=(8, 3), pady=10)
        _button(control, "暂停", self.pause_video, False, 60).pack(side="left", padx=3)
        self.timeline = ctk.CTkSlider(control, from_=0, to=1, width=90, command=self.seek_video)
        self.timeline.set(0)
        self.timeline.pack(side="left", fill="x", expand=True, padx=7)
        self.timeline.bind("<ButtonPress-1>", lambda _e: setattr(self, "preview_dragging", True))
        self.timeline.bind("<ButtonRelease-1>", self._finish_seek)
        _label(control, textvariable=self.current_time_var, color=MUTED).pack(side="left", padx=4)
        _label(control, "音量", color=MUTED).pack(side="left", padx=(5, 1))
        self.volume_slider = ctk.CTkSlider(control, from_=0, to=100, width=54, command=self.set_volume)
        self.volume_slider.set(70)
        self.volume_slider.pack(side="left", padx=(1, 8))

        split_preview = ctk.CTkFrame(self.preview_panel, fg_color=SOFT, corner_radius=14)
        split_preview.pack(fill="x", padx=14, pady=(0, 14))
        split_header = ctk.CTkFrame(split_preview, fg_color="transparent")
        split_header.pack(fill="x", padx=10, pady=(9, 3))
        _label(split_header, "拆片时间轴预览", 13, True).pack(side="left")
        _label(split_header, "", 10, False, MUTED, textvariable=self.split_playhead_var).pack(side="right")
        self.split_timeline = ctk.CTkScrollableFrame(
            split_preview,
            fg_color=CARD,
            corner_radius=10,
            height=72,
            orientation="horizontal",
        )
        self.split_timeline.pack(fill="x", padx=10, pady=(0, 5))
        self.segment_playhead_progress = ctk.CTkProgressBar(split_preview, height=6, progress_color=BLUE)
        self.segment_playhead_progress.set(0)
        self.segment_playhead_progress.pack(fill="x", padx=12, pady=(0, 4))
        _label(
            split_preview,
            textvariable=self.selected_segment_var,
            size=10,
            color=MUTED,
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 8))
        self.render_split_timeline()

    def _build_info(self):
        self.info_tabs = ctk.CTkTabview(self.info_panel, fg_color=CARD, corner_radius=16)
        self.info_tabs.pack(fill="both", expand=True, padx=8, pady=8)
        info_tab = self.info_tabs.add("素材信息")
        transcript_tab = self.info_tabs.add("识别文案")
        split_tab = self.info_tabs.add("拆片方案")
        export_tab = self.info_tabs.add("导出设置")

        details = ctk.CTkScrollableFrame(info_tab, fg_color=SOFT, corner_radius=14)
        details.pack(fill="both", expand=True, padx=6, pady=(8, 8))
        for name, variable in self.detail_vars.items():
            _label(details, name, 11, True, color=MUTED).pack(anchor="w", padx=10, pady=(8, 0))
            _label(
                details, "", 12, False, TEXT, textvariable=variable,
                justify="left", anchor="w", wraplength=285,
            ).pack(fill="x", padx=10)
        basic = ctk.CTkFrame(info_tab, fg_color="transparent")
        basic.pack(fill="x", padx=4)
        basic.grid_columnconfigure((0, 1), weight=1)
        _button(basic, "播放视频", self.play_video, True, 90).grid(row=0, column=0, sticky="ew", padx=3, pady=3)
        _button(basic, "打开所在文件夹", self.open_selected_folder, False, 112).grid(
            row=0, column=1, sticky="ew", padx=3, pady=3
        )
        _button(basic, "重新读取", self.retry_current, False, 90).grid(row=1, column=0, sticky="ew", padx=3, pady=3)
        _button(basic, "从列表删除", self.delete_current, False, 112).grid(
            row=1, column=1, sticky="ew", padx=3, pady=3
        )

        transcript_content = ctk.CTkScrollableFrame(transcript_tab, fg_color="transparent")
        transcript_content.pack(fill="both", expand=True, padx=4, pady=(6, 4))

        transcript_header = ctk.CTkFrame(transcript_content, fg_color="transparent")
        transcript_header.pack(fill="x", padx=6, pady=(8, 5))
        _label(transcript_header, "识别文案", 17, True).pack(side="left")
        _label(transcript_header, textvariable=self.transcript_count_var, color=MUTED).pack(side="left", padx=8)
        self.copy_button = _button(transcript_header, "复制完整文案", self.copy_transcript, True, 100)
        self.copy_button.pack(side="right")
        _label(transcript_content, textvariable=self.transcript_notice_var, color=MUTED, wraplength=390).pack(
            anchor="w", padx=8, pady=(0, 5)
        )
        settings_summary = ctk.CTkFrame(transcript_content, fg_color="transparent")
        settings_summary.pack(fill="x", padx=6, pady=(0, 5))
        _label(
            settings_summary,
            textvariable=self.transcript_config_var,
            size=10,
            color=MUTED,
            wraplength=285,
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        self.settings_toggle_button = _button(
            settings_summary, "识别设置 ▾", self.toggle_transcript_settings, False, 88
        )
        self.settings_toggle_button.pack(side="right")
        _label(
            transcript_content,
            textvariable=self.transcript_quality_var,
            size=10,
            color=MUTED,
            wraplength=390,
            justify="left",
        ).pack(anchor="w", padx=8, pady=(0, 5))

        self.transcript_settings = ctk.CTkFrame(transcript_content, fg_color=SOFT, corner_radius=13)
        self._build_transcript_settings(self.transcript_settings)

        self.transcript_views = ctk.CTkTabview(
            transcript_content,
            fg_color=SOFT,
            corner_radius=14,
            height=500,
            command=self._on_transcript_view_changed,
        )
        self.transcript_views.pack(fill="x", padx=6, pady=(0, 7))
        full_text_tab = self.transcript_views.add("完整文案")
        segmented_text_tab = self.transcript_views.add("分段文案")
        timed_text_tab = self.transcript_views.add("时间轴文案")
        self.transcript_text = ctk.CTkTextbox(
            full_text_tab,
            fg_color=CARD,
            corner_radius=10,
            border_width=0,
            wrap="word",
            font=("Microsoft YaHei UI", 13),
        )
        self.transcript_text.pack(fill="both", expand=True, padx=4, pady=4)
        inner_text = getattr(self.transcript_text, "_textbox", self.transcript_text)
        inner_text.bind("<<Modified>>", self._on_transcript_modified, add="+")
        inner_text.edit_modified(False)
        self._build_segmented_text_workspace(segmented_text_tab)
        self.timed_transcript_text = ctk.CTkTextbox(
            timed_text_tab, fg_color=CARD, corner_radius=10, border_width=0, wrap="word"
        )
        self.timed_transcript_text.pack(fill="both", expand=True, padx=4, pady=4)
        self.timed_transcript_text.configure(state="disabled")

        transcript_actions = ctk.CTkFrame(transcript_content, fg_color="transparent")
        transcript_actions.pack(fill="x", padx=4, pady=(0, 4))
        transcript_actions.grid_columnconfigure((0, 1, 2), weight=1)
        self.extract_button = _button(transcript_actions, "提取视频文案", self.extract_transcript, True, 112)
        self.extract_button.grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self.reextract_button = _button(transcript_actions, "重新识别", self.reextract_transcript, False, 82)
        self.reextract_button.grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        self.clear_transcript_button = _button(transcript_actions, "清空", self.clear_current_transcript, False, 62)
        self.clear_transcript_button.grid(row=0, column=2, sticky="ew", padx=2, pady=2)
        _button(transcript_actions, "保存修改", self.save_transcript_edit, False, 82).grid(
            row=1, column=0, sticky="ew", padx=2, pady=2
        )
        for column, text in enumerate(("导出TXT", "导出SRT"), start=1):
            ctk.CTkButton(
                transcript_actions,
                text=text,
                state="disabled",
                height=38,
                corner_radius=13,
                font=("Microsoft YaHei UI", 11),
            ).grid(row=1, column=column, sticky="ew", padx=2, pady=2)
        future = ctk.CTkFrame(transcript_content, fg_color="transparent")
        future.pack(fill="x", padx=4, pady=(4, 2))
        future.grid_columnconfigure((0, 1), weight=1)
        for column, text in enumerate(("字幕处理", "加入混剪章节")):
            ctk.CTkButton(
                future, text=text, state="disabled", height=34,
                corner_radius=11, font=("Microsoft YaHei UI", 11),
            ).grid(row=0, column=column, sticky="ew", padx=2)
        _label(transcript_content, "字幕处理、章节入库和文案文件导出保持待接入状态。", color=MUTED).pack(
            pady=(0, 6)
        )

        self._build_split_tab(split_tab)
        self._build_export_tab(export_tab)
        self._load_project_transcription_settings()
        self._update_transcript_controls()

    def _build_segmented_text_workspace(self, tab):
        self.segmented_workspace_tab = tab
        self.segmented_workspace_layout = "side"
        tab.grid_rowconfigure(0, weight=1)
        tab.grid_columnconfigure(0, weight=1, uniform="segmented_workspace")
        tab.grid_columnconfigure(1, weight=1, uniform="segmented_workspace")

        editor_panel = ctk.CTkFrame(tab, fg_color=CARD, corner_radius=10)
        self.segmented_editor_panel = editor_panel
        editor_panel.grid(row=0, column=0, sticky="nsew", padx=(4, 3), pady=4)
        editor_header = ctk.CTkFrame(editor_panel, fg_color="transparent")
        editor_header.pack(fill="x", padx=8, pady=(8, 5))
        _label(editor_header, "分段文案编辑", 13, True).pack(side="left")
        _label(
            editor_panel,
            "Enter拆分下一段｜Shift+Enter段内换行｜段首Backspace合并上一段｜段尾Delete合并下一段",
            9,
            False,
            MUTED,
            wraplength=205,
            justify="left",
        ).pack(anchor="w", padx=9, pady=(0, 4))
        editor_actions = ctk.CTkFrame(editor_panel, fg_color="transparent")
        editor_actions.pack(fill="x", padx=7, pady=(0, 4))
        editor_actions.grid_columnconfigure((0, 1, 2), weight=1)
        _button(editor_actions, "新增一段", lambda: self.add_segmented_text(None), True, 64).grid(
            row=0, column=0, sticky="ew", padx=1
        )
        _button(editor_actions, "保存修改", self.save_all_segmented_changes, False, 64).grid(
            row=0, column=1, sticky="ew", padx=1
        )
        _button(editor_actions, "放弃修改", self.discard_segmented_changes, False, 64).grid(
            row=0, column=2, sticky="ew", padx=1
        )
        _label(
            editor_panel,
            textvariable=self.segmented_edit_status_var,
            size=8,
            color=MUTED,
        ).pack(anchor="w", padx=9, pady=(0, 3))
        self.segmented_text_list = ctk.CTkScrollableFrame(
            editor_panel, fg_color=SOFT, corner_radius=9
        )
        self.segmented_text_list.pack(fill="both", expand=True, padx=7, pady=(0, 7))

        directory_panel = ctk.CTkScrollableFrame(tab, fg_color=CARD, corner_radius=10)
        self.chapter_directory_panel = directory_panel
        directory_panel.grid(row=0, column=1, sticky="nsew", padx=(3, 4), pady=4)
        _label(directory_panel, "生成混剪章节目录", 13, True).pack(anchor="w", padx=8, pady=(8, 3))
        _label(
            directory_panel,
            "根据当前分段文案建立混剪章节文件夹。文件夹名称可单独编辑，不会修改文案正文。",
            9,
            False,
            MUTED,
            wraplength=210,
            justify="left",
        ).pack(anchor="w", padx=8, pady=(0, 7))
        _label(directory_panel, "项目总文件夹名称", 10, True).pack(anchor="w", padx=8)
        ctk.CTkEntry(
            directory_panel, textvariable=self.chapter_project_name_var, height=32
        ).pack(fill="x", padx=8, pady=(3, 7))
        _label(directory_panel, "总保存位置", 10, True).pack(anchor="w", padx=8)
        base_row = ctk.CTkFrame(directory_panel, fg_color="transparent")
        base_row.pack(fill="x", padx=8, pady=(3, 5))
        ctk.CTkEntry(
            base_row, textvariable=self.chapter_base_directory_var, height=32
        ).pack(side="left", fill="x", expand=True)
        _button(base_row, "选择", self.pick_chapter_base_directory, False, 56).pack(side="left", padx=(4, 0))
        _label(
            directory_panel,
            "默认使用：两位序号 + 英文短横线 + 文件夹名称\n示例：01-开学准备计时器",
            9,
            False,
            MUTED,
            wraplength=215,
            justify="left",
        ).pack(anchor="w", padx=8, pady=(1, 4))
        _label(
            directory_panel,
            textvariable=self.chapter_project_path_var,
            size=9,
            color=MUTED,
            wraplength=215,
            justify="left",
        ).pack(anchor="w", padx=8, pady=(0, 7))

        selection = ctk.CTkFrame(directory_panel, fg_color="transparent")
        selection.pack(fill="x", padx=6, pady=(0, 3))
        _label(selection, "文件夹名称", 11, True).pack(side="left", padx=2)
        _button(selection, "全选", lambda: self.set_all_chapter_folders(True), False, 48).pack(side="right", padx=2)
        _button(selection, "取消", lambda: self.set_all_chapter_folders(False), False, 48).pack(side="right", padx=2)
        self.chapter_folder_config_list = ctk.CTkFrame(
            directory_panel, fg_color=SOFT, corner_radius=9
        )
        self.chapter_folder_config_list.pack(fill="x", padx=7, pady=(0, 7))

        directory_actions = ctk.CTkFrame(directory_panel, fg_color="transparent")
        directory_actions.pack(fill="x", padx=6, pady=(0, 5))
        directory_actions.grid_columnconfigure((0, 1), weight=1)
        _button(directory_actions, "预览目录", self.preview_chapter_directory, False, 80).grid(
            row=0, column=0, sticky="ew", padx=2, pady=2
        )
        self.generate_chapter_directory_button = _button(
            directory_actions, "生成章节文件夹", self.generate_chapter_directories, True, 100
        )
        self.generate_chapter_directory_button.grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        _button(directory_actions, "打开项目目录", self.open_chapter_project_directory, False, 88).grid(
            row=1, column=0, sticky="ew", padx=2, pady=2
        )
        _button(directory_actions, "复制项目路径", self.copy_chapter_project_path, False, 88).grid(
            row=1, column=1, sticky="ew", padx=2, pady=2
        )
        _button(directory_actions, "发送到批量混剪", self.send_to_batch_mix, False, 100).grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=2, pady=2
        )
        _button(directory_actions, "重新生成缺失目录", self.generate_chapter_directories, False, 100).grid(
            row=3, column=0, sticky="ew", padx=2, pady=2
        )
        _button(directory_actions, "查看创建日志", self.show_chapter_creation_log, False, 88).grid(
            row=3, column=1, sticky="ew", padx=2, pady=2
        )

        _label(directory_panel, "目录结构预览", 10, True).pack(anchor="w", padx=8, pady=(3, 2))
        self.chapter_directory_preview_text = ctk.CTkTextbox(
            directory_panel,
            height=145,
            fg_color=SOFT,
            corner_radius=9,
            border_width=0,
            wrap="none",
            font=("Consolas", 10),
        )
        self.chapter_directory_preview_text.pack(fill="x", padx=7, pady=(0, 5))
        self.chapter_directory_preview_text.configure(state="disabled")
        _label(
            directory_panel,
            textvariable=self.chapter_directory_status_var,
            size=9,
            color=MUTED,
            wraplength=215,
            justify="left",
        ).pack(anchor="w", padx=8, pady=(0, 9))
        self.chapter_project_name_var.trace_add("write", self._on_chapter_project_fields_changed)
        self.chapter_base_directory_var.trace_add("write", self._on_chapter_project_fields_changed)
        tab.bind("<Configure>", self._layout_segmented_workspace, add="+")

    def _layout_segmented_workspace(self, event=None):
        if not hasattr(self, "segmented_editor_panel") or not hasattr(self, "chapter_directory_panel"):
            return
        width = int(getattr(event, "width", 0) or self.segmented_workspace_tab.winfo_width())
        target = "stacked" if width < 380 else "side"
        if target == self.segmented_workspace_layout:
            return
        self.segmented_workspace_layout = target
        if target == "stacked":
            self.segmented_workspace_tab.grid_columnconfigure(0, weight=1)
            self.segmented_workspace_tab.grid_columnconfigure(1, weight=0)
            self.segmented_workspace_tab.grid_rowconfigure((0, 1), weight=1, uniform="segmented_rows")
            self.segmented_editor_panel.grid(
                row=0, column=0, columnspan=2, sticky="nsew", padx=4, pady=(4, 2)
            )
            self.chapter_directory_panel.grid(
                row=1, column=0, columnspan=2, sticky="nsew", padx=4, pady=(2, 4)
            )
        else:
            self.segmented_workspace_tab.grid_rowconfigure(0, weight=1, uniform="")
            self.segmented_workspace_tab.grid_rowconfigure(1, weight=0, uniform="")
            self.segmented_workspace_tab.grid_columnconfigure(0, weight=1, uniform="segmented_workspace")
            self.segmented_workspace_tab.grid_columnconfigure(1, weight=1, uniform="segmented_workspace")
            self.segmented_editor_panel.grid(
                row=0, column=0, columnspan=1, sticky="nsew", padx=(4, 3), pady=4
            )
            self.chapter_directory_panel.grid(
                row=0, column=1, columnspan=1, sticky="nsew", padx=(3, 4), pady=4
            )

    def _build_split_tab(self, tab):
        header = ctk.CTkFrame(tab, fg_color="transparent")
        header.pack(fill="x", padx=6, pady=(8, 4))
        header.grid_columnconfigure((0, 1, 2), weight=1)
        _button(header, "生成拆片方案", self.generate_mock_split_plan, True, 110).grid(
            row=0, column=0, sticky="ew", padx=2
        )
        _button(header, "恢复自动方案", self.restore_mock_split_plan, False, 104).grid(
            row=0, column=1, sticky="ew", padx=2
        )
        _button(header, "清空拆片方案", self.clear_split_plan, False, 104).grid(
            row=0, column=2, sticky="ew", padx=2
        )
        _label(tab, textvariable=self.split_notice_var, color=MUTED, wraplength=390, justify="left").pack(
            fill="x", padx=10, pady=(2, 6)
        )

        editor = ctk.CTkFrame(tab, fg_color=SOFT, corner_radius=12)
        editor.pack(fill="x", padx=8, pady=(0, 7))
        _label(editor, "", 11, True, textvariable=self.selected_segment_var).grid(
            row=0, column=0, columnspan=4, sticky="w", padx=10, pady=(8, 3)
        )
        _label(editor, "开始时间", 10, False, MUTED).grid(row=1, column=0, sticky="w", padx=(10, 3))
        ctk.CTkEntry(editor, textvariable=self.split_start_var, height=32, width=82).grid(
            row=1, column=1, sticky="ew", padx=3, pady=(0, 6)
        )
        _label(editor, "结束时间", 10, False, MUTED).grid(row=1, column=2, sticky="w", padx=(8, 3))
        ctk.CTkEntry(editor, textvariable=self.split_end_var, height=32, width=82).grid(
            row=1, column=3, sticky="ew", padx=(3, 10), pady=(0, 6)
        )
        _button(editor, "保存时间修改", self.save_selected_segment_time, True, 104).grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=(10, 3), pady=(0, 9)
        )
        _button(editor, "在播放位置拆分", self.split_selected_at_playhead, False, 110).grid(
            row=2, column=2, columnspan=2, sticky="ew", padx=(3, 10), pady=(0, 9)
        )
        editor.grid_columnconfigure((1, 3), weight=1)

        self.split_list = ctk.CTkScrollableFrame(tab, fg_color=SOFT, corner_radius=12)
        self.split_list.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.render_split_list()

    def _build_export_tab(self, tab):
        content = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        content.pack(fill="both", expand=True, padx=6, pady=6)
        _label(content, "拆片导出设置", 17, True).pack(anchor="w", padx=6, pady=(4, 8))
        _label(content, "输出目录", 11, True).pack(anchor="w", padx=6)
        output_row = ctk.CTkFrame(content, fg_color="transparent")
        output_row.pack(fill="x", padx=6, pady=(3, 8))
        ctk.CTkEntry(output_row, textvariable=self.split_output_dir_var, height=36).pack(
            side="left", fill="x", expand=True
        )
        _button(output_row, "选择目录", self.pick_split_output_directory, False, 84).pack(
            side="left", padx=(6, 0)
        )
        _label(content, "文件命名规则", 11, True).pack(anchor="w", padx=6)
        ctk.CTkEntry(content, textvariable=self.split_naming_var, height=36).pack(
            fill="x", padx=6, pady=(3, 9)
        )
        options = ctk.CTkFrame(content, fg_color=SOFT, corner_radius=12)
        options.pack(fill="x", padx=6, pady=(0, 9))
        checks = (
            ("保留原视频音频", self.split_keep_audio_var),
            ("导出完整文案", self.split_export_full_text_var),
            ("导出分段文案", self.split_export_segment_text_var),
            ("导出TXT", self.split_export_txt_var),
            ("导出SRT", self.split_export_srt_var),
        )
        for index, (text, variable) in enumerate(checks):
            ctk.CTkCheckBox(options, text=text, variable=variable).grid(
                row=index // 2, column=index % 2, sticky="w", padx=10, pady=6
            )
        options.grid_columnconfigure((0, 1), weight=1)
        _button(content, "保存导出设置", self.save_split_export_settings, True, 120).pack(
            fill="x", padx=6, pady=(0, 8)
        )
        export_actions = ctk.CTkFrame(content, fg_color="transparent")
        export_actions.pack(fill="x", padx=4)
        export_actions.grid_columnconfigure((0, 1), weight=1)
        self.export_selected_segments_button = ctk.CTkButton(
            export_actions, text="导出选中片段", state="disabled", height=38, corner_radius=13
        )
        self.export_selected_segments_button.grid(row=0, column=0, sticky="ew", padx=2)
        self.export_all_segments_button = ctk.CTkButton(
            export_actions, text="导出全部片段", state="disabled", height=38, corner_radius=13
        )
        self.export_all_segments_button.grid(row=0, column=1, sticky="ew", padx=2)
        _label(content, textvariable=self.export_notice_var, color=MUTED, wraplength=390, justify="left").pack(
            anchor="w", padx=6, pady=10
        )

    @staticmethod
    def _set_readonly_text(widget, text: str):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        if text:
            widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _current_chapter_directory_state(self) -> ChapterDirectoryState | None:
        item = self.items.get(self.current_key)
        return item.chapter_directory if item else None

    def _load_chapter_directory_profile(self, item: MaterialScanItem):
        profiles = self.app.config_data.get("material_chapter_directory_profiles") or {}
        saved = profiles.get(item.key) if isinstance(profiles, dict) else None
        item.chapter_directory = ChapterDirectoryState.from_mapping(saved)
        state = item.chapter_directory
        if not state.project_name:
            state.project_name = sanitize_folder_name(f"{item.path.stem}混剪项目")
        if not state.base_directory:
            state.base_directory = str(
                self.app.config_data.get("material_chapter_directory_last_base") or ""
            )

    def _save_chapter_directory_profile(self, item: MaterialScanItem | None, flush=False):
        if not item or not item.chapter_directory:
            return
        profiles = dict(self.app.config_data.get("material_chapter_directory_profiles") or {})
        profiles[item.key] = item.chapter_directory.to_dict()
        self.app.config_data["material_chapter_directory_profiles"] = profiles
        if item.chapter_directory.base_directory:
            self.app.config_data["material_chapter_directory_last_base"] = (
                item.chapter_directory.base_directory
            )
        if flush:
            self.app.save_all_config()

    def _schedule_chapter_directory_save(self):
        if self.chapter_directory_save_after_id:
            try:
                self.after_cancel(self.chapter_directory_save_after_id)
            except Exception:
                pass
        self.chapter_directory_save_after_id = self.after(650, self._flush_chapter_directory_save)

    def _flush_chapter_directory_save(self):
        self.chapter_directory_save_after_id = None
        item = self.items.get(self.current_key)
        session = self.segmented_edit_sessions.get(item.key) if item else None
        if session and session.get("dirty"):
            return
        self._save_chapter_directory_profile(item, flush=True)

    def _ensure_segmented_text_draft(self, item: MaterialScanItem | None) -> bool:
        if not item:
            return False
        if item.chapter_directory is None:
            self._load_chapter_directory_profile(item)
        state = item.chapter_directory
        texts = [
            str(getattr(segment, "text", "") or "").strip()
            for segment in list(item.transcript_segments or [])
        ]
        if not any(texts):
            visible = str(item.transcript_display or item.transcript_raw or "").strip()
            texts = [line.strip() for line in visible.splitlines() if line.strip()]
            if visible and not texts:
                texts = [visible]
        initialized = state.ensure_from_texts(texts)
        if initialized:
            self._save_chapter_directory_profile(item, flush=False)
        return initialized

    def _load_chapter_directory_ui(self, item: MaterialScanItem | None):
        self.suppress_chapter_directory_sync = True
        try:
            if item:
                self._ensure_segmented_text_draft(item)
                state = item.chapter_directory
                session = self._segmented_edit_session(item)
                self.segmented_edit_status_var.set(
                    "有未保存修改" if session.get("dirty") else "当前分段修改已保存"
                )
                self.chapter_project_name_var.set(state.project_name)
                self.chapter_base_directory_var.set(state.base_directory)
                if state.last_summary:
                    self.chapter_directory_status_var.set(state.last_summary)
            else:
                self.chapter_project_name_var.set("")
                self.chapter_base_directory_var.set("")
        finally:
            self.suppress_chapter_directory_sync = False
        self._update_chapter_project_path_preview()
        self.render_segmented_text_editor()
        self.render_chapter_folder_config_list()

    def _segmented_edit_session(self, item: MaterialScanItem | None = None):
        item = item or self.items.get(self.current_key)
        if not item or not item.chapter_directory:
            return None
        session = self.segmented_edit_sessions.get(item.key)
        if session is None:
            session = {
                "baseline": item.chapter_directory.to_dict(),
                "undo": [],
                "redo": [],
                "dirty": False,
            }
            self.segmented_edit_sessions[item.key] = session
        return session

    def _record_segmented_structure_change(self):
        item = self.items.get(self.current_key)
        session = self._segmented_edit_session(item)
        if not item or not item.chapter_directory or session is None:
            raise ValueError("请先选择一条视频。")
        session["undo"].append(item.chapter_directory.to_dict())
        if len(session["undo"]) > 100:
            del session["undo"][0]
        session["redo"].clear()
        session["dirty"] = True
        self.segmented_edit_status_var.set("有未保存修改")
        return session

    def _restore_segmented_snapshot(self, snapshot, focus_segment_id=None, focus_offset=None):
        item = self.items.get(self.current_key)
        if not item:
            raise ValueError("请先选择一条视频。")
        item.chapter_directory = ChapterDirectoryState.from_mapping(snapshot)
        state = item.chapter_directory
        self.suppress_chapter_directory_sync = True
        try:
            self.chapter_project_name_var.set(state.project_name)
            self.chapter_base_directory_var.set(state.base_directory)
        finally:
            self.suppress_chapter_directory_sync = False
        self._update_chapter_project_path_preview()
        self.render_segmented_text_editor(focus_segment_id, focus_offset)
        self.render_chapter_folder_config_list()
        self._schedule_chapter_directory_save()

    def undo_segmented_structure(self, _event=None):
        if self.segmented_structure_busy:
            return "break"
        item = self.items.get(self.current_key)
        session = self._segmented_edit_session(item)
        if not item or not item.chapter_directory or not session or not session["undo"]:
            return None
        self.segmented_structure_busy = True
        try:
            session["redo"].append(item.chapter_directory.to_dict())
            snapshot = session["undo"].pop()
            self._restore_segmented_snapshot(snapshot)
            session["dirty"] = snapshot != session["baseline"]
            self.segmented_edit_status_var.set(
                "有未保存修改" if session["dirty"] else "当前分段修改已保存"
            )
            self._log(f"已撤销最近一次分段结构修改，共{len(item.chapter_directory.segmented_text_draft)}段。")
            return "break"
        finally:
            self.segmented_structure_busy = False

    def redo_segmented_structure(self, _event=None):
        if self.segmented_structure_busy:
            return "break"
        item = self.items.get(self.current_key)
        session = self._segmented_edit_session(item)
        if not item or not item.chapter_directory or not session or not session["redo"]:
            return None
        self.segmented_structure_busy = True
        try:
            session["undo"].append(item.chapter_directory.to_dict())
            snapshot = session["redo"].pop()
            self._restore_segmented_snapshot(snapshot)
            session["dirty"] = snapshot != session["baseline"]
            self.segmented_edit_status_var.set(
                "有未保存修改" if session["dirty"] else "当前分段修改已保存"
            )
            self._log(f"已恢复最近一次分段结构修改，共{len(item.chapter_directory.segmented_text_draft)}段。")
            return "break"
        finally:
            self.segmented_structure_busy = False

    def save_all_segmented_changes(self):
        try:
            item = self.items.get(self.current_key)
            if not item or not item.chapter_directory:
                raise ValueError("请先选择一条视频。")
            self._sync_chapter_directory_inputs()
            session = self._segmented_edit_session(item)
            session["baseline"] = item.chapter_directory.to_dict()
            session["dirty"] = False
            self.segmented_edit_status_var.set("当前分段修改已保存")
            self._save_chapter_directory_profile(item, flush=True)
            self._log("已保存全部分段文案与章节目录配置修改。")
        except Exception as exc:
            self._chapter_directory_failure("保存分段修改", exc)

    def discard_segmented_changes(self):
        try:
            item = self.items.get(self.current_key)
            session = self._segmented_edit_session(item)
            if not item or not session or not session.get("dirty"):
                self.segmented_edit_status_var.set("当前没有未保存的分段修改")
                return
            if not messagebox.askyesno("放弃分段修改", "确定放弃当前视频尚未保存的分段结构修改吗？"):
                return
            snapshot = session["baseline"]
            session["undo"].clear()
            session["redo"].clear()
            session["dirty"] = False
            self._restore_segmented_snapshot(snapshot)
            self.segmented_edit_status_var.set("已放弃未保存修改")
            self._save_chapter_directory_profile(item, flush=True)
            self._log("已放弃当前视频未保存的分段结构修改。")
        except Exception as exc:
            self._chapter_directory_failure("放弃分段修改", exc)

    def _on_transcript_view_changed(self):
        try:
            if self.transcript_views.get() == "分段文案":
                self._load_chapter_directory_ui(self.items.get(self.current_key))
        except Exception as exc:
            self._log(f"刷新分段文案页面失败：{exc}")

    def render_segmented_text_editor(self, focus_segment_id=None, focus_offset=None):
        if not hasattr(self, "segmented_text_list"):
            return
        previous_suppression = self.suppress_chapter_directory_sync
        self.suppress_chapter_directory_sync = True
        try:
            for child in self.segmented_text_list.winfo_children():
                child.destroy()
        finally:
            self.suppress_chapter_directory_sync = previous_suppression
        self.segmented_text_widgets = {}
        state = self._current_chapter_directory_state()
        if not state or not state.segmented_text_draft:
            _label(
                self.segmented_text_list,
                "当前没有分段文案。完成识别后会按时间轴分段初始化，也可以手动新增。",
                color=MUTED,
                wraplength=190,
                justify="center",
            ).pack(pady=30)
            return
        for index, segment in enumerate(state.segmented_text_draft):
            card = ctk.CTkFrame(self.segmented_text_list, fg_color=CARD, corner_radius=9)
            card.pack(fill="x", pady=3)
            header = ctk.CTkFrame(card, fg_color="transparent")
            header.pack(fill="x", padx=6, pady=(5, 2))
            _label(header, f"{segment.order:02d}", 11, True, BLUE).pack(side="left")
            _label(header, segment.segment_id, 8, False, MUTED).pack(side="right")
            editor = ctk.CTkTextbox(
                card, height=58, fg_color=SOFT, corner_radius=7, border_width=0, wrap="word"
            )
            editor.pack(fill="x", padx=6, pady=(0, 3))
            editor.insert("1.0", segment.text)
            editor.bind(
                "<KeyPress>",
                lambda event, widget=editor: self._track_segmented_ime_key(event, widget),
                add="+",
            )
            editor.bind(
                "<KeyRelease>",
                lambda _event=None, segment_id=segment.segment_id, widget=editor: self._on_segment_text_changed(
                    segment_id, widget
                ),
                add="+",
            )
            editor.bind(
                "<Return>",
                lambda event, segment_id=segment.segment_id, widget=editor: self.split_segmented_text_at_cursor(
                    event, segment_id, widget
                ),
            )
            editor.bind(
                "<BackSpace>",
                lambda event, segment_id=segment.segment_id, widget=editor: self.merge_segmented_text_backward(
                    event, segment_id, widget
                ),
            )
            editor.bind(
                "<Delete>",
                lambda event, segment_id=segment.segment_id, widget=editor: self.merge_segmented_text_forward(
                    event, segment_id, widget
                ),
            )
            editor.bind("<Control-z>", self.undo_segmented_structure)
            editor.bind("<Control-y>", self.redo_segmented_structure)
            editor.bind(
                "<FocusOut>",
                lambda _event=None, segment_id=segment.segment_id, widget=editor: self._on_segment_text_changed(
                    segment_id, widget
                ),
                add="+",
            )
            actions = ctk.CTkFrame(card, fg_color="transparent")
            actions.pack(fill="x", padx=4, pady=(0, 5))
            actions.grid_columnconfigure((0, 1, 2), weight=1)
            for column, (text, command) in enumerate((
                ("上移", lambda segment_id=segment.segment_id: self.move_segmented_text(segment_id, -1)),
                ("下移", lambda segment_id=segment.segment_id: self.move_segmented_text(segment_id, 1)),
                ("删除", lambda segment_id=segment.segment_id: self.delete_segmented_text(segment_id)),
            )):
                _button(actions, text, command, False, 42).grid(
                    row=0, column=column, sticky="ew", padx=1
                )
            self.segmented_text_widgets[segment.segment_id] = editor
        if focus_segment_id in self.segmented_text_widgets:
            focus_widget = self.segmented_text_widgets[focus_segment_id]
            def focus_editor(widget=focus_widget, offset=focus_offset):
                if not widget.winfo_exists():
                    return
                widget.focus_set()
                if offset is not None:
                    inner = getattr(widget, "_textbox", widget)
                    inner.mark_set("insert", f"1.0 + {max(0, int(offset))} chars")
                    inner.see("insert")
            self.after_idle(focus_editor)

    def _on_segment_text_changed(self, segment_id, widget):
        if self.suppress_chapter_directory_sync or not widget.winfo_exists():
            return
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if not segment:
            return
        segment.text = widget.get("1.0", "end-1c")
        self._schedule_chapter_directory_save()

    def _sync_visible_segment_text_widgets(self):
        for segment_id, widget in list(self.segmented_text_widgets.items()):
            if widget.winfo_exists():
                self._on_segment_text_changed(segment_id, widget)

    @staticmethod
    def _text_widget(widget):
        return getattr(widget, "_textbox", widget)

    def _track_segmented_ime_key(self, event, widget):
        key = str(widget)
        if int(getattr(event, "keycode", 0) or 0) == 229 or str(getattr(event, "keysym", "")) == "??":
            self.segmented_ime_activity[key] = time.monotonic() + 1.5
        elif str(getattr(event, "keysym", "")) in {"space", "Return"} and self.segmented_ime_activity.get(key, 0) > time.monotonic():
            self.after(100, lambda widget_key=key: self.segmented_ime_activity.pop(widget_key, None))

    def _is_ime_composing(self, widget) -> bool:
        inner = self._text_widget(widget)
        if os.name == "nt":
            context = None
            try:
                imm32 = ctypes.windll.imm32
                imm32.ImmGetContext.argtypes = [wintypes.HWND]
                imm32.ImmGetContext.restype = wintypes.HANDLE
                imm32.ImmGetCompositionStringW.argtypes = [
                    wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                ]
                imm32.ImmGetCompositionStringW.restype = wintypes.LONG
                imm32.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
                imm32.ImmReleaseContext.restype = wintypes.BOOL
                window_handle = wintypes.HWND(int(inner.winfo_id()))
                context = imm32.ImmGetContext(window_handle)
                if context:
                    # GCS_COMPSTR：输入法当前尚未确认的组合字符串。
                    if imm32.ImmGetCompositionStringW(context, 0x0008, None, 0) > 0:
                        return True
            except Exception:
                pass
            finally:
                if context:
                    try:
                        ctypes.windll.imm32.ImmReleaseContext(window_handle, context)
                    except Exception:
                        pass
        return self.segmented_ime_activity.get(str(widget), 0) > time.monotonic()

    @staticmethod
    def _has_text_selection(inner) -> bool:
        try:
            return bool(inner.tag_ranges("sel"))
        except tk.TclError:
            return False

    def split_segmented_text_at_cursor(self, event, segment_id, widget):
        if int(getattr(event, "state", 0) or 0) & 0x0001:
            return None
        if self.segmented_structure_busy or self._is_ime_composing(widget):
            return None
        self.segmented_structure_busy = True
        try:
            inner = self._text_widget(widget)
            full_text = inner.get("1.0", "end-1c")
            self._sync_visible_segment_text_widgets()
            self._record_segmented_structure_change()
            state = self._current_chapter_directory_state()
            segment = state.get(segment_id) if state else None
            if segment is None:
                raise ValueError("找不到需要拆分的分段文案。")
            if self._has_text_selection(inner):
                before = inner.get("1.0", "sel.first")
                after = inner.get("sel.last", "end-1c")
                segment.text = before + after
                split_offset = len(before)
            else:
                before = inner.get("1.0", "insert")
                segment.text = full_text
                split_offset = len(before)
            old_order = segment.order
            new_segment = state.split_at(segment_id, split_offset)
            self.render_segmented_text_editor(new_segment.segment_id, 0)
            self.render_chapter_folder_config_list()
            self._schedule_chapter_directory_save()
            self.chapter_directory_status_var.set(
                "分段结构已经修改，建议重新生成缺失目录。已有目录和素材不会自动删除。"
            )
            self._log(f"分段文案第{old_order}段在光标位置拆分")
            self._log(f"新增分段：{new_segment.segment_id}，共{len(state.segmented_text_draft)}段")
            return "break"
        except Exception as exc:
            self._chapter_directory_failure("按光标拆分分段文案", exc)
            return "break"
        finally:
            self.segmented_structure_busy = False

    def _merge_segmented_pair(self, first_segment_id, focus_offset, log_text):
        state = self._current_chapter_directory_state()
        if not state:
            raise ValueError("请先选择一条视频。")
        removed = state.merge_with_next(first_segment_id)
        state.record_detached_folder(removed)
        self.render_segmented_text_editor(first_segment_id, focus_offset)
        self.render_chapter_folder_config_list()
        self._schedule_chapter_directory_save()
        if removed.folder_created:
            notice = "被合并章节的文件夹已经创建，原目录将继续保留，不会自动删除。"
            self.chapter_directory_status_var.set(notice)
            self._log("分段结构已修改，已有磁盘目录保持不变")
            self._log(f"目录{removed.created_folder_name or removed.folder_name}已脱离当前分段结构")
        else:
            self.chapter_directory_status_var.set(
                "分段结构已经修改，建议重新生成缺失目录。已有目录和素材不会自动删除。"
            )
        self._log(log_text)
        self._log(f"分段序号已更新，共{len(state.segmented_text_draft)}段")

    def merge_segmented_text_backward(self, _event, segment_id, widget):
        if self.segmented_structure_busy or self._is_ime_composing(widget):
            return None
        inner = self._text_widget(widget)
        if self._has_text_selection(inner) or len(inner.get("1.0", "insert")) != 0:
            return None
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if not segment:
            return None
        index = state.segmented_text_draft.index(segment)
        if index <= 0:
            return None
        self.segmented_structure_busy = True
        try:
            self._sync_visible_segment_text_widgets()
            self._record_segmented_structure_change()
            previous = state.segmented_text_draft[index - 1]
            connection_offset = len(previous.text)
            self._merge_segmented_pair(
                previous.segment_id,
                connection_offset,
                f"第{index + 1}段已合并到第{index}段",
            )
            return "break"
        except Exception as exc:
            self._chapter_directory_failure("段首Backspace合并", exc)
            return "break"
        finally:
            self.segmented_structure_busy = False

    def merge_segmented_text_forward(self, _event, segment_id, widget):
        if self.segmented_structure_busy or self._is_ime_composing(widget):
            return None
        inner = self._text_widget(widget)
        if self._has_text_selection(inner):
            return None
        full_text = inner.get("1.0", "end-1c")
        if len(inner.get("1.0", "insert")) != len(full_text):
            return None
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if not segment:
            return None
        index = state.segmented_text_draft.index(segment)
        if index + 1 >= len(state.segmented_text_draft):
            return None
        self.segmented_structure_busy = True
        try:
            self._sync_visible_segment_text_widgets()
            self._record_segmented_structure_change()
            connection_offset = len(segment.text)
            self._merge_segmented_pair(
                segment_id,
                connection_offset,
                f"第{index + 2}段已合并到第{index + 1}段",
            )
            return "break"
        except Exception as exc:
            self._chapter_directory_failure("段尾Delete合并", exc)
            return "break"
        finally:
            self.segmented_structure_busy = False

    def add_segmented_text(self, after_segment_id=None):
        try:
            state = self._current_chapter_directory_state()
            if not state:
                self.chapter_directory_status_var.set("请先选择一条视频。")
                return
            self._sync_visible_segment_text_widgets()
            self._record_segmented_structure_change()
            new_segment = state.insert_after(after_segment_id)
            self.render_segmented_text_editor(new_segment.segment_id)
            self.render_chapter_folder_config_list()
            self._schedule_chapter_directory_save()
            self._log(f"已新增分段文案 {new_segment.order:02d}。")
        except Exception as exc:
            self._chapter_directory_failure("新增分段文案", exc)

    def delete_segmented_text(self, segment_id):
        try:
            state = self._current_chapter_directory_state()
            segment = state.get(segment_id) if state else None
            if not segment:
                raise ValueError("找不到需要删除的分段文案。")
            message = "确定删除这条分段文案吗？"
            if segment.folder_created:
                message += "\n\n该章节目录已经创建，删除文案不会自动删除原文件夹。"
            if not messagebox.askyesno("删除分段文案", message):
                return
            self._sync_visible_segment_text_widgets()
            self._record_segmented_structure_change()
            removed = state.delete(segment_id)
            state.record_detached_folder(removed)
            self.render_segmented_text_editor()
            self.render_chapter_folder_config_list()
            self._schedule_chapter_directory_save()
            if removed.folder_created:
                self.chapter_directory_status_var.set(
                    "被删除章节的文件夹已经创建，原目录将继续保留，不会自动删除；已脱离当前分段结构。"
                )
                self._log(f"目录{removed.created_folder_name or removed.folder_name}已脱离当前分段结构")
            self._log(f"已删除分段文案 {removed.segment_id}；未删除任何磁盘目录。")
        except Exception as exc:
            self._chapter_directory_failure("删除分段文案", exc)

    def move_segmented_text(self, segment_id, direction):
        try:
            self._sync_visible_segment_text_widgets()
            state = self._current_chapter_directory_state()
            segment = state.get(segment_id) if state else None
            if not state or not segment:
                return
            index = state.segmented_text_draft.index(segment)
            target = index - 1 if direction < 0 else index + 1
            if target < 0 or target >= len(state.segmented_text_draft):
                return
            self._record_segmented_structure_change()
            state.move(segment_id, direction)
            self.render_segmented_text_editor(segment_id)
            self.render_chapter_folder_config_list()
            if any(segment.folder_created for segment in state.segmented_text_draft):
                notice = "分段顺序已改变，目录预览已经更新，但已有文件夹不会自动重命名。"
                self.chapter_directory_status_var.set(notice)
                self._log(notice)
            self._schedule_chapter_directory_save()
        except Exception as exc:
            self._chapter_directory_failure("调整分段顺序", exc)

    def merge_segmented_text(self, segment_id):
        try:
            self._sync_visible_segment_text_widgets()
            state = self._current_chapter_directory_state()
            if not state:
                raise ValueError("请先选择一条视频。")
            self._record_segmented_structure_change()
            removed = state.merge_with_next(segment_id)
            state.record_detached_folder(removed)
            self.render_segmented_text_editor(segment_id)
            self.render_chapter_folder_config_list()
            if removed.folder_created:
                self.chapter_directory_status_var.set(
                    "被合并章节的文件夹已经创建，原目录将继续保留，不会自动删除。"
                )
            self._schedule_chapter_directory_save()
            self._log("已合并相邻分段文案；未修改完整文案、时间轴文案或磁盘目录。")
        except Exception as exc:
            self._chapter_directory_failure("合并分段文案", exc)

    def render_chapter_folder_config_list(self):
        if not hasattr(self, "chapter_folder_config_list"):
            return
        for child in self.chapter_folder_config_list.winfo_children():
            child.destroy()
        self.chapter_folder_widgets = {}
        state = self._current_chapter_directory_state()
        if not state or not state.segmented_text_draft:
            _label(
                self.chapter_folder_config_list,
                "暂无文件夹配置",
                color=MUTED,
            ).pack(pady=18)
            return
        for segment in state.segmented_text_draft:
            card = ctk.CTkFrame(self.chapter_folder_config_list, fg_color=CARD, corner_radius=8)
            card.pack(fill="x", padx=4, pady=3)
            top = ctk.CTkFrame(card, fg_color="transparent")
            top.pack(fill="x", padx=5, pady=(5, 2))
            create_var = tk.BooleanVar(value=segment.create_folder)
            ctk.CTkCheckBox(
                top,
                text=f"{segment.order:02d}",
                variable=create_var,
                width=48,
                command=lambda segment_id=segment.segment_id, variable=create_var: self._set_segment_create_folder(
                    segment_id, variable.get()
                ),
            ).pack(side="left")
            _button(
                top,
                "按文案重置",
                lambda segment_id=segment.segment_id: self.reset_folder_title_from_text(segment_id),
                False,
                78,
            ).pack(side="right")
            title_var = tk.StringVar(value=segment.folder_title)
            entry = ctk.CTkEntry(card, textvariable=title_var, height=30)
            entry.pack(fill="x", padx=6, pady=(0, 2))
            final_var = tk.StringVar(value=segment.folder_name)
            _label(
                card,
                textvariable=final_var,
                size=9,
                color=BLUE,
                wraplength=195,
                justify="left",
            ).pack(anchor="w", padx=7)
            state_text = segment.create_status
            if segment.folder_created and segment.created_folder_name != segment.folder_name:
                state_text += f"；已有目录保持：{segment.created_folder_name}"
            _label(
                card, state_text, 8, False, MUTED, wraplength=195, justify="left"
            ).pack(anchor="w", padx=7, pady=(1, 5))
            title_var.trace_add(
                "write",
                lambda *_args, segment_id=segment.segment_id, variable=title_var, preview=final_var: self._on_folder_title_typing(
                    segment_id, variable, preview
                ),
            )
            entry.bind(
                "<FocusOut>",
                lambda _event=None, segment_id=segment.segment_id, variable=title_var: self._commit_folder_title(
                    segment_id, variable
                ),
            )
            entry.bind(
                "<Return>",
                lambda _event=None, segment_id=segment.segment_id, variable=title_var: self._commit_folder_title(
                    segment_id, variable
                ),
            )
            self.chapter_folder_widgets[segment.segment_id] = {
                "create_var": create_var,
                "title_var": title_var,
                "final_var": final_var,
            }
        for record in state.detached_folders:
            detached = ctk.CTkFrame(
                self.chapter_folder_config_list, fg_color="#FFF7E8", corner_radius=8
            )
            detached.pack(fill="x", padx=4, pady=3)
            _label(
                detached,
                f"{record.get('folder_name') or '已有目录'} · 已脱离当前分段结构",
                9,
                True,
                MUTED,
                wraplength=190,
                justify="left",
            ).pack(anchor="w", padx=7, pady=(5, 1))
            if record.get("folder_path"):
                _label(
                    detached,
                    str(record["folder_path"]),
                    8,
                    False,
                    MUTED,
                    wraplength=190,
                    justify="left",
                ).pack(anchor="w", padx=7, pady=(0, 5))

    def _on_folder_title_typing(self, segment_id, variable, preview):
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if not segment:
            return
        value = variable.get()
        segment.folder_title = value
        segment.folder_title_custom = True
        safe = sanitize_folder_name(value, fallback="")
        preview.set(
            build_folder_name(segment.order, safe)
            if safe
            else f"{segment.order:02d}{FOLDER_NAME_SEPARATOR}（标题不能为空）"
        )
        self._schedule_chapter_directory_save()

    def _commit_folder_title(self, segment_id, variable):
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if not segment:
            return
        raw = variable.get().strip()
        if not raw:
            self.chapter_directory_status_var.set(f"第{segment.order:02d}章文件夹标题不能为空。")
            return
        safe = sanitize_folder_name(raw)
        segment.folder_title = safe
        if safe != raw:
            variable.set(safe)
            self.chapter_directory_status_var.set(
                f"第{segment.order:02d}章标题中的Windows非法字符已清理。"
            )
        self._schedule_chapter_directory_save()

    def _set_segment_create_folder(self, segment_id, selected):
        state = self._current_chapter_directory_state()
        segment = state.get(segment_id) if state else None
        if segment:
            segment.create_folder = bool(selected)
            self._schedule_chapter_directory_save()

    def set_all_chapter_folders(self, selected):
        state = self._current_chapter_directory_state()
        if not state:
            return
        for segment in state.segmented_text_draft:
            segment.create_folder = bool(selected)
        self.render_chapter_folder_config_list()
        self._schedule_chapter_directory_save()

    def reset_folder_title_from_text(self, segment_id):
        try:
            self._sync_visible_segment_text_widgets()
            state = self._current_chapter_directory_state()
            segment = state.get(segment_id) if state else None
            if not segment:
                raise ValueError("找不到需要重置名称的分段文案。")
            segment.folder_title = default_folder_title(segment.text)
            segment.folder_title_custom = False
            self.render_chapter_folder_config_list()
            self._schedule_chapter_directory_save()
            self._log(f"第{segment.order:02d}章文件夹标题已重新根据分段文案生成。")
        except Exception as exc:
            self._chapter_directory_failure("重新生成文件夹标题", exc)

    def _on_chapter_project_fields_changed(self, *_args):
        if self.suppress_chapter_directory_sync:
            return
        state = self._current_chapter_directory_state()
        if state:
            state.project_name = self.chapter_project_name_var.get()
            state.base_directory = self.chapter_base_directory_var.get()
            self._schedule_chapter_directory_save()
        self._update_chapter_project_path_preview()

    def _update_chapter_project_path_preview(self):
        base = self.chapter_base_directory_var.get().strip()
        raw_name = self.chapter_project_name_var.get().strip()
        safe_name = sanitize_folder_name(raw_name, fallback="") if raw_name else ""
        if base and safe_name:
            self.chapter_project_path_var.set(f"最终项目路径：{Path(base) / safe_name}")
        else:
            self.chapter_project_path_var.set("最终项目路径：请设置项目名称和总保存位置")

    def pick_chapter_base_directory(self):
        try:
            value = filedialog.askdirectory(title="选择章节目录总保存位置")
            if value:
                self.chapter_base_directory_var.set(value)
                self.chapter_directory_status_var.set("已选择总保存位置。")
        except Exception as exc:
            self._chapter_directory_failure("选择总保存位置", exc)

    def _sync_chapter_directory_inputs(self):
        self._sync_visible_segment_text_widgets()
        state = self._current_chapter_directory_state()
        if not state:
            raise ValueError("请先选择一条视频。")
        state.project_name = self.chapter_project_name_var.get().strip()
        state.base_directory = self.chapter_base_directory_var.get().strip()
        for segment_id, widgets in list(self.chapter_folder_widgets.items()):
            segment = state.get(segment_id)
            if segment:
                segment.create_folder = bool(widgets["create_var"].get())
                segment.folder_title = widgets["title_var"].get().strip()
        return state

    def preview_chapter_directory(self):
        try:
            state = self._sync_chapter_directory_inputs()
            plan = prepare_chapter_directory_plan(state)
            preview = format_directory_preview(plan)
            if state.detached_folders:
                preview += "\n\n已脱离当前分段结构（仅记录，不会自动删除）："
                preview += "".join(
                    f"\n- {record.get('folder_name') or record.get('folder_path') or '已有目录'}"
                    for record in state.detached_folders
                )
            self._set_readonly_text(self.chapter_directory_preview_text, preview)
            state.project_name = plan.project_name
            self.chapter_directory_status_var.set(
                "目录预览检查通过。" + (" " + "；".join(plan.warnings) if plan.warnings else "")
            )
            self._save_chapter_directory_profile(self.items.get(self.current_key), flush=False)
            return plan
        except ChapterDirectoryValidationError as exc:
            message = "目录预览未通过：\n" + "\n".join(f"- {error}" for error in exc.errors)
            self._set_readonly_text(self.chapter_directory_preview_text, message)
            self.chapter_directory_status_var.set(exc.errors[0] if exc.errors else "目录预览未通过。")
            self._log(message.replace("\n", "；"))
            return None
        except Exception as exc:
            self._chapter_directory_failure("预览章节目录", exc)
            return None

    def generate_chapter_directories(self):
        if self.chapter_directory_generation_active:
            self.chapter_directory_status_var.set("章节目录正在生成，请勿重复点击。")
            return
        plan = self.preview_chapter_directory()
        if not plan:
            return
        preview = format_directory_preview(plan)
        question = preview + "\n\n确认创建缺失目录吗？已有目录及其中素材会原样保留。"
        if not messagebox.askyesno("生成章节文件夹", question):
            return
        self.chapter_directory_generation_active = True
        self.generate_chapter_directory_button.configure(state="disabled", text="生成中…")
        self.chapter_directory_status_var.set("正在生成章节目录，请稍候……")
        item_key = self.current_key
        thread_logs: list[str] = []

        def worker():
            try:
                result = create_chapter_directories(plan, thread_logs.append)
                self.chapter_directory_events.put((item_key, result, thread_logs, None))
            except Exception as exc:
                self.chapter_directory_events.put((item_key, None, thread_logs, exc))

        threading.Thread(target=worker, daemon=True, name="chapter-directory-creator").start()

    def _poll_chapter_directory_events(self):
        while not self.chapter_directory_events.empty():
            item_key, result, messages, error = self.chapter_directory_events.get_nowait()
            self._finish_chapter_directory_generation(item_key, result, messages, error)

    def _finish_chapter_directory_generation(self, item_key, result, messages, error):
        self.chapter_directory_generation_active = False
        self.generate_chapter_directory_button.configure(state="normal", text="生成章节文件夹")
        for message in messages:
            self._log(message)
        item = self.items.get(item_key)
        if error:
            self._chapter_directory_failure("生成章节目录", error)
            return
        self.last_chapter_directory_result = result
        if item and item.chapter_directory:
            state = item.chapter_directory
            state.last_generated_at = datetime.now().isoformat(timespec="seconds")
            state.last_project_path = str(result.project_path)
            state.last_summary = f"目录创建完成：{result.summary}"
            self._save_chapter_directory_profile(item, flush=True)
        if item_key == self.current_key:
            self.chapter_directory_status_var.set(
                f"目录创建完成：{result.summary}"
                + (f"；映射文件失败：{result.mapping_error}" if result.mapping_error else "")
            )
            self.render_chapter_folder_config_list()
            self.preview_chapter_directory()
        messagebox.showinfo(
            "章节目录创建完成",
            f"项目目录：{result.project_path}\n{result.summary}"
            + (f"\n映射文件失败：{result.mapping_error}" if result.mapping_error else ""),
        )

    def _chapter_project_path(self) -> Path | None:
        state = self._current_chapter_directory_state()
        if state and state.last_project_path:
            return Path(state.last_project_path)
        base = self.chapter_base_directory_var.get().strip()
        name = sanitize_folder_name(self.chapter_project_name_var.get().strip(), fallback="")
        return Path(base) / name if base and name else None

    def open_chapter_project_directory(self):
        try:
            path = self._chapter_project_path()
            if not path or not path.is_dir():
                raise ValueError("项目目录尚未生成。")
            os.startfile(str(path))
            self._log(f"已打开项目目录：{path}")
        except Exception as exc:
            self._chapter_directory_failure("打开项目目录", exc)

    def copy_chapter_project_path(self):
        try:
            path = self._chapter_project_path()
            if not path or not path.is_dir():
                raise ValueError("项目目录尚未生成。")
            self.clipboard_clear()
            self.clipboard_append(str(path))
            self.chapter_directory_status_var.set("项目路径已复制。")
            self._log(f"已复制项目路径：{path}")
        except Exception as exc:
            self._chapter_directory_failure("复制项目路径", exc)

    def send_to_batch_mix(self):
        try:
            path = self._chapter_project_path()
            if not path or not path.is_dir():
                raise ValueError("请先生成章节项目目录。")
            opener = getattr(self.app, "open_batch_mix_project", None)
            if not callable(opener):
                raise RuntimeError("批量混剪项目接收接口不可用。")
            if opener(path, auto_scan=True):
                self.chapter_directory_status_var.set("项目已发送，批量混剪工作台正在扫描章节。")
                self._log("项目已发送到批量混剪工作台，正在读取章节。")
            else:
                self.chapter_directory_status_var.set("项目发送已取消或未通过章节检查。")
        except Exception as exc:
            self._chapter_directory_failure("发送到批量混剪", exc)

    def on_batch_mix_project_received(self, project_path: Path, chapter_count: int):
        self.chapter_directory_status_var.set(
            f"项目已发送到批量混剪工作台，共识别{chapter_count}个章节。"
        )
        self._log(f"项目已发送到批量混剪工作台，共识别{chapter_count}个章节。")

    def show_chapter_creation_log(self):
        state = self._current_chapter_directory_state()
        if state and state.last_summary:
            messagebox.showinfo(
                "章节目录创建日志",
                f"{state.last_summary}\n最后生成时间：{state.last_generated_at or '—'}\n"
                f"项目路径：{state.last_project_path or '—'}\n\n详细过程保留在页面底部日志中。",
            )
        else:
            self.chapter_directory_status_var.set("当前视频还没有章节目录创建记录。")

    def _chapter_directory_failure(self, action, exc):
        message = f"{action}失败：{exc}"
        self.chapter_directory_status_var.set(message)
        self._log(message)

    def _update_transcript_previews(self, item: MaterialScanItem | None):
        if not hasattr(self, "timed_transcript_text"):
            return
        segments = list(item.transcript_segments or []) if item else []
        timed = "\n".join(
            f"[{self._clock(getattr(segment, 'start', 0.0))} - "
            f"{self._clock(getattr(segment, 'end', 0.0))}] "
            f"{str(getattr(segment, 'text', '') or '').strip()}"
            for segment in segments
            if str(getattr(segment, "text", "") or "").strip()
        )
        self._set_readonly_text(
            self.timed_transcript_text,
            timed or "当前识别结果暂无时间轴数据；生成拆片方案时会安全兼容。",
        )
        if item:
            self._ensure_segmented_text_draft(item)
        if item and item.key == self.current_key:
            self._load_chapter_directory_ui(item)

    def save_transcript_edit(self):
        try:
            item = self.items.get(self.current_key)
            if not item:
                self._show_transcript_notice("请先选择一条视频")
                return
            self._save_current_transcript()
            self._show_transcript_notice("文案修改已保存到当前任务")
            self._log(f"{item.path.name}：已保存当前文案编辑内容。")
        except Exception as exc:
            self._log(f"保存文案修改失败：{exc}")
            self.transcript_notice_var.set(f"保存失败：{exc}")

    def _current_split_item(self) -> MaterialScanItem | None:
        return self.items.get(self.current_key)

    def _current_split_plan(self) -> SplitPlan | None:
        item = self._current_split_item()
        return item.split_plan if item else None

    def _split_failure(self, action: str, exc):
        message = f"{action}失败：{exc}"
        self.split_notice_var.set(message)
        self._log(message)

    def render_split_timeline(self):
        if not hasattr(self, "split_timeline"):
            return
        for child in self.split_timeline.winfo_children():
            child.destroy()
        plan = self._current_split_plan()
        if not plan or not plan.segments:
            _label(self.split_timeline, "尚无拆片方案", color=MUTED).pack(side="left", padx=16, pady=18)
            self.segment_playhead_progress.set(0)
            self.selected_segment_var.set("当前片段：未选择")
            return
        ordered = sorted(plan.segments, key=lambda segment: (segment.start_time, segment.end_time))
        total_duration = max(plan.video_duration, max(segment.end_time for segment in ordered), 0.01)
        self.split_timeline.update_idletasks()
        available_width = max(320, self.split_timeline.winfo_width() - 22)
        proportional_width = max(available_width, len(ordered) * 84)
        for segment in ordered:
            active = segment.segment_id == plan.selected_segment_id
            block_width = max(80, round(proportional_width * segment.duration / total_duration))
            ctk.CTkButton(
                self.split_timeline,
                text=f"片段 {segment.segment_id}\n{segment.start_time:.1f}s–{segment.end_time:.1f}s",
                command=lambda segment_id=segment.segment_id: self.select_split_segment(
                    segment_id, seek=True, source="timeline"
                ),
                width=block_width,
                height=54,
                corner_radius=10,
                fg_color=BLUE if active else "#E8F2FF",
                hover_color="#0066D6" if active else "#D9E9FF",
                text_color="#FFFFFF" if active else TEXT,
                font=("Microsoft YaHei UI", 10, "bold"),
            ).pack(side="left", padx=2, pady=7)
        self._refresh_selected_segment_editor()

    def render_split_list(self, focus_segment_id=None):
        if not hasattr(self, "split_list"):
            return
        for child in self.split_list.winfo_children():
            child.destroy()
        self.split_segment_widgets = {}
        plan = self._current_split_plan()
        if not plan or not plan.segments:
            _label(
                self.split_list,
                "尚未生成拆片方案，请先完成文案识别并生成拆片方案。",
                color=MUTED,
                wraplength=350,
                justify="center",
            ).pack(pady=34)
            return
        ordered = sorted(plan.segments, key=lambda segment: (segment.start_time, segment.end_time))
        for index, segment in enumerate(ordered):
            active = segment.segment_id == plan.selected_segment_id
            card = ctk.CTkFrame(
                self.split_list,
                fg_color="#E8F2FF" if active else CARD,
                corner_radius=12,
            )
            card.pack(fill="x", pady=4)
            self.split_segment_widgets[segment.segment_id] = card
            ctk.CTkButton(
                card,
                text=(
                    f"片段 {segment.segment_id}  ·  {segment.start_time:.3f}s → {segment.end_time:.3f}s\n"
                    f"时长 {segment.duration:.3f}s  ·  状态：{segment.status}"
                ),
                command=lambda segment_id=segment.segment_id: self.select_split_segment(
                    segment_id, seek=True, source="list"
                ),
                anchor="w",
                height=48,
                corner_radius=10,
                fg_color="transparent",
                hover_color="#D9E9FF",
                text_color=TEXT,
                font=("Microsoft YaHei UI", 10, "bold"),
            ).pack(fill="x", padx=6, pady=(6, 2))
            _label(card, f"对应文案：{segment.text or '—'}", 10, False, TEXT, wraplength=350, justify="left").pack(
                fill="x", anchor="w", padx=10
            )
            _label(card, f"切割依据：{segment.split_reason}", 10, False, MUTED).pack(
                fill="x", anchor="w", padx=10, pady=(2, 5)
            )
            actions = ctk.CTkFrame(card, fg_color="transparent")
            actions.pack(fill="x", padx=6, pady=(0, 7))
            actions.grid_columnconfigure((0, 1, 2), weight=1)
            _button(
                actions,
                "预览片段",
                lambda segment_id=segment.segment_id: self.preview_split_segment(segment_id),
                True,
                76,
            ).grid(row=0, column=0, sticky="ew", padx=2, pady=2)
            _button(
                actions,
                "拆分当前片段",
                lambda segment_id=segment.segment_id: self.split_segment_at_current(segment_id),
                False,
                86,
            ).grid(row=0, column=1, sticky="ew", padx=2, pady=2)
            previous_button = _button(
                actions,
                "合并上一片段",
                lambda segment_id=segment.segment_id: self.merge_split_segment(segment_id, -1),
                False,
                86,
            )
            previous_button.grid(row=0, column=2, sticky="ew", padx=2, pady=2)
            previous_button.configure(state="normal" if index > 0 else "disabled")
            next_button = _button(
                actions,
                "合并下一片段",
                lambda segment_id=segment.segment_id: self.merge_split_segment(segment_id, 1),
                False,
                86,
            )
            next_button.grid(row=1, column=0, columnspan=2, sticky="ew", padx=2, pady=2)
            next_button.configure(state="normal" if index + 1 < len(ordered) else "disabled")
            _button(
                actions,
                "删除片段",
                lambda segment_id=segment.segment_id: self.delete_split_segment(segment_id),
                False,
                76,
            ).grid(row=1, column=2, sticky="ew", padx=2, pady=2)
        if focus_segment_id in self.split_segment_widgets:
            self.after_idle(lambda segment_id=focus_segment_id: self._scroll_split_list_to(segment_id))

    def _scroll_split_list_to(self, segment_id):
        widget = self.split_segment_widgets.get(segment_id)
        if not widget or not widget.winfo_exists():
            return
        try:
            canvas = self.split_list._parent_canvas
            content_height = max(1, self.split_list.winfo_reqheight())
            canvas.yview_moveto(max(0.0, min(1.0, widget.winfo_y() / content_height)))
        except Exception:
            pass

    def _refresh_selected_segment_editor(self):
        plan = self._current_split_plan()
        segment = plan.selected_segment if plan else None
        if not segment:
            self.selected_segment_var.set("当前片段：未选择")
            self.split_start_var.set("0.000")
            self.split_end_var.set("0.000")
            return
        self.selected_segment_var.set(
            f"当前片段：{segment.segment_id} · {segment.duration:.3f} 秒 · {segment.status}"
        )
        self.split_start_var.set(f"{segment.start_time:.3f}")
        self.split_end_var.set(f"{segment.end_time:.3f}")

    def render_split_views(self, focus_segment_id=None):
        self.render_split_timeline()
        self.render_split_list(focus_segment_id)
        self._refresh_selected_segment_editor()
        plan = self._current_split_plan()
        if plan and plan.segments:
            self.split_notice_var.set(plan.message or f"当前方案共 {len(plan.segments)} 个片段。")
            self.export_notice_var.set("真实视频切割将在下一阶段接入。")
        else:
            self.split_notice_var.set("尚未生成拆片方案，请先完成文案识别并生成拆片方案。")
            self.export_notice_var.set("请先生成并确认拆片方案。")

    def select_split_segment(self, segment_id, seek=True, source="list"):
        try:
            plan = self._current_split_plan()
            if not plan:
                return
            segment = plan.select(segment_id)
            if not segment:
                return
            if seek and self.preview_player and self.preview_player.opened:
                self.preview_player.seek(segment.start_time)
                self.timeline.set(segment.start_time)
            if source == "timeline":
                self.info_tabs.set("拆片方案")
            self.render_split_views(segment.segment_id if source == "timeline" else None)
        except Exception as exc:
            self._split_failure("选择片段", exc)

    def generate_mock_split_plan(self):
        try:
            item = self._current_split_item()
            if not item:
                self.split_notice_var.set("请先从左侧选择一条视频。")
                return
            if item.status != "可用" or not item.metadata:
                self.split_notice_var.set("视频信息尚未读取完成，请稍候。")
                return
            item.processing_status = "正在分析拆片点"
            self.render_list()
            transcript_text = (
                item.transcript_user_edited or item.transcript_display or item.transcript_raw
            )
            result = generate_split_plan(
                item.path,
                item.metadata.duration,
                item.transcript_segments,
                {"transcript_text": transcript_text, "mock_segment_count": 3},
            )
            if not result.get("success"):
                item.processing_status = "待处理"
                item.split_error = str(result.get("message", "无法生成拆片方案"))
                self.split_notice_var.set(item.split_error)
                self._log(f"{item.path.name}：{item.split_error}")
                self.render_list()
                return
            item.split_plan.video_path = str(item.path)
            item.split_plan.video_duration = float(item.metadata.duration)
            item.split_plan.replace_segments(
                result.get("segments", []),
                status="拆片方案待确认",
                message=str(result.get("message", "")),
            )
            item.processing_status = "拆片方案待确认"
            item.split_error = ""
            self.render_split_views(item.split_plan.selected_segment_id)
            self.render_list()
            self._log(f"{item.path.name}：已生成 {len(item.split_plan.segments)} 个模拟拆片片段。")
        except Exception as exc:
            item = self._current_split_item()
            if item:
                item.processing_status = "处理失败"
                item.split_error = str(exc)
            self._split_failure("生成拆片方案", exc)
            self.render_list()

    def restore_mock_split_plan(self):
        try:
            self.generate_mock_split_plan()
            item = self._current_split_item()
            if item and item.split_plan.segments:
                self._log(f"{item.path.name}：已恢复模拟自动拆片方案。")
        except Exception as exc:
            self._split_failure("恢复自动方案", exc)

    def clear_split_plan(self):
        try:
            item = self._current_split_item()
            if not item:
                self.split_notice_var.set("请先选择一条视频。")
                return
            item.split_plan.clear("拆片方案已清空。")
            item.processing_status = "待处理"
            item.split_error = ""
            self.preview_stop_at = None
            self.render_split_views()
            self.render_list()
            self._log(f"{item.path.name}：已清空拆片方案，未修改任何视频文件。")
        except Exception as exc:
            self._split_failure("清空拆片方案", exc)

    def save_selected_segment_time(self):
        try:
            plan = self._current_split_plan()
            if not plan or not plan.selected_segment:
                raise ValueError("请先选择一个片段。")
            segment = plan.update_segment(
                plan.selected_segment.segment_id,
                float(self.split_start_var.get()),
                float(self.split_end_var.get()),
            )
            self._after_split_mutation(f"已更新片段 {segment.segment_id} 的时间范围。")
        except Exception as exc:
            self._split_failure("保存片段时间", exc)

    def split_selected_at_playhead(self):
        try:
            plan = self._current_split_plan()
            if not plan or not plan.selected_segment:
                raise ValueError("请先选择一个片段。")
            position = self.preview_player.position() if self.preview_player and self.preview_player.opened else 0.0
            plan.split_segment(plan.selected_segment.segment_id, position)
            self._after_split_mutation(f"已在 {position:.3f} 秒拆分当前片段。")
        except Exception as exc:
            self._split_failure("在播放位置拆分", exc)

    def split_segment_at_current(self, segment_id):
        try:
            plan = self._current_split_plan()
            segment = plan.get(segment_id) if plan else None
            if not segment:
                raise ValueError("找不到需要拆分的片段。")
            position = self.preview_player.position() if self.preview_player and self.preview_player.opened else 0.0
            if not (segment.start_time < position < segment.end_time):
                position = (segment.start_time + segment.end_time) / 2
            plan.split_segment(segment.segment_id, position)
            self._after_split_mutation(f"片段 {segment.segment_id} 已拆分为两个不重叠片段。")
        except Exception as exc:
            self._split_failure("拆分当前片段", exc)

    def merge_split_segment(self, segment_id, direction):
        try:
            plan = self._current_split_plan()
            if not plan:
                raise ValueError("请先生成拆片方案。")
            merged = plan.merge_segment(segment_id, direction)
            self._after_split_mutation(f"已合并片段，当前片段为 {merged.segment_id}。")
        except Exception as exc:
            self._split_failure("合并片段", exc)

    def delete_split_segment(self, segment_id):
        try:
            plan = self._current_split_plan()
            if not plan:
                raise ValueError("请先生成拆片方案。")
            removed = plan.delete_segment(segment_id)
            self._after_split_mutation(f"已删除片段 {removed.segment_id}。")
        except Exception as exc:
            self._split_failure("删除片段", exc)

    def _after_split_mutation(self, message: str):
        item = self._current_split_item()
        if item:
            item.processing_status = "拆片方案待确认" if item.split_plan.segments else "待处理"
            item.split_error = ""
            item.split_plan.message = message
        self.render_split_views(self._current_split_plan().selected_segment_id if self._current_split_plan() else None)
        self.render_list()
        self._log(message)

    def preview_split_segment(self, segment_id):
        try:
            item = self._current_split_item()
            plan = self._current_split_plan()
            segment = plan.get(segment_id) if plan else None
            if not item or not segment:
                raise ValueError("找不到需要预览的片段。")
            if not self.preview_player.opened:
                self._open_preview(item)
            if not self.preview_player.opened:
                raise RuntimeError("内嵌播放器不可用，无法按片段范围预览。")
            plan.select(segment.segment_id)
            self.preview_player.seek(segment.start_time)
            self.preview_player.play()
            self.preview_stop_at = segment.end_time
            self.render_split_views(segment.segment_id)
            self._log(f"开始预览片段 {segment.segment_id}：{segment.start_time:.3f}s–{segment.end_time:.3f}s")
        except Exception as exc:
            self._split_failure("预览片段", exc)

    def _sync_segment_for_position(self, position: float):
        plan = self._current_split_plan()
        if not plan or not plan.segments:
            return
        segment = plan.segment_at(position)
        if segment and segment.segment_id != plan.selected_segment_id:
            plan.select(segment.segment_id)
            self.render_split_views(segment.segment_id)

    def pick_split_output_directory(self):
        try:
            value = filedialog.askdirectory(title="选择拆片输出目录")
            if value:
                self.split_output_dir_var.set(value)
                self.save_split_export_settings()
        except Exception as exc:
            self._split_failure("选择导出目录", exc)

    def save_split_export_settings(self):
        try:
            settings = SplitExportSettings(
                output_directory=self.split_output_dir_var.get().strip(),
                naming_rule=self.split_naming_var.get().strip() or "{原文件名}_片段_{序号}",
                keep_original_audio=bool(self.split_keep_audio_var.get()),
                export_full_transcript=bool(self.split_export_full_text_var.get()),
                export_segment_transcript=bool(self.split_export_segment_text_var.get()),
                export_txt=bool(self.split_export_txt_var.get()),
                export_srt=bool(self.split_export_srt_var.get()),
            )
            self.split_export_settings = settings
            self.app.config_data["split_export_settings"] = settings.to_dict()
            self.app.save_all_config()
            plan = self._current_split_plan()
            self.export_notice_var.set(
                "真实视频切割将在下一阶段接入。"
                if plan and plan.segments
                else "设置已保存；请先生成并确认拆片方案。"
            )
            self._log("拆片导出设置已保存；本阶段不会生成视频文件。")
        except Exception as exc:
            self.export_notice_var.set(f"保存导出设置失败：{exc}")
            self._log(f"保存拆片导出设置失败：{exc}")

    def _build_transcript_settings(self, parent):
        engine_row = ctk.CTkFrame(parent, fg_color="transparent")
        engine_row.pack(fill="x", padx=8, pady=(7, 3))
        _label(engine_row, "Whisper本地识别", 11, True).pack(side="left")
        _label(engine_row, "中文 / CPU int8", 10, False, MUTED).pack(side="right")
        mode_row = ctk.CTkFrame(parent, fg_color="transparent")
        mode_row.pack(fill="x", padx=8, pady=3)
        _label(mode_row, "识别模式", 10, True).pack(side="left")
        ctk.CTkOptionMenu(
            mode_row,
            values=[MODE_SPEED, MODE_BALANCED, MODE_ACCURATE],
            variable=self.transcript_mode_var,
            command=lambda _value: self._recognition_setting_changed(),
            width=160,
            height=30,
        ).pack(side="right")
        model_row = ctk.CTkFrame(parent, fg_color="transparent")
        model_row.pack(fill="x", padx=8, pady=3)
        _label(model_row, "使用模型", 10, True).pack(side="left")
        self.model_menu = ctk.CTkOptionMenu(
            model_row,
            values=list(SUPPORTED_MODELS),
            variable=self.transcript_model_var,
            command=lambda _value: self._recognition_setting_changed(),
            width=108,
            height=30,
        )
        self.model_menu.pack(side="right")
        _label(parent, size=10, color=MUTED, textvariable=self.model_status_var).pack(
            anchor="w", padx=10, pady=(2, 2)
        )
        model_actions = ctk.CTkFrame(parent, fg_color="transparent")
        model_actions.pack(fill="x", padx=8, pady=(0, 3))
        _button(model_actions, "选择模型目录", self.choose_whisper_model, False, 100).pack(side="left")
        _button(model_actions, "模型管理", self.show_model_management, False, 80).pack(side="left", padx=4)
        _button(model_actions, "安装说明", self.show_whisper_install_help, False, 80).pack(side="left")

        lexicon_row = ctk.CTkFrame(parent, fg_color="transparent")
        lexicon_row.pack(fill="x", padx=8, pady=3)
        _label(lexicon_row, "产品词库", 10, True).pack(side="left")
        self.lexicon_menu = ctk.CTkOptionMenu(
            lexicon_row,
            values=self._lexicon_values(),
            variable=self.lexicon_var,
            command=self.select_lexicon,
            width=160,
            height=30,
        )
        self.lexicon_menu.pack(side="right")
        lexicon_actions = ctk.CTkFrame(parent, fg_color="transparent")
        lexicon_actions.pack(fill="x", padx=8, pady=(0, 3))
        _button(lexicon_actions, "新建", self.new_lexicon, False, 62).pack(side="left", padx=2)
        _button(lexicon_actions, "保存当前关键词", self.save_lexicon, False, 112).pack(side="left", padx=2)
        _button(lexicon_actions, "删除", self.delete_lexicon, False, 62).pack(side="left", padx=2)
        _label(parent, "产品关键词（逗号、顿号或换行分隔，最多30个）", 10, True).pack(
            anchor="w", padx=10, pady=(2, 2)
        )
        self.keyword_text = ctk.CTkTextbox(
            parent, height=58, fg_color=CARD, corner_radius=10, border_width=0, wrap="word"
        )
        self.keyword_text.pack(fill="x", padx=8, pady=(0, 4))
        option_row = ctk.CTkFrame(parent, fg_color="transparent")
        option_row.pack(fill="x", padx=8, pady=(1, 7))
        ctk.CTkCheckBox(
            option_row, text="过滤静音和纯音乐", variable=self.vad_enabled_var,
            command=self._recognition_setting_changed, width=130, font=("Microsoft YaHei UI", 10),
        ).grid(row=0, column=0, sticky="w", pady=2)
        ctk.CTkCheckBox(
            option_row, text="自动添加标点", variable=self.add_punctuation_var,
            command=self._recognition_setting_changed, width=110, font=("Microsoft YaHei UI", 10),
        ).grid(row=0, column=1, sticky="w", pady=2)
        ctk.CTkCheckBox(
            option_row, text="合并过短分句", variable=self.merge_segments_var,
            command=self._recognition_setting_changed, width=130, font=("Microsoft YaHei UI", 10),
        ).grid(row=1, column=0, sticky="w", pady=2)
        ctk.CTkCheckBox(
            option_row, text="去除口头语", variable=self.remove_fillers_var,
            command=self._recognition_setting_changed, width=110, font=("Microsoft YaHei UI", 10),
        ).grid(row=1, column=1, sticky="w", pady=2)

    def _migrate_legacy_transcription_config(self):
        """一次性移除旧识别引擎字段，并保留已有 Whisper 模型目录。"""
        config = self.app.config_data
        migration_key = "whisper_only_migration_v1"
        if config.get(migration_key):
            return ""
        changed = False
        old_engine_values = ("windows", "windows_fast", "system", "sapi", "系统", "本地中文")
        projects = dict(config.get("transcription_project_settings") or {})
        migrated_projects = {}
        for project_key, raw_settings in projects.items():
            settings = dict(raw_settings or {})
            engine_value = str(
                settings.pop("engine", settings.pop("recognition_engine", ""))
            ).strip().casefold()
            if engine_value:
                changed = True
                if any(value in engine_value for value in old_engine_values):
                    settings["mode"] = MODE_BALANCED
            settings.setdefault("mode", MODE_BALANCED)
            selected = str(settings.get("selected_model", "") or "")
            if selected not in SUPPORTED_MODELS:
                settings["selected_model"] = (
                    "medium" if settings["mode"] == MODE_ACCURATE
                    else "base" if settings["mode"] == MODE_SPEED
                    else "small"
                )
            migrated_projects[project_key] = settings
        config["transcription_project_settings"] = migrated_projects

        model_paths = dict(config.get("whisper_model_paths") or {})
        for name, value in dict(config.pop("asr_model_paths", {}) or {}).items():
            if name in SUPPORTED_MODELS and value and not model_paths.get(name):
                model_paths[name] = value
                changed = True
        legacy_model = str(config.get("asr_model_path", "") or "").strip()
        if legacy_model and not model_paths.get("small"):
            model_paths["small"] = legacy_model
            changed = True
        config["whisper_model_paths"] = model_paths

        for key in ("recognition_engine", "transcript_engine", "asr_engine"):
            if key in config:
                config.pop(key, None)
                changed = True
        config[migration_key] = True
        try:
            self.app.save_all_config()
        except Exception:
            pass
        return "已将旧识别配置迁移为 Whisper 本地识别。" if changed else ""

    @staticmethod
    def _default_lexicons():
        return {
            "双联屏计时器": "琪特\n双联屏计时器\n全彩表盘\n可视化倒计时\n静音走时\n认时间\n时间管理\n写作业\n阅读\n休息",
            "智能语音闹钟": "琪特\n智能语音闹钟\n离线语音\n语音唤醒\n不用联网\n不用蓝牙\n三组闹钟\n五首闹铃\n柔光夜灯\n断电记忆",
            "搅拌杯": "搅拌杯\n一键搅拌\n磁吸转子\n触屏显温\n冲奶\n奶粉\n细腻少气泡",
        }

    def _lexicon_values(self):
        return ["不使用词库", *sorted(self.product_lexicons)]

    def _project_settings_key(self):
        value = self.input_var_value()
        return value or "__default__"

    def input_var_value(self):
        variable = getattr(self.app, "input_var", None)
        return str(variable.get()).strip() if variable else ""

    def _load_project_transcription_settings(self):
        project_key = self._project_settings_key()
        self.loaded_project_key = project_key
        projects = dict(self.app.config_data.get("transcription_project_settings") or {})
        settings = dict(projects.get(project_key) or {})
        mode = settings.get("mode", MODE_BALANCED)
        self.transcript_mode_var.set(mode)
        selected_model = settings.get("selected_model", "")
        if selected_model not in SUPPORTED_MODELS:
            selected_model = (
                "base" if mode == MODE_SPEED
                else "medium" if mode == MODE_ACCURATE
                else "small"
            )
        self.transcript_model_var.set(selected_model)
        self.vad_enabled_var.set(bool(settings.get("vad_enabled", True)))
        self.add_punctuation_var.set(bool(settings.get("add_punctuation", True)))
        self.merge_segments_var.set(bool(settings.get("merge_short_segments", True)))
        self.remove_fillers_var.set(bool(settings.get("remove_fillers", False)))
        selected_lexicon = settings.get("lexicon", "不使用词库")
        if selected_lexicon not in self._lexicon_values():
            selected_lexicon = "不使用词库"
        self.lexicon_var.set(selected_lexicon)
        keywords = settings.get("keywords", "")
        self.keyword_text.delete("1.0", "end")
        if keywords:
            self.keyword_text.insert("1.0", str(keywords))
        self._update_recognition_summary()

    def _save_project_transcription_settings(self):
        keywords_text = self.keyword_text.get("1.0", "end-1c").strip()
        project_key = self._project_settings_key()
        self.loaded_project_key = project_key
        projects = dict(self.app.config_data.get("transcription_project_settings") or {})
        projects[project_key] = {
            "mode": self.transcript_mode_var.get(),
            "selected_model": self.transcript_model_var.get(),
            "vad_enabled": bool(self.vad_enabled_var.get()),
            "add_punctuation": bool(self.add_punctuation_var.get()),
            "merge_short_segments": bool(self.merge_segments_var.get()),
            "remove_fillers": bool(self.remove_fillers_var.get()),
            "lexicon": self.lexicon_var.get(),
            "keywords": keywords_text,
        }
        self.app.config_data["transcription_project_settings"] = projects
        self.app.config_data["whisper_model_paths"] = dict(self.model_paths)
        self.app.config_data.pop("asr_model_paths", None)
        for settings in projects.values():
            settings.pop("engine", None)
            settings.pop("recognition_engine", None)
        self.app.config_data["product_lexicons"] = dict(self.product_lexicons)
        self.app.save_all_config()

    def _recognition_setting_changed(self):
        self._update_recognition_summary()
        self._save_project_transcription_settings()

    def _update_recognition_summary(self):
        mode = self.transcript_mode_var.get()
        model = self.transcript_model_var.get()
        if model not in SUPPORTED_MODELS:
            model = "small"
            self.transcript_model_var.set(model)
        text = f"当前识别：faster-whisper / {model} / 中文 / CPU int8"
        path = Path(str(self.model_paths.get(model, "") or ""))
        if not str(self.model_paths.get(model, "") or ""):
            state = "未配置"
        elif not path.is_dir() or not (path / "model.bin").is_file() or not (path / "config.json").is_file():
            state = "目录失效"
        else:
            state = "已配置"
        recommendation = {
            MODE_SPEED: "base",
            MODE_BALANCED: "small",
            MODE_ACCURATE: "medium",
        }.get(mode, "small")
        note = ""
        if model != recommendation:
            if mode == MODE_SPEED and model == "small":
                note = " · 推荐base，small也可使用"
            elif mode == MODE_SPEED:
                note = " · 当前模型较慢，不符合速度优先目标"
            elif mode == MODE_ACCURATE:
                note = " · 当前可用，但准确率优先推荐medium"
            elif model == "medium":
                note = " · 当前可用，但识别速度较慢"
            else:
                note = " · 均衡模式推荐small"
        self.model_status_var.set(f"模型状态：{state}{note}")
        self.transcript_config_var.set(text)

    def toggle_transcript_settings(self):
        self.settings_expanded = not self.settings_expanded
        if self.settings_expanded:
            self.transcript_settings.pack(
                fill="x", padx=6, pady=(0, 7), before=self.transcript_views
            )
            self.settings_toggle_button.configure(text="识别设置 ▴")
        else:
            self.transcript_settings.pack_forget()
            self.settings_toggle_button.configure(text="识别设置 ▾")
        self._update_recognition_summary()

    def _refresh_lexicon_menu(self):
        self.lexicon_menu.configure(values=self._lexicon_values())

    def select_lexicon(self, name):
        if name == "不使用词库":
            return
        value = str(self.product_lexicons.get(name, ""))
        self.keyword_text.delete("1.0", "end")
        self.keyword_text.insert("1.0", value)
        self._save_project_transcription_settings()

    def new_lexicon(self):
        name = simpledialog.askstring("新建产品词库", "请输入词库名称：", parent=self)
        if not name:
            return
        name = name.strip()[:40]
        if not name:
            return
        if name in self.product_lexicons:
            messagebox.showwarning("名称已存在", "该产品词库已经存在。")
            return
        self.product_lexicons[name] = self.keyword_text.get("1.0", "end-1c").strip()
        self._refresh_lexicon_menu()
        self.lexicon_var.set(name)
        self._save_project_transcription_settings()

    def save_lexicon(self):
        name = self.lexicon_var.get()
        if name == "不使用词库":
            self.new_lexicon()
            return
        self.product_lexicons[name] = self.keyword_text.get("1.0", "end-1c").strip()
        self._save_project_transcription_settings()
        self.transcript_notice_var.set("产品词库已保存")

    def delete_lexicon(self):
        name = self.lexicon_var.get()
        if name == "不使用词库" or name not in self.product_lexicons:
            return
        if not messagebox.askyesno("删除产品词库", f"确定删除“{name}”吗？"):
            return
        self.product_lexicons.pop(name, None)
        self.lexicon_var.set("不使用词库")
        self._refresh_lexicon_menu()
        self._save_project_transcription_settings()

    def choose_whisper_model(self):
        model_name = self.transcript_model_var.get()
        value = filedialog.askdirectory(title=f"选择 faster-whisper {model_name} 本地模型目录")
        if not value:
            return
        folder = Path(value)
        if not (folder / "model.bin").is_file() or not (folder / "config.json").is_file():
            messagebox.showerror("模型目录无效", "模型目录无效或文件不完整，请重新选择。")
            return
        actual_model = detect_whisper_model_type(folder)
        if actual_model not in SUPPORTED_MODELS:
            messagebox.showerror(
                "无法判断模型类型",
                "无法从该目录判断是base、small还是medium模型，请检查config.json。",
            )
            return
        self.model_paths[actual_model] = value
        self.transcript_model_var.set(actual_model)
        self._save_project_transcription_settings()
        self.transcript_notice_var.set(f"已配置 {actual_model} 模型目录")
        self._update_recognition_summary()

    def show_model_management(self):
        rows = []
        for name in SUPPORTED_MODELS:
            value = str(self.model_paths.get(name, "") or "")
            path = Path(value)
            valid = bool(
                value
                and path.is_dir()
                and (path / "model.bin").is_file()
                and (path / "config.json").is_file()
            )
            rows.append(f"{name}：{'已配置' if valid else '未配置或目录失效'}\n{value or '—'}")
        messagebox.showinfo(
            "Whisper模型管理",
            "\n\n".join(rows) + "\n\n请在“使用模型”中选择类型，再点击“选择模型目录”更新。",
        )

    def show_whisper_install_help(self):
        messagebox.showinfo(
            "Whisper 本地识别安装说明",
            "1. 运行环境需要安装 faster-whisper。\n"
            "2. 请自行准备 CTranslate2 格式的 base、small 或 medium 模型目录。\n"
            "3. 模型目录至少应包含 model.bin 和 config.json。\n"
            "4. 回到此处选择对应模型目录。\n\n"
            "程序不会自动下载模型；模型不可用时会明确提示并停止识别。",
        )

    def _current_transcription_config(self):
        # 识别按钮点击后，界面当前值是唯一可信来源。
        keywords = parse_keywords(self.keyword_text.get("1.0", "end-1c"))
        config = TranscriptionConfig(
            mode=self.transcript_mode_var.get(),
            selected_model=self.transcript_model_var.get(),
            language=DEFAULT_LANGUAGE,
            model_paths=dict(self.model_paths),
            device="cpu",
            compute_type=DEFAULT_COMPUTE_TYPE,
            vad_enabled=bool(self.vad_enabled_var.get()),
            add_punctuation=bool(self.add_punctuation_var.get()),
            merge_short_segments=bool(self.merge_segments_var.get()),
            remove_fillers=bool(self.remove_fillers_var.get()),
            keywords=keywords,
        )
        self._save_project_transcription_settings()
        return config

    def _apply_item_transcription_settings(self, item: MaterialScanItem):
        """切换视频时恢复该视频自己的识别配置，避免多个视频之间串数据。"""
        if not item.transcript_config:
            if self.loaded_project_key != self._project_settings_key():
                self._load_project_transcription_settings()
            return
        settings = item.transcript_config
        self.transcript_mode_var.set(settings.get("mode", MODE_BALANCED))
        selected_model = settings.get("selected_model", item.transcript_model)
        self.transcript_model_var.set(
            selected_model if selected_model in SUPPORTED_MODELS else "small"
        )
        self.vad_enabled_var.set(bool(settings.get("vad_enabled", True)))
        self.add_punctuation_var.set(bool(settings.get("add_punctuation", True)))
        self.merge_segments_var.set(bool(settings.get("merge_short_segments", True)))
        self.remove_fillers_var.set(bool(settings.get("remove_fillers", False)))
        self.keyword_text.delete("1.0", "end")
        if item.transcript_keywords:
            self.keyword_text.insert("1.0", "\n".join(item.transcript_keywords))
        self._update_recognition_summary()

    def _build_bottom_status(self):
        # 状态与日志只占“素材列表 + 视频预览”的左侧 50%，
        # 不再横跨并挤占右侧操作设置区域。
        bottom = ctk.CTkFrame(
            self.workspace_body, fg_color=CARD, corner_radius=16, height=96
        )
        self.bottom_status_panel = bottom
        bottom.grid(
            row=1, column=0, columnspan=2, sticky="nsew",
            padx=(0, 6), pady=(10, 0),
        )
        bottom.grid_propagate(False)

        left = ctk.CTkFrame(bottom, fg_color="transparent", width=430)
        left.pack(side="left", fill="y", padx=14, pady=8)
        left.pack_propagate(False)
        left.grid_columnconfigure(0, weight=1)
        _label(left, textvariable=self.status_var, bold=True, anchor="w").grid(
            row=0, column=0, columnspan=3, sticky="ew"
        )
        self.scan_progress = ctk.CTkProgressBar(left, height=8)
        self.scan_progress.set(0)
        self.scan_progress.grid(row=1, column=0, sticky="ew", padx=(0, 10), pady=(5, 0))
        self.result_var = tk.StringVar(value="成功 0 · 失败 0")
        _label(left, textvariable=self.result_var, color=MUTED).grid(
            row=1, column=1, padx=(0, 8), pady=(5, 0)
        )
        _button(left, "取消当前任务", self.cancel_current_work, False, 104).grid(
            row=1, column=2, pady=(5, 0)
        )

        self.scan_log = ctk.CTkTextbox(
            bottom, height=72, corner_radius=12, fg_color=SOFT, border_width=0
        )
        self.scan_log.pack(side="left", fill="both", expand=True, padx=(0, 14), pady=8)
        self._log("素材扫描日志将在这里显示。")
        if self.migration_message:
            self._log(self.migration_message)

    @staticmethod
    def _key(path: Path):
        return normalize_media_path(path)

    def add_videos(self):
        paths = filedialog.askopenfilenames(
            title="添加视频",
            filetypes=[("视频文件", "*.mp4 *.mov *.mkv *.avi *.webm"), ("所有文件", "*.*")],
        )
        if paths:
            self.queue_paths([Path(path) for path in paths])

    def add_folder(self):
        folder = filedialog.askdirectory(title="添加视频文件夹")
        if folder:
            files, errors = collect_video_files([Path(folder)])
            self.queue_paths(files)
            for error in errors:
                self._log(error)

    def queue_paths(self, paths):
        duplicate = 0
        added = 0
        for raw in paths:
            path = Path(raw)
            if not path.is_file():
                continue
            key = self._key(path)
            if key in self.items:
                duplicate += 1
                continue
            item = MaterialScanItem(path=path.resolve(), key=key)
            self._load_chapter_directory_profile(item)
            self.items[key] = item
            self._submit_scan(item)
            added += 1
        if duplicate:
            self._log(f"{duplicate} 条视频已在列表中，已跳过重复导入。")
            self.status_var.set("该视频已在列表中")
        if added:
            self._log(f"已加入 {added} 条视频，正在后台读取基础信息。")
        self.render_list()

    def _submit_scan(self, item: MaterialScanItem):
        item.status = "等待扫描"
        item.processing_status = "正在读取"
        item.error = ""

        def job(runtime):
            runtime.update(0.15, "正在读取视频信息")
            try:
                metadata = probe_media(self.app.material_ffprobe(), item.path, runtime)
            except Exception as exc:
                self.scan_diagnostics[item.key] = str(exc)
                runtime.log(f"{item.path} 探测失败：{exc}")
                raise RuntimeError("无法读取视频，请检查文件是否损坏或格式是否受支持。") from exc
            if metadata.duration <= 0:
                raise RuntimeError("视频时长为 0，文件可能已损坏。")
            self.scan_results[item.key] = metadata
            runtime.update(0.95, "信息读取完成")
            return item.path

        item.task_id = self.task_queue.submit("素材扫描", f"读取 {item.path.name}", job, input_path=str(item.path))

    def render_list(self):
        for child in self.scan_list.winfo_children():
            child.destroy()
        keyword = self.search_var.get().strip().lower()
        filter_value = self.filter_var.get()
        shown = []
        for item in self.items.values():
            if keyword and keyword not in item.path.name.lower():
                continue
            if filter_value == "可用" and item.status != "可用":
                continue
            if filter_value == "失败" and item.status not in self.FAILURE_STATES:
                continue
            if filter_value in MATERIAL_TASK_STATUSES and item.processing_status != filter_value:
                continue
            shown.append(item)
        if not shown:
            _label(self.scan_list, "没有符合条件的素材任务", color=MUTED).pack(pady=36)
            return
        for item in shown:
            row = ctk.CTkFrame(
                self.scan_list,
                fg_color="#E8F2FF" if item.key == self.current_key else CARD,
                corner_radius=12,
            )
            row.pack(fill="x", pady=4)
            selected_var = tk.BooleanVar(value=item.key in self.selected_keys)
            check = ctk.CTkCheckBox(
                row, text="", width=24, variable=selected_var,
                command=lambda key=item.key, var=selected_var: self._toggle_selected(key, var.get()),
            )
            check.pack(side="left", padx=(8, 2))
            meta = item.metadata
            if meta:
                sub = f"{meta.duration:.1f}s · {meta.resolution} · {'有音频' if meta.has_audio else '无音频'}"
            else:
                sub = item.error or "等待读取视频信息"
            split_count = len(item.split_plan.segments) if item.split_plan else 0
            failure_reason = item.error or item.transcript_error or item.split_error
            failure_line = f"\n失败原因：{failure_reason}" if failure_reason else ""
            color = GREEN if item.status == "可用" else RED if item.status in self.FAILURE_STATES else MUTED
            button = ctk.CTkButton(
                row,
                text=(
                    f"▶  {item.path.name}\n{sub}\n"
                    f"{item.processing_status} · {item.transcript_status} · 拆片 {split_count} 段"
                    f"{failure_line}"
                ),
                command=lambda key=item.key: self.select_item(key),
                anchor="w", height=92 if failure_reason else 78, corner_radius=10,
                fg_color="transparent", hover_color="#EDF4FC", text_color=color if item.status != "可用" else TEXT,
                font=("Microsoft YaHei UI", 11, "bold"),
            )
            button.pack(side="left", fill="x", expand=True, padx=(0, 5), pady=4)

    def _toggle_selected(self, key, selected):
        if selected:
            self.selected_keys.add(key)
        else:
            self.selected_keys.discard(key)

    def select_item(self, key):
        if self.current_key and self.current_key != key:
            self._save_current_transcript()
            current_item = self.items.get(self.current_key)
            current_session = self.segmented_edit_sessions.get(self.current_key)
            if not current_session or not current_session.get("dirty"):
                self._save_chapter_directory_profile(current_item, flush=True)
        self.current_key = key
        item = self.items.get(key)
        if not item:
            return
        self._show_details(item)
        self._apply_item_transcription_settings(item)
        self._load_item_transcript(item)
        self.preview_stop_at = None
        self.render_split_views(item.split_plan.selected_segment_id if item.split_plan else None)
        self.render_list()
        if item.status == "可用":
            self._open_preview(item)

    def _show_details(self, item):
        meta = item.metadata
        values = {
            "文件名": item.path.name,
            "文件路径": str(item.path),
            "时长": f"{meta.duration:.2f} 秒" if meta else "—",
            "分辨率": meta.resolution if meta else "—",
            "帧率": f"{meta.fps:g} fps" if meta else "—",
            "文件大小": f"{meta.size / 1024 / 1024:.2f} MB" if meta else "—",
            "视频编码": meta.codec if meta else "—",
            "是否有音频": ("有音频" if meta.has_audio else "无音频") if meta else "—",
            "音频编码": (meta.audio_codec or "无") if meta else "—",
            "修改时间": datetime.fromtimestamp(meta.modified_time).strftime("%Y-%m-%d %H:%M:%S") if meta else "—",
            "当前状态": f"{item.status} / {item.processing_status}" + (f"：{item.error}" if item.error else ""),
        }
        for name, value in values.items():
            self.detail_vars[name].set(value)

    def _set_transcript_text(self, text: str):
        self.suppress_transcript_edit = True
        self.transcript_text.delete("1.0", "end")
        if text:
            self.transcript_text.insert("1.0", text)
        inner = getattr(self.transcript_text, "_textbox", self.transcript_text)
        inner.edit_modified(False)
        self.suppress_transcript_edit = False
        self.transcript_count_var.set(f"{len(text.strip())} 字")

    def _load_item_transcript(self, item: MaterialScanItem):
        visible_text = (
            item.transcript_user_edited
            or item.transcript_display
            or item.transcript_raw
        )
        self._set_transcript_text(visible_text)
        self._update_transcript_previews(item)
        if item.transcript_quality:
            detail = "；".join(item.transcript_quality_messages[:2])
            self.transcript_quality_var.set(
                f"质量状态：{item.transcript_quality} · 识别耗时：{item.transcript_elapsed:.1f}秒"
                + (f" · {detail}" if detail else "")
            )
        else:
            self.transcript_quality_var.set("质量状态：尚未识别")
        if item.transcript_status in {"等待提取", "正在提取"}:
            notice = "正在识别视频口播，请稍候……"
        elif item.transcript_error:
            notice = item.transcript_error
        elif visible_text:
            notice = f"{item.transcript_status} · 可直接编辑或一键复制"
        else:
            notice = "选中一条有声音的视频，点击“提取视频文案”"
        self.transcript_notice_var.set(notice)
        self._update_transcript_controls()

    def _save_current_transcript(self):
        item = self.items.get(self.current_key)
        if not item or not hasattr(self, "transcript_text"):
            return
        text = self.transcript_text.get("1.0", "end-1c").strip()
        if item.transcript_was_edited:
            item.transcript_user_edited = text

    def _on_transcript_modified(self, _event=None):
        inner = getattr(self.transcript_text, "_textbox", self.transcript_text)
        if not inner.edit_modified():
            return
        inner.edit_modified(False)
        text = self.transcript_text.get("1.0", "end-1c")
        self.transcript_count_var.set(f"{len(text.strip())} 字")
        if self.suppress_transcript_edit:
            return
        item = self.items.get(self.current_key)
        if item:
            if text.strip() == (
                item.transcript_user_edited
                or item.transcript_display
                or item.transcript_raw
            ).strip():
                self._update_transcript_controls()
                return
            if item.transcript_status not in {"等待提取", "正在提取"}:
                item.transcript_user_edited = text.strip()
                item.transcript_was_edited = True
                item.transcript_status = "文案已编辑"
                item.transcript_updated_at = datetime.now().isoformat(timespec="seconds")
            self.transcript_notice_var.set("文案已编辑 · 切换视频或页面不会丢失")
            self.render_list()
        self._update_transcript_controls()

    def _update_transcript_controls(self):
        if not hasattr(self, "extract_button"):
            return
        item = self.items.get(self.current_key)
        running = bool(item and item.transcript_status in {"等待提取", "正在提取"})
        has_text = bool(self.transcript_text.get("1.0", "end-1c").strip())
        item_has_text = bool(item and (
            item.transcript_user_edited or item.transcript_display or item.transcript_raw
        ))
        self.extract_button.configure(
            state="disabled" if not item or running or item_has_text else "normal",
            text="正在提取…" if running else "提取视频文案",
        )
        self.reextract_button.configure(
            state="normal" if item_has_text and not running else "disabled"
        )
        self.copy_button.configure(state="normal" if has_text else "disabled")
        self.clear_transcript_button.configure(state="normal" if item and has_text and not running else "disabled")

    def open_transcript_and_extract(self):
        self.info_tabs.set("识别文案")
        item = self.items.get(self.current_key)
        if item and not (item.transcript_user_edited or item.transcript_display or item.transcript_raw):
            self.extract_transcript()

    def extract_transcript(self, force=False):
        item = self.items.get(self.current_key)
        if not item:
            self.transcript_notice_var.set("请先选择一条视频")
            return
        if item.transcript_status in {"等待提取", "正在提取"}:
            return
        if not item.path.exists():
            self.transcript_notice_var.set("视频文件已丢失，无法提取文案")
            return
        if not item.metadata or item.status != "可用":
            self.transcript_notice_var.set("视频信息尚未读取完成，请稍候")
            return
        if not item.metadata.has_audio:
            item.transcript_error = "该视频没有可识别的音频轨道"
            self.transcript_notice_var.set(item.transcript_error)
            self.status_var.set(item.transcript_error)
            self._log(f"{item.path.name}：无音频轨道，未启动识别任务。")
            return
        if force and item.transcript_was_edited:
            if not messagebox.askyesno("重新提取文案", "重新提取会替换当前编辑内容，是否继续？"):
                return
        temp_audio = Path(tempfile.gettempdir()) / f"material_transcript_{abs(hash(item.key))}.wav"
        config = self._current_transcription_config()
        item.transcript_config = asdict(config)
        item.transcript_engine = "faster-whisper"
        item.transcript_model = config.model_name
        item.transcript_language = config.language
        item.transcript_keywords = list(config.keywords)
        item.transcript_status = "等待提取"
        item.transcript_error = ""
        self.transcript_notice_var.set("正在识别视频口播，请稍候……")
        self.transcript_started_at = time.monotonic()

        def job(runtime):
            with self.transcription_lock:
                runtime.check_cancelled()
                try:
                    runtime.log(
                        "实际识别引擎：faster-whisper；"
                        f"识别模式：{config.mode}；"
                        f"实际模型：{config.model_name}；"
                        f"模型路径：{config.model_path or '未配置'}；"
                        "语言：zh；"
                        f"设备：{config.device.upper()}；"
                        f"计算精度：{config.compute_type}；"
                        f"是否开启VAD：{'是' if config.vad_enabled else '否'}；"
                        f"产品关键词数量：{len(config.keywords)}"
                    )
                    service = TranscriptionService(
                        self.app.material_ffmpeg(),
                        self.app.material_ffprobe(),
                        config,
                    )
                    result = service.transcribe_video(
                        item.path,
                        temp_audio,
                        float(item.metadata.duration),
                        runtime,
                    )
                    self.transcript_results[item.key] = result
                    return item.path
                finally:
                    try:
                        temp_audio.unlink(missing_ok=True)
                    except Exception:
                        pass

        item.transcript_task_id = self.task_queue.submit(
            "文案提取",
            f"提取 {item.path.name} 的视频文案",
            job,
            input_path=str(item.path),
        )
        item.processing_status = "正在识别文案"
        self.active_transcript_task_id = item.transcript_task_id
        self._update_transcript_controls()
        self.render_list()

    def reextract_transcript(self):
        self.extract_transcript(force=True)

    def clear_current_transcript(self):
        item = self.items.get(self.current_key)
        if not item or not (
            item.transcript_user_edited or item.transcript_display or item.transcript_raw
        ):
            self.transcript_notice_var.set("当前视频没有可清空的文案")
            return
        if not messagebox.askyesno("清空文案", "确定清空当前视频的文案吗？"):
            return
        item.transcript_display = ""
        item.transcript_raw = ""
        item.transcript_segments = []
        item.transcript_user_edited = ""
        item.transcript_was_edited = False
        item.transcript_quality = ""
        item.transcript_quality_messages = []
        item.audio_diagnostics = {}
        item.transcript_status = "文案未提取"
        item.transcript_updated_at = datetime.now().isoformat(timespec="seconds")
        item.transcript_error = ""
        self._set_transcript_text("")
        self._update_transcript_previews(item)
        self.transcript_notice_var.set("选中一条有声音的视频，点击“提取视频文案”")
        self._update_transcript_controls()
        self.render_list()

    def copy_transcript(self):
        text = self.transcript_text.get("1.0", "end-1c").strip()
        if not text:
            self._show_transcript_notice("暂无可复制的文案")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()
        self._show_transcript_notice("文案已复制")

    def _show_transcript_notice(self, text: str):
        self.transcript_notice_var.set(text)
        item_key = self.current_key

        def restore():
            if item_key != self.current_key:
                return
            item = self.items.get(item_key)
            if item:
                self.transcript_notice_var.set(
                    f"{item.transcript_status} · 可直接编辑或一键复制"
                    if item.transcript_display
                    else "选中一条有声音的视频，点击“提取视频文案”"
                )

        self.after(2000, restore)

    def _open_preview(self, item):
        try:
            source_width, source_height = item.metadata.preview_size
            self.preview_player.open(item.path, source_width, source_height)
            self.timeline.configure(to=max(0.1, item.metadata.duration))
            self.timeline.set(0)
            self.current_time_var.set(f"00:00 / {self._clock(item.metadata.duration)}")
            self.set_volume(self.volume_slider.get())
            self.video_canvas.delete("placeholder")
        except Exception as exc:
            self._log(f"{item.path.name} 内嵌预览不可用：{exc}")
            self.video_canvas.delete("placeholder")
            self.video_canvas.create_text(
                max(150, self.video_canvas.winfo_width() // 2),
                max(100, self.video_canvas.winfo_height() // 2),
                text=f"{item.path.name}\n内嵌预览不可用，可点击“播放视频”使用系统播放器。",
                fill="#D5D5DA", justify="center", tags="placeholder",
            )

    def play_video(self):
        item = self.items.get(self.current_key)
        if not item or item.status != "可用":
            return
        self.preview_stop_at = None
        if self.preview_player.opened:
            try:
                self.preview_player.play()
            except Exception as exc:
                self._log(f"播放失败：{exc}")
        else:
            try:
                os.startfile(str(item.path))
            except Exception as exc:
                messagebox.showwarning("无法播放", str(exc))

    def pause_video(self):
        try:
            self.preview_player.pause()
        except Exception as exc:
            self._log(f"暂停失败：{exc}")

    def seek_video(self, value):
        if self.preview_dragging:
            item = self.items.get(self.current_key)
            total = item.metadata.duration if item and item.metadata else 0
            self.current_time_var.set(f"{self._clock(float(value))} / {self._clock(total)}")

    def _finish_seek(self, _event):
        self.preview_dragging = False
        self.preview_stop_at = None
        try:
            self.preview_player.seek(float(self.timeline.get()))
        except Exception as exc:
            self._log(f"跳转失败：{exc}")

    def set_volume(self, value):
        try:
            self.preview_player.volume(float(value))
        except Exception as exc:
            self._log(f"音量设置失败：{exc}")

    def _preview_resized(self, _event):
        if self.preview_resize_after_id:
            try:
                self.after_cancel(self.preview_resize_after_id)
            except Exception:
                pass
        self.preview_resize_after_id = self.after(90, self._apply_preview_resize)

    def _apply_preview_resize(self):
        self.preview_resize_after_id = None
        if self.preview_player:
            self.preview_player.resize()

    @staticmethod
    def _clock(seconds):
        seconds = max(0, round(float(seconds or 0)))
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    def delete_selected(self):
        keys = set(self.selected_keys)
        if not keys and self.current_key:
            keys.add(self.current_key)
        self._delete_keys(keys)

    def delete_current(self):
        self._delete_keys({self.current_key} if self.current_key else set())

    def _delete_keys(self, keys):
        self._save_current_transcript()
        for key in keys:
            item = self.items.pop(key, None)
            self.segmented_edit_sessions.pop(key, None)
            if item and item.task_id:
                self.task_queue.cancel(item.task_id)
            if item and item.transcript_task_id:
                self.task_queue.cancel(item.transcript_task_id)
        if self.current_key in keys:
            self.preview_player.close()
            self.preview_stop_at = None
            self.current_key = ""
            for variable in self.detail_vars.values():
                variable.set("—")
            self._set_transcript_text("")
            self._update_transcript_previews(None)
            self.transcript_notice_var.set("选中一条有声音的视频，点击“提取视频文案”")
            self._update_transcript_controls()
            self.render_split_views()
        self.selected_keys.difference_update(keys)
        self._log(f"已从列表移除 {len(keys)} 条任务，硬盘原文件未作任何修改。")
        self.render_list()

    def clear_all(self):
        if not self.items:
            return
        self._delete_keys(set(self.items))

    def retry_failed(self):
        for item in self.items.values():
            if item.status in self.FAILURE_STATES and item.path.exists():
                self._submit_scan(item)
        self.render_list()

    def retry_current(self):
        item = self.items.get(self.current_key)
        if item and item.path.exists():
            self._submit_scan(item)
            self.render_list()

    def open_selected_folder(self):
        item = self.items.get(self.current_key)
        if not item:
            return
        if not item.path.exists():
            item.status = "文件已丢失"
            self.render_list()
            return
        subprocess.Popen(
            ["explorer.exe", "/select,", str(item.path)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def cancel_scans(self):
        cancelled = 0
        for item in self.items.values():
            if item.status in {"等待扫描", "正在读取"} and item.task_id:
                cancelled += int(self.task_queue.cancel(item.task_id))
        self._log(f"已请求取消 {cancelled} 条未完成扫描。")

    def cancel_current_work(self):
        item = self.items.get(self.current_key)
        if item and item.transcript_status in {"等待提取", "正在提取"} and item.transcript_task_id:
            self.task_queue.cancel(item.transcript_task_id)
            self.transcript_notice_var.set("正在取消文案提取…")
            return
        self.cancel_scans()

    def _poll_scans(self):
        if not self.winfo_exists():
            return
        self._poll_chapter_directory_events()
        while not self.task_queue.events.empty():
            event, task_id, message = self.task_queue.events.get_nowait()
            record = self.task_queue.records.get(task_id)
            if event == "log" and record and record.kind in {"素材扫描", "文案提取"}:
                self._log(message)
        total = len(self.items)
        complete = failed = active = 0
        current = ""
        for item in self.items.values():
            if not item.path.exists():
                item.status = "文件已丢失"
                item.error = "原视频已被移动或删除"
                item.processing_status = "处理失败"
            record = self.task_queue.records.get(item.task_id)
            if record:
                mapping = {"等待中": "等待扫描", "处理中": "正在读取", "已取消": "已取消", "失败": "读取失败"}
                if record.status == "已完成" and item.key in self.scan_results:
                    item.metadata = self.scan_results[item.key]
                    item.status = "可用"
                    item.error = ""
                    if item.processing_status == "正在读取":
                        item.processing_status = "待处理"
                elif record.status in mapping and item.status != "文件已丢失":
                    item.status = mapping[record.status]
                    item.error = record.message if record.status == "失败" else ""
                    if record.status in {"等待中", "处理中"}:
                        item.processing_status = "正在读取"
                    elif record.status == "失败":
                        item.processing_status = "处理失败"
                if record.status in {"等待中", "处理中"}:
                    active += 1
                    current = f"{item.path.name} · {record.message or item.status}"
            transcript_record = self.task_queue.records.get(item.transcript_task_id)
            if transcript_record:
                if transcript_record.status == "已完成" and item.key in self.transcript_results:
                    result = self.transcript_results.pop(item.key)
                    if item.transcript_status not in {"文案已提取", "文案已提取，但准确率可能较低"}:
                        item.transcript_engine = result.engine
                        item.transcript_model = result.model
                        item.transcript_language = result.language
                        item.transcript_keywords = list(result.keywords)
                        item.transcript_raw = result.raw_text
                        item.transcript_segments = list(result.segments)
                        item.transcript_display = result.display_text
                        item.transcript_user_edited = ""
                        item.transcript_was_edited = False
                        item.transcript_quality = result.quality
                        item.transcript_quality_messages = list(result.quality_messages)
                        item.audio_diagnostics = asdict(result.audio_diagnostics)
                        item.transcript_prompt = result.prompt
                        item.transcript_elapsed = result.elapsed_seconds
                        item.transcript_status = (
                            "文案已提取"
                            if result.quality == "正常"
                            else "文案已提取，但准确率可能较低"
                        )
                        item.transcript_updated_at = datetime.now().isoformat(timespec="seconds")
                        item.transcript_error = ""
                        if not item.split_plan or not item.split_plan.segments:
                            item.processing_status = "待处理"
                        if item.key == self.current_key:
                            self._load_item_transcript(item)
                        self._log(
                            f"{item.path.name}：{item.transcript_status}；"
                            f"{result.engine}/{result.model}；耗时 {result.elapsed_seconds:.1f} 秒。"
                        )
                elif transcript_record.status == "处理中":
                    item.transcript_status = "正在提取"
                    item.processing_status = "正在识别文案"
                elif transcript_record.status == "等待中":
                    item.transcript_status = "等待提取"
                    item.processing_status = "正在识别文案"
                elif transcript_record.status == "失败" and item.transcript_status != "提取失败":
                    item.transcript_status = "提取失败"
                    item.transcript_error = transcript_record.message
                    item.processing_status = "处理失败"
                    if item.key == self.current_key:
                        self.transcript_notice_var.set(f"提取失败：{transcript_record.message}")
                        self.transcript_quality_var.set("质量状态：识别失败")
                        if (
                            "模型" in transcript_record.message
                            or "faster-whisper" in transcript_record.message
                        ) and not self.settings_expanded:
                            self.toggle_transcript_settings()
                        self._update_transcript_controls()
                elif transcript_record.status == "已取消" and item.transcript_status != "已取消":
                    item.transcript_status = "已取消"
                    item.transcript_error = "文案提取已取消"
                    item.processing_status = "待处理"
                    if item.key == self.current_key:
                        self.transcript_notice_var.set(item.transcript_error)
                        self._update_transcript_controls()
            if item.status == "可用":
                complete += 1
            elif item.status in self.FAILURE_STATES:
                failed += 1
        signature = tuple(
            (
                key, item.status, item.error, bool(item.metadata),
                item.transcript_status, item.transcript_error, item.transcript_was_edited,
                item.processing_status, item.split_error,
                len(item.split_plan.segments) if item.split_plan else 0,
            )
            for key, item in self.items.items()
        )
        if signature != self.last_signature:
            self.last_signature = signature
            self.render_list()
            if self.current_key in self.items:
                self._show_details(self.items[self.current_key])
        self.stats_var.set(f"共 {total} 条 · 可用 {complete} 条 · 失败 {failed} 条")
        transcript_item = next(
            (
                item for item in self.items.values()
                if item.transcript_status in {"等待提取", "正在提取"}
                and self.task_queue.records.get(item.transcript_task_id)
            ),
            None,
        )
        if transcript_item:
            task = self.task_queue.records[transcript_item.transcript_task_id]
            elapsed = max(0, round(time.monotonic() - self.transcript_started_at))
            self.status_var.set(
                f"当前任务：提取视频文案 · 视频：{transcript_item.path.name} · 当前阶段：{task.message or transcript_item.transcript_status}"
            )
            self.result_var.set(f"进度 {round(task.progress * 100)}% · 已耗时 {elapsed} 秒")
            self.scan_progress.set(task.progress)
        else:
            self.result_var.set(f"成功 {complete} · 失败 {failed}")
            done = complete + failed
            self.scan_progress.set(done / max(1, total))
            self.status_var.set(f"正在处理：{current}" if active else ("扫描完成" if total else "等待导入视频"))
        if self.preview_player and self.preview_player.opened and not self.preview_dragging:
            position = self.preview_player.position()
            item = self.items.get(self.current_key)
            total_duration = item.metadata.duration if item and item.metadata else 0
            self.timeline.set(min(position, total_duration))
            self.current_time_var.set(f"{self._clock(position)} / {self._clock(total_duration)}")
            self.split_playhead_var.set(f"播放位置 {self._clock(position)}")
            self.segment_playhead_progress.set(min(1.0, position / max(0.01, total_duration)))
            self._sync_segment_for_position(position)
            if self.preview_stop_at is not None and position >= self.preview_stop_at - 0.03:
                try:
                    self.preview_player.pause()
                except Exception as exc:
                    self._log(f"片段预览自动暂停失败：{exc}")
                finally:
                    self.preview_stop_at = None
        self.after(220, self._poll_scans)

    def _log(self, text):
        if hasattr(self, "scan_log"):
            stamp = datetime.now().strftime("%H:%M:%S")
            self.scan_log.insert("end", f"[{stamp}] {text}\n")
            self.scan_log.see("end")

    def shutdown(self):
        self._save_current_transcript()
        self._sync_visible_segment_text_widgets()
        for item in self.items.values():
            session = self.segmented_edit_sessions.get(item.key)
            if not session or not session.get("dirty"):
                self._save_chapter_directory_profile(item, flush=False)
        if self.items:
            self.app.save_all_config()
        if hasattr(self, "keyword_text"):
            self._save_project_transcription_settings()
        if hasattr(self, "split_naming_var"):
            self.save_split_export_settings()
        self.cancel_scans()
        for item in self.items.values():
            if item.transcript_task_id:
                self.task_queue.cancel(item.transcript_task_id)
        if self.preview_player:
            self.preview_player.close()


class TaskHistoryPage(ctk.CTkFrame):
    def __init__(self, parent, task_queue):
        super().__init__(parent, fg_color=BG, corner_radius=0)
        self.task_queue = task_queue
        self.status_filter = tk.StringVar(value="全部")
        self.keyword = tk.StringVar(value="")
        self._build()
        self.after(600, self.refresh)

    def _build(self):
        top = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        top.pack(fill="x", padx=28, pady=(24, 12))
        _label(top, "任务记录", 28, True).pack(side="left")
        ctk.CTkOptionMenu(top, values=["全部", "等待中", "处理中", "已完成", "失败", "已取消"], variable=self.status_filter, command=lambda _x: self.refresh(), width=110).pack(side="right")
        ctk.CTkEntry(top, textvariable=self.keyword, placeholder_text="搜索任务、输入或输出", width=260, border_width=0).pack(side="right", padx=10)
        _button(top, "搜索", self.refresh, True, 70).pack(side="right")
        self.list_frame = ctk.CTkScrollableFrame(self, fg_color=CARD, corner_radius=20)
        self.list_frame.pack(fill="both", expand=True, padx=28, pady=(0, 24))

    def refresh(self):
        if not self.winfo_exists():
            return
        for child in self.list_frame.winfo_children():
            child.destroy()
        rows = self.task_queue.list_records(self.status_filter.get(), self.keyword.get())
        for item in rows:
            row = ctk.CTkFrame(self.list_frame, fg_color=SOFT, corner_radius=12)
            row.pack(fill="x", pady=5, padx=4)
            color = GREEN if item.status == "已完成" else RED if item.status == "失败" else MUTED
            _label(row, item.status, bold=True, color=color, width=70).pack(side="left", padx=12, pady=12)
            _label(row, f"{item.title}\n{item.message}", justify="left", anchor="w", wraplength=600).pack(side="left", fill="x", expand=True)
            _label(row, item.updated_at.replace("T", " "), color=MUTED).pack(side="right", padx=14)
        self.after(1200, self.refresh)


class GlobalSettingsPage(ctk.CTkFrame):
    def __init__(self, parent, app):
        super().__init__(parent, fg_color=BG, corner_radius=0)
        self.app = app
        self.ffmpeg_var = tk.StringVar(value=app.config_data.get("ffmpeg_path", ""))
        self.output_var = tk.StringVar(value=app.config_data.get("material_output_dir", str(Path(__file__).with_name("material_outputs"))))
        self.model_var = tk.StringVar(value=app.config_data.get("asr_model_path", ""))
        self.workers_var = tk.IntVar(value=int(app.config_data.get("material_workers", 1)))
        self._build()

    def _build(self):
        _label(self, "全局设置", 28, True).pack(anchor="w", padx=28, pady=(24, 14))
        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=20)
        card.pack(fill="x", padx=28)
        fields = [
            ("FFmpeg 可执行文件", self.ffmpeg_var, self.pick_ffmpeg),
            ("素材处理输出目录", self.output_var, self.pick_output),
            ("faster-whisper 本地模型目录", self.model_var, self.pick_model),
        ]
        for index, (name, variable, command) in enumerate(fields):
            _label(card, name, bold=True).grid(row=index, column=0, sticky="w", padx=20, pady=14)
            ctk.CTkEntry(card, textvariable=variable, height=38, border_width=0, fg_color=SOFT).grid(row=index, column=1, sticky="ew", padx=10, pady=10)
            _button(card, "选择", command, False, 70).grid(row=index, column=2, padx=20)
        _label(card, "并发任务数（重启后生效）", bold=True).grid(row=3, column=0, sticky="w", padx=20, pady=14)
        ctk.CTkOptionMenu(card, values=["1", "2", "3", "4"], variable=self.workers_var, width=90).grid(row=3, column=1, sticky="w", padx=10)
        card.grid_columnconfigure(1, weight=1)
        _button(self, "保存设置", self.save, True, 120).pack(anchor="e", padx=28, pady=16)
        note = (
            "语音识别完全在本地运行，不使用云端 API。模型未安装时会明确提示；"
            "可先继续使用导入、区域框选、视频处理和手动文案导出功能。"
        )
        _label(self, note, color=MUTED, wraplength=900, justify="left").pack(anchor="w", padx=30)

    def pick_ffmpeg(self):
        path = filedialog.askopenfilename(title="选择 ffmpeg.exe", filetypes=[("FFmpeg", "ffmpeg.exe"), ("所有文件", "*.*")])
        if path:
            self.ffmpeg_var.set(path)

    def pick_output(self):
        path = filedialog.askdirectory(title="选择素材处理输出目录")
        if path:
            self.output_var.set(path)

    def pick_model(self):
        path = filedialog.askdirectory(title="选择 faster-whisper 本地模型目录")
        if path:
            self.model_var.set(path)

    def save(self):
        self.app.config_data.update({
            "ffmpeg_path": self.ffmpeg_var.get().strip(),
            "material_output_dir": self.output_var.get().strip(),
            "asr_model_path": self.model_var.get().strip(),
            "material_workers": int(self.workers_var.get()),
        })
        self.app.save_all_config()
        messagebox.showinfo("设置已保存", "全局设置已保存。并发任务数将在下次启动时生效。")
