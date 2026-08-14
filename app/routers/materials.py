from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.dependencies import services
from app.path_service import PathAccessError


router = APIRouter(prefix="/api/materials", tags=["materials"])


def _user(request: Request):
    state = services(request)
    return state, state.auth.require_user(request)


def _csrf(request: Request):
    state, user = _user(request)
    state.auth.verify_csrf(request, user)
    return state, user


def _manager(state):
    manager = getattr(state, "material_jobs", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="素材处理服务尚未启动。")
    return manager


def _owned_item(state, user: dict, item_id: str):
    try:
        return state.material_jobs.service.get_material(int(user["id"]), item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="素材不存在。") from exc


class ImportRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=200)


class TranscriptRequest(BaseModel):
    mode: str = "均衡模式"
    selected_model: str = "small"
    vad_enabled: bool = True
    add_punctuation: bool = True
    merge_short_segments: bool = True
    remove_fillers: bool = False
    keywords: list[str] = Field(default_factory=list, max_length=30)
    force: bool = False


class TextRequest(BaseModel):
    text: str = Field(default="", max_length=2_000_000)


class SegmentsRequest(BaseModel):
    segments: list[dict[str, Any]] = Field(default_factory=list, max_length=1000)


class SplitGenerateRequest(BaseModel):
    mock_segment_count: int = Field(default=3, ge=1, le=8)


class SplitActionRequest(BaseModel):
    action: str
    segment_id: int | None = None
    direction: int = 0
    start_time: float | None = None
    end_time: float | None = None
    split_time: float | None = None


class ChapterRequest(BaseModel):
    state: dict[str, Any]
    confirm: bool = False


class SettingsRequest(BaseModel):
    settings: dict[str, Any]


@router.get("")
def list_materials(request: Request, status: str = "", keyword: str = ""):
    state, user = _user(request)
    return {"items": _manager(state).service.list_materials(int(user["id"]), status=status, keyword=keyword)}


@router.post("/import")
def import_materials(payload: ImportRequest, request: Request):
    state, user = _csrf(request)
    try:
        paths = [state.paths.validate(path, directory=False) for path in payload.paths]
        job_id = _manager(state).submit_scan(int(user["id"]), paths)
        return {"ok": True, "task_id": job_id}
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (PathAccessError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("")
def clear_materials(request: Request):
    state, user = _csrf(request)
    try:
        items = _manager(state).service.list_materials(int(user["id"]), limit=1000)
        deleted = 0
        for item in items:
            try:
                deleted += int(_manager(state).service.delete_material(int(user["id"]), item["id"]))
            except RuntimeError:
                continue
        return {"ok": True, "deleted": deleted, "message": f"已移除 {deleted} 条；硬盘原文件未删除。"}
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks")
def material_tasks(request: Request, status: str = "", keyword: str = ""):
    state, user = _user(request)
    jobs = _manager(state).list_jobs(int(user["id"]), status=status)
    if keyword:
        key = keyword.casefold()
        jobs = [row for row in jobs if key in f"{row.get('title','')} {row.get('input_path','')} {row.get('output_path','')}".casefold()]
    return {"items": jobs, "tasks": jobs}


@router.get("/settings")
def get_settings(request: Request):
    state, user = _user(request)
    return _manager(state).service.user_settings(int(user["id"]))


@router.put("/settings")
def save_settings(payload: SettingsRequest, request: Request):
    state, user = _csrf(request)
    try:
        settings = dict(payload.settings)
        for key in ("model_paths", "whisper_model_paths"):
            for path in dict(settings.get(key) or {}).values():
                if path:
                    state.paths.validate(path)
        split_output = str((settings.get("split_export_settings") or {}).get("output_directory") or "")
        if split_output:
            state.paths.validate(split_output, must_exist=False)
        return _manager(state).service.save_user_settings(int(user["id"]), settings)
    except (PathAccessError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/log", response_class=PlainTextResponse)
def task_log(task_id: str, request: Request):
    state, user = _user(request)
    return _manager(state).read_log(int(user["id"]), task_id)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, request: Request):
    state, user = _csrf(request)
    if not _manager(state).cancel(task_id, user):
        raise HTTPException(status_code=409, detail="任务已经结束，或当前无法取消。")
    return {"ok": True}


@router.get("/{item_id}")
def get_material(item_id: str, request: Request):
    state, user = _user(request)
    return _owned_item(state, user, item_id)


@router.delete("/{item_id}")
def delete_material(item_id: str, request: Request):
    state, user = _csrf(request)
    try:
        if not _manager(state).service.delete_material(int(user["id"]), item_id):
            raise HTTPException(status_code=404, detail="素材不存在。")
        return {"ok": True, "message": "已从列表移除，硬盘原文件没有删除。"}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{item_id}/retry")
def retry_material(item_id: str, request: Request):
    state, user = _csrf(request)
    item = _owned_item(state, user, item_id)
    try:
        job_id = _manager(state).submit_scan(int(user["id"]), [item["source_path"]])
        return {"ok": True, "task_id": job_id, "message": "已重新提交读取任务。"}
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{item_id}/media")
def stream_material(item_id: str, request: Request):
    state, user = _user(request)
    item = _owned_item(state, user, item_id)
    path = state.paths.validate(item["source_path"], directory=False)
    size = path.stat().st_size
    range_header = request.headers.get("range", "")
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if not range_header.startswith("bytes="):
        return FileResponse(path, filename=path.name, media_type=media_type)
    try:
        raw = range_header[6:].split(",", 1)[0]
        start_text, end_text = raw.split("-", 1)
        start = int(start_text) if start_text else max(0, size - int(end_text))
        end = min(size - 1, int(end_text)) if end_text else size - 1
        if start < 0 or end < start or start >= size:
            raise ValueError
    except Exception as exc:
        raise HTTPException(status_code=416, detail="无效的视频读取范围。") from exc
    length = end - start + 1
    with path.open("rb") as stream:
        stream.seek(start)
        content = stream.read(length)
    return Response(
        content,
        status_code=206,
        media_type=media_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(length),
        },
    )


