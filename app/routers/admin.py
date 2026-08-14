from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import hash_password, normalize_username
from app.database import now_text
from app.dependencies import services
from app.path_service import PathAccessError


router = APIRouter()


class UserCreate(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class PasswordReset(BaseModel):
    password: str


class EnableRequest(BaseModel):
    enabled: bool


class ServerSettings(BaseModel):
    max_concurrent_jobs: int = Field(ge=1, le=16)
    ffmpeg_threads_per_job: int = Field(ge=1, le=64)


class StorageSettings(BaseModel):
    allowed_roots: list[str] = Field(default_factory=list, max_length=32)


def admin(request: Request):
    state = services(request)
    user = state.auth.require_admin(request)
    state.auth.verify_csrf(request, user)
    return state, user


@router.get("/api/admin/users")
def list_users(request: Request):
    state = services(request)
    state.auth.require_admin(request)
    rows = state.database.fetch_all(
        """SELECT id, username, is_admin, is_enabled, created_at FROM users
           WHERE deleted_at IS NULL ORDER BY username COLLATE NOCASE"""
    )
    return {"users": rows}


@router.post("/api/admin/users")
def create_user(payload: UserCreate, request: Request):
    state, _ = admin(request)
    try:
        user_id = state.auth.create_user(payload.username, payload.password, payload.is_admin)
        return {"ok": True, "user_id": user_id}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/admin/users/{user_id}/enabled")
def set_enabled(user_id: int, payload: EnableRequest, request: Request):
    state, current = admin(request)
    if user_id == int(current["id"]) and not payload.enabled:
        raise HTTPException(status_code=400, detail="不能禁用当前登录的管理员账号。")
    state.database.execute("UPDATE users SET is_enabled=? WHERE id=? AND deleted_at IS NULL", (1 if payload.enabled else 0, user_id))
    if not payload.enabled:
        state.database.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return {"ok": True}


@router.put("/api/admin/users/{user_id}/password")
def reset_password(user_id: int, payload: PasswordReset, request: Request):
    state, _ = admin(request)
    try:
        encoded = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    state.database.execute("UPDATE users SET password_hash=? WHERE id=? AND deleted_at IS NULL", (encoded, user_id))
    state.database.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return {"ok": True}


@router.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int, request: Request):
    state, current = admin(request)
    if user_id == int(current["id"]):
        raise HTTPException(status_code=400, detail="不能删除当前登录的管理员账号。")
    active = state.database.fetch_one(
        "SELECT id FROM jobs WHERE user_id=? AND status IN ('准备中','运行中') LIMIT 1", (user_id,)
    )
    if active:
        raise HTTPException(status_code=409, detail="该员工还有运行中的任务，请先取消或等待完成。")
    material_active = state.database.fetch_one(
        "SELECT id FROM material_jobs WHERE user_id=? AND status IN ('等待中','处理中') LIMIT 1", (user_id,)
    )
    if material_active:
        raise HTTPException(status_code=409, detail="该员工还有运行中的素材任务，请先取消或等待完成。")
    stamp = now_text()
    state.database.execute(
        """UPDATE users SET username=?, is_enabled=0, deleted_at=? WHERE id=? AND deleted_at IS NULL""",
        (f"已删除用户_{user_id}_{stamp}", stamp, user_id),
    )
    state.database.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    return {"ok": True, "message": "账号已删除；历史任务和已生成视频未删除。"}


@router.get("/api/admin/status")
def server_status(request: Request):
    state = services(request)
    state.auth.require_admin(request)
    running = state.database.fetch_all(
        """SELECT id, username_snapshot, project_name, started_at, progress_current, progress_total,
           current_message FROM jobs WHERE status IN ('准备中','运行中') ORDER BY started_at"""
    )
    material_running = state.database.fetch_all(
        """SELECT material_jobs.id, material_jobs.kind, material_jobs.title, material_jobs.started_at,
           material_jobs.progress, material_jobs.message, users.username AS username_snapshot
           FROM material_jobs JOIN users ON users.id=material_jobs.user_id
           WHERE material_jobs.status IN ('等待中','处理中') ORDER BY material_jobs.started_at"""
    )
    system: dict[str, Any] = {}
    try:
        import psutil
        system = {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "memory_percent": psutil.virtual_memory().percent,
            "memory_available_gb": round(psutil.virtual_memory().available / (1024 ** 3), 1),
        }
    except Exception:
        pass
    return {
        "running_count": len(state.jobs.active_snapshot()),
        "running_material_count": len(state.material_jobs.active_snapshot()),
        "max_concurrent_jobs": state.jobs.max_concurrent(),
        "ffmpeg_threads_per_job": state.jobs.ffmpeg_threads(),
        "running_jobs": running,
        "running_material_jobs": material_running,
        "system": system,
        "allowed_roots": list(state.paths.configured_roots),
    }


@router.put("/api/admin/settings")
def update_settings(payload: ServerSettings, request: Request):
    state, _ = admin(request)
    state.database.set_server_setting("max_concurrent_jobs", payload.max_concurrent_jobs)
    state.database.set_server_setting("ffmpeg_threads_per_job", payload.ffmpeg_threads_per_job)
    return {"ok": True}


@router.get("/api/admin/storage")
def storage_status(request: Request):
    state = services(request)
    state.auth.require_admin(request)
    return state.paths.storage_status()


@router.put("/api/admin/storage")
def update_storage(payload: StorageSettings, request: Request):
    state, _ = admin(request)
    cleaned = [item.strip() for item in payload.allowed_roots if item.strip()]
    try:
        state.paths.set_allowed_roots(cleaned)
    except PathAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    roots = list(state.paths.configured_roots)
    state.database.set_server_setting("allowed_roots", roots)
    return {"ok": True, **state.paths.storage_status()}
