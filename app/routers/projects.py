from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.dependencies import services
from app.path_service import PathAccessError


router = APIRouter()


class SettingsRequest(BaseModel):
    project_path: str
    output_path: str
    settings: dict[str, Any]


@router.get("/api/paths/browse")
def browse(request: Request, path: str | None = None):
    state = services(request)
    state.auth.require_user(request)
    try:
        return state.paths.browse(path)
    except PathAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/paths/status")
def path_status(request: Request):
    state = services(request)
    state.auth.require_user(request)
    return state.paths.storage_status()


@router.get("/api/paths/files")
def browse_files(request: Request, path: str):
    state = services(request)
    state.auth.require_user(request)
    try:
        current = state.paths.validate(path)
        return state.paths.browse_files(current)
    except PathAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/projects/scan")
def scan_project(request: Request, path: str):
    state = services(request)
    state.auth.require_user(request)
    try:
        project_path = state.paths.validate(path)
        return state.mixer.scan(project_path)
    except (PathAccessError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/projects/settings")
def get_settings(request: Request, path: str):
    state = services(request)
    user = state.auth.require_user(request)
    try:
        state.paths.validate(path)
        return state.projects.settings(user["id"], path)
    except PathAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/projects/settings")
def save_settings(payload: SettingsRequest, request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    state.auth.verify_csrf(request, user)
    try:
        state.paths.validate(payload.project_path)
        if payload.output_path:
            state.paths.validate(payload.output_path, must_exist=False)
        state.projects.save(user["id"], payload.project_path, payload.output_path, payload.settings)
        return {"ok": True}
    except PathAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/projects/recent")
def recent(request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    return state.projects.recent(user["id"])
