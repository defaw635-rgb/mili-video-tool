from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app.copywriting_ai import AIProviderError
from app.path_service import PathAccessError
from app.copywriting_service import CopywritingNotFoundError
from app.copywriting_tts import TTSProviderError
from app.dependencies import services


router = APIRouter(prefix="/api/copywriting", tags=["copywriting"])


class ProjectCreate(BaseModel):
    title: str = Field(default="", max_length=120)
    original_text: str = Field(default="", max_length=2_000_000)


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    current_step: int | None = Field(default=None, ge=1, le=5)
    status: str | None = Field(default=None, max_length=30)
    settings: dict[str, Any] | None = None


class SegmentItem(BaseModel):
    id: str = ""
    name: str = Field(default="", max_length=80)
    original_text: str = Field(default="", max_length=100_000)


class SegmentsUpdate(BaseModel):
    segments: list[SegmentItem] = Field(min_length=1, max_length=500)


class VersionCellUpdate(BaseModel):
    text: str = Field(default="", max_length=100_000)


class RewriteRequest(BaseModel):
    version_ids: list[str] = Field(min_length=1, max_length=5)
    segment_ids: list[str] = Field(default_factory=list, max_length=500)
    style: str = Field(default="生活化、亲切自然", max_length=100)
    audience: str = Field(default="普通消费者", max_length=100)
    length_mode: str = Field(default="接近原文（±20%）", max_length=50)


class VoiceRequest(BaseModel):
    version_ids: list[str] = Field(min_length=1, max_length=5)
    segment_ids: list[str] = Field(default_factory=list, max_length=500)
    targets: list[str] = Field(default_factory=list, max_length=500)
    voice_id: str = Field(min_length=1, max_length=100)
    speed: float = Field(default=1, ge=0.5, le=2)
    style: str | None = None
    gap_ms: int | None = Field(default=None, ge=0, le=2000)
    custom_instruct: str | None = Field(default=None, max_length=300)
    output_path: str = Field(default="", max_length=2000)
    resume: bool = True


class PreviewRequest(BaseModel):
    text: str = Field(default="", max_length=500)
    voice_id: str = Field(min_length=1, max_length=100)
    speed: float = Field(default=1, ge=0.5, le=2)


class SyncRequest(BaseModel):
    version_ids: list[str] = Field(min_length=1, max_length=5)
    source_project_path: str = Field(default="", max_length=2000)


def _user(request: Request):
    state = services(request)
    return state, state.auth.require_user(request)


def _mutating(request: Request):
    state, user = _user(request)
    state.auth.verify_csrf(request, user)
    return state, user