@router.post("/{item_id}/transcribe")
def transcribe(item_id: str, payload: TranscriptRequest, request: Request):
    state, user = _csrf(request)
    config = payload.model_dump()
    saved = _manager(state).service.user_settings(int(user["id"]))
    config["model_paths"] = dict(saved.get("whisper_model_paths") or saved.get("model_paths") or {})
    try:
        job_id = _manager(state).submit_transcription(int(user["id"]), item_id, config)
        return {"ok": True, "task_id": job_id, "message": "文案提取已在主机后台开始。"}
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (LookupError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/{item_id}/transcript")
def save_transcript(item_id: str, payload: TextRequest, request: Request):
    state, user = _csrf(request)
    _manager(state).service.save_transcript_edit(int(user["id"]), item_id, payload.text)
    return _manager(state).service.get_material(int(user["id"]), item_id)


@router.delete("/{item_id}/transcript")
def clear_transcript(item_id: str, request: Request):
    state, user = _csrf(request)
    _manager(state).service.clear_transcript(int(user["id"]), item_id)
    return _manager(state).service.get_material(int(user["id"]), item_id)


@router.put("/{item_id}/segments")
def save_segments(item_id: str, payload: SegmentsRequest, request: Request):
    state, user = _csrf(request)
    try:
        return _manager(state).service.save_text_segments(int(user["id"]), item_id, payload.segments)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{item_id}/split-plan")
def generate_split(item_id: str, payload: SplitGenerateRequest, request: Request):
    state, user = _csrf(request)
    try:
        return _manager(state).service.generate_split_plan(int(user["id"]), item_id, payload.model_dump())
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/{item_id}/split-plan")
def edit_split(item_id: str, payload: SplitActionRequest, request: Request):
    state, user = _csrf(request)
    try:
        values = payload.model_dump(exclude_none=True)
        return _manager(state).service.apply_split_action(int(user["id"]), item_id, payload.action, values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{item_id}/chapter-directories")
def chapter_directories(item_id: str, payload: ChapterRequest, request: Request):
    state, user = _csrf(request)
    try:
        state.paths.validate(str(payload.state.get("base_directory") or ""), must_exist=False)
        if not payload.confirm:
            return _manager(state).service.preview_chapter_directories(int(user["id"]), item_id, payload.state)
        task_id = _manager(state).submit_chapter_directory_creation(int(user["id"]), item_id, payload.state)
        return {"ok": True, "task_id": task_id}
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (PathAccessError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
