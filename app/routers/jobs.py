from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.dependencies import services
from app.job_manager import ServerBusyError
from app.path_service import PathAccessError
from core.runtime_safety import MIN_FREE_BYTES, ensure_free_space, ensure_writable_directory


router = APIRouter()


class JobRequest(BaseModel):
    project_path: str
    requested_output_path: str
    versions: int = Field(ge=1, le=1000)
    width: int = Field(ge=64, le=7680)
    height: int = Field(ge=64, le=7680)
    fps: int = Field(ge=1, le=120)
    crf: int = Field(ge=0, le=51)
    random_seed: int | None = None
    bgm_volume: float = Field(ge=0, le=2)
    bgm_same: bool = True
    bgm_start_chapter: int = Field(ge=1, le=999)
    chapter_rules: dict[str, dict[str, Any]] = Field(default_factory=dict)


def visible_job(state, user: dict[str, Any], job_id: str) -> dict[str, Any]:
    row = state.database.fetch_one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not row:
        raise HTTPException(status_code=404, detail="任务不存在。")
    if int(row["user_id"]) != int(user["id"]) and not user["is_admin"]:
        raise HTTPException(status_code=404, detail="任务不存在。")
    row.pop("settings_json", None)
    return row


@router.post("/api/jobs")
def create_job(payload: JobRequest, request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    state.auth.verify_csrf(request, user)
    try:
        project = state.paths.validate(payload.project_path)
        output = state.paths.validate(payload.requested_output_path, must_exist=False)
        if not state.config.ffmpeg_path.exists() or not state.config.ffprobe_path.exists():
            raise RuntimeError("服务器缺少 ffmpeg.exe 或 ffprobe.exe，请联系管理员。")
        ensure_writable_directory(output)
        ensure_free_space(output, MIN_FREE_BYTES)
        settings = payload.model_dump()
        settings["project_path"] = str(project)
        settings["requested_output_path"] = str(output)
        workspace_manifest = state.workspace.mix_manifest(user["id"], str(project))
        if workspace_manifest is not None:
            if not workspace_manifest.get("chapters"):
                raise RuntimeError("测试版工作台没有可用于混剪的已启用章节和素材。")
            settings["workspace_manifest"] = workspace_manifest
        job_id = state.jobs.reserve(user, settings)
        try:
            saved_settings = {key: value for key, value in settings.items() if key != "workspace_manifest"}
            state.projects.save(user["id"], str(project), str(output), saved_settings)
            state.jobs.start(job_id)
        except Exception as exc:
            state.jobs.release_reservation(job_id, str(exc))
            raise
        return {"ok": True, "job_id": job_id}
    except ServerBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (PathAccessError, RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/jobs")
def list_jobs(request: Request, limit: int = 100):
    state = services(request)
    user = state.auth.require_user(request)
    rows = state.database.fetch_all(
        """SELECT id, project_name, project_path, output_path, versions, status, progress_current,
           progress_total, success_count, failure_count, current_item, current_message, error_message,
           cancel_requested, created_at, started_at, finished_at
           FROM jobs WHERE user_id=? ORDER BY created_at DESC LIMIT ?""",
        (user["id"], max(1, min(500, limit))),
    )
    return {"jobs": rows}


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    return visible_job(state, user, job_id)


@router.get("/api/jobs/{job_id}/log", response_class=PlainTextResponse)
def get_log(job_id: str, request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    row = visible_job(state, user, job_id)
    path = state.config.log_dir / f"{job_id}.log"
    return path.read_text(encoding="utf-8", errors="replace")[-200_000:] if path.exists() else "暂时还没有日志。"


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    state.auth.verify_csrf(request, user)
    try:
        if not state.jobs.cancel(job_id, user):
            raise HTTPException(status_code=409, detail="任务已经结束，或当前无法取消。")
        return {"ok": True}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