def _fail(exc: Exception):
    if isinstance(exc, CopywritingNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, RuntimeError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects")
def list_projects(request: Request):
    state, user = _user(request)
    return {"projects": state.copywriting.list_projects(int(user["id"]))}


@router.post("/projects")
def create_project(payload: ProjectCreate, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.create_project(int(user["id"]), payload.title, payload.original_text)
    except (ValueError, RuntimeError) as exc:
        _fail(exc)


@router.post("/projects/{project_id}/duplicate")
def duplicate_project(project_id: str, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.duplicate_project(int(user["id"]), project_id)
    except (CopywritingNotFoundError, ValueError, RuntimeError) as exc:
        _fail(exc)


@router.get("/projects/{project_id}")
def get_project(project_id: str, request: Request):
    state, user = _user(request)
    try:
        return state.copywriting.get_project(int(user["id"]), project_id)
    except CopywritingNotFoundError as exc:
        _fail(exc)


@router.patch("/projects/{project_id}")
def update_project(project_id: str, payload: ProjectUpdate, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.update_project(int(user["id"]), project_id, payload.model_dump(exclude_none=True))
    except (CopywritingNotFoundError, ValueError) as exc:
        _fail(exc)


@router.delete("/projects/{project_id}")
def delete_project(project_id: str, request: Request):
    state, user = _mutating(request)
    try:
        state.copywriting.delete_project(int(user["id"]), project_id)
        return {"ok": True, "message": "文案项目记录已删除，硬盘中的原始素材未删除。"}
    except CopywritingNotFoundError as exc:
        _fail(exc)


@router.put("/projects/{project_id}/segments")
def save_segments(project_id: str, payload: SegmentsUpdate, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.replace_segments(int(user["id"]), project_id, [item.model_dump() for item in payload.segments])
    except (CopywritingNotFoundError, ValueError) as exc:
        _fail(exc)


@router.put("/versions/{version_id}/segments/{segment_id}")
def save_version_cell(version_id: str, segment_id: str, payload: VersionCellUpdate, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.update_version_segment(int(user["id"]), version_id, segment_id, payload.text)
    except (CopywritingNotFoundError, ValueError) as exc:
        _fail(exc)


@router.post("/versions/{version_id}/segments/{segment_id}/restore")
def restore_version_cell(version_id: str, segment_id: str, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting.restore_previous_version_segment(int(user["id"]), version_id, segment_id)
    except (CopywritingNotFoundError, ValueError) as exc:
        _fail(exc)


@router.get("/providers")
def providers(request: Request):
    state, _ = _user(request)
    ai = state.copywriting_jobs.ai.info()
    return {"ai": {"name": ai.name, "model": ai.model, "available": ai.available, "message": ai.message}, "tts": state.copywriting_jobs.tts.info()}


@router.post("/projects/{project_id}/rewrite")
def rewrite(project_id: str, payload: RewriteRequest, request: Request):
    state, user = _mutating(request)
    try:
        task_id = state.copywriting_jobs.submit_rewrite(int(user["id"]), project_id, payload.version_ids, payload.segment_ids, payload.style, payload.audience, payload.length_mode)
        return {"ok": True, "task_id": task_id}
    except (CopywritingNotFoundError, AIProviderError, RuntimeError, ValueError) as exc:
        _fail(exc)


@router.get("/voices")
def voices(request: Request):
    state, user = _user(request)
    provider = state.copywriting_jobs.tts
    return {"provider": provider.info(), "voices": provider.list_voices(int(user["id"])) if hasattr(provider, "list_voices") else provider.voices()}


@router.post("/voice-preview")
def voice_preview(payload: PreviewRequest, request: Request):
    state, user = _mutating(request)
    try:
        if hasattr(state.copywriting_jobs.tts, "profile"):
            state.copywriting_jobs.tts.profile(int(user["id"]), payload.voice_id)
        path = state.copywriting_jobs.preview(int(user["id"]), payload.text, payload.voice_id, payload.speed)
        return FileResponse(path, media_type="audio/wav", filename=path.name)
    except (TTSProviderError, RuntimeError, ValueError) as exc:
        _fail(exc)


@router.post("/projects/{project_id}/tts")
def submit_tts(project_id: str, payload: VoiceRequest, request: Request):
    state, user = _mutating(request)
    try:
        if payload.output_path:
            output_root = state.paths.validate(payload.output_path, must_exist=True, directory=True)
            state.copywriting.update_project(
                int(user["id"]), project_id,
                {"settings": {"voice_output_root": str(output_root)}},
            )
        task_id = state.copywriting_jobs.submit_tts(int(user["id"]), project_id, payload.version_ids, payload.segment_ids, payload.targets, payload.voice_id, payload.speed,
            style=payload.style, gap_ms=payload.gap_ms, custom_instruct=payload.custom_instruct, resume=payload.resume)
        return {"ok": True, "task_id": task_id}
    except (CopywritingNotFoundError, TTSProviderError, PathAccessError, RuntimeError, ValueError, OSError) as exc:
        _fail(exc)


@router.post("/projects/{project_id}/sync")
def submit_sync(project_id: str, payload: SyncRequest, request: Request):
    state, user = _mutating(request)
    try:
        task_id = state.copywriting_jobs.submit_sync(int(user["id"]), project_id, payload.version_ids, payload.source_project_path)
        return {"ok": True, "task_id": task_id}
    except (CopywritingNotFoundError, RuntimeError, ValueError) as exc:
        _fail(exc)


@router.get("/tasks")
def tasks(request: Request, project_id: str = ""):
    state, user = _user(request)
    return {"tasks": state.copywriting.tasks(int(user["id"]), project_id)}


@router.get("/tasks/{task_id}/log", response_class=PlainTextResponse)
def task_log(task_id: str, request: Request):
    state, user = _user(request)
    try:
        return state.copywriting_jobs.read_log(int(user["id"]), task_id)
    except CopywritingNotFoundError as exc:
        _fail(exc)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, request: Request):
    state, user = _mutating(request)
    try:
        if not state.copywriting_jobs.cancel(int(user["id"]), task_id):
            raise RuntimeError("任务已经结束，无法取消。")
        return {"ok": True}
    except (CopywritingNotFoundError, RuntimeError) as exc:
        _fail(exc)
