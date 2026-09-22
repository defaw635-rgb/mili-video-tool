from __future__ import annotations

import mimetypes
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.dependencies import services
from app.path_service import PathAccessError
from app.workspace_service import (
    WorkspaceBusyError,
    WorkspaceNotFoundError,
)


router = APIRouter(prefix="/api/workspace")


class OpenProjectRequest(BaseModel):
    path: str


class ChapterCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ChapterUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    is_enabled: bool | None = None
    pick_count: int | None = Field(default=None, ge=1, le=20)
    pick_mode: str | None = None
    allow_repeat: bool | None = None
    position_mode: str | None = None
    rules: dict[str, Any] | None = None


class ChapterCopyRequest(BaseModel):
    name: str = ""


class ChapterReorderRequest(BaseModel):
    chapter_ids: list[str] = Field(min_length=1, max_length=100)


class AddPathsRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500)


class BulkAssetsRequest(BaseModel):
    asset_ids: list[str] = Field(min_length=1, max_length=1000)
    action: str
    target_chapter_id: str = ""


class RelinkRequest(BaseModel):
    path: str


def _state_user(request: Request):
    state = services(request)
    user = state.auth.require_user(request)
    return state, user


def _mutating(request: Request):
    state, user = _state_user(request)
    state.auth.verify_csrf(request, user)
    return state, user


def _raise_workspace_error(exc: Exception) -> None:
    if isinstance(exc, WorkspaceNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, WorkspaceBusyError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/open")
def open_project(payload: OpenProjectRequest, request: Request):
    state, user = _mutating(request)
    try:
        return state.workspace.open_project(int(user["id"]), payload.path)
    except (WorkspaceNotFoundError, WorkspaceBusyError, PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)


@router.get("/project")
def project_detail(request: Request, path: str):
    state, user = _state_user(request)
    try:
        return state.workspace.detail_by_path(int(user["id"]), path)
    except (WorkspaceNotFoundError, PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)


@router.get("/recent")
def recent_workspaces(request: Request, limit: int = 12):
    state, user = _state_user(request)
    return state.workspace.recent_workspaces(int(user["id"]), limit)


@router.post("/projects/{project_id}/refresh")
def refresh_project(project_id: int, request: Request):
    state, user = _mutating(request)
    try:
        return state.workspace.refresh_project(int(user["id"]), project_id)
    except (WorkspaceNotFoundError, WorkspaceBusyError, PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)


@router.get("/projects/{project_id}/scan")
def scan_status(project_id: int, request: Request):
    state, user = _state_user(request)
    try:
        return state.workspace.scan_status(int(user["id"]), project_id)
    except WorkspaceNotFoundError as exc:
        _raise_workspace_error(exc)


@router.post("/projects/{project_id}/chapters")
def create_chapter(project_id: int, payload: ChapterCreateRequest, request: Request):
    state, user = _mutating(request)
    try:
        state.workspace.create_chapter(int(user["id"]), project_id, payload.name)
        return state.workspace.project_detail(int(user["id"]), project_id)
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.post("/projects/{project_id}/chapters/reorder")
def reorder_chapters(project_id: int, payload: ChapterReorderRequest, request: Request):
    state, user = _mutating(request)
    try:
        state.workspace.reorder_chapters(int(user["id"]), project_id, payload.chapter_ids)
        return state.workspace.project_detail(int(user["id"]), project_id)
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.patch("/chapters/{chapter_id}")
def update_chapter(chapter_id: str, payload: ChapterUpdateRequest, request: Request):
    state, user = _mutating(request)
    try:
        changes = payload.model_dump(exclude_none=True)
        chapter = state.workspace.update_chapter(int(user["id"]), chapter_id, changes)
        return state.workspace.project_detail(int(user["id"]), int(chapter["project_id"]))
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.delete("/chapters/{chapter_id}")
def delete_chapter(chapter_id: str, request: Request):
    state, user = _mutating(request)
    try:
        chapter = state.workspace._chapter(int(user["id"]), chapter_id)
        project_id = int(chapter["project_id"])
        state.workspace.delete_chapter(int(user["id"]), chapter_id)
        return state.workspace.project_detail(int(user["id"]), project_id)
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.post("/chapters/{chapter_id}/copy")
def copy_chapter(chapter_id: str, payload: ChapterCopyRequest, request: Request):
    state, user = _mutating(request)
    try:
        chapter = state.workspace.copy_chapter(int(user["id"]), chapter_id, payload.name)
        return state.workspace.project_detail(int(user["id"]), int(chapter["project_id"]))
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.post("/chapters/{chapter_id}/clear")
def clear_chapter(chapter_id: str, request: Request):
    state, user = _mutating(request)
    try:
        chapter = state.workspace._chapter(int(user["id"]), chapter_id)
        state.workspace.clear_chapter(int(user["id"]), chapter_id)
        return state.workspace.project_detail(int(user["id"]), int(chapter["project_id"]))
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.get("/chapters/{chapter_id}/assets")
def list_assets(
    chapter_id: str,
    request: Request,
    search: str = "",
    media_type: str = "all",
    status: str = "all",
    duration: str = "all",
    sort: str = "default",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=60, ge=12, le=100),
):
    state, user = _state_user(request)
    try:
        return state.workspace.list_assets(
            int(user["id"]),
            chapter_id,
            search=search,
            media_type=media_type,
            status=status,
            duration=duration,
            sort=sort,
            page=page,
            page_size=page_size,
        )
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.get("/projects/{project_id}/assets")
def list_project_assets(
    project_id: int,
    request: Request,
    search: str = "",
    media_type: str = "all",
    status: str = "all",
    duration: str = "all",
    sort: str = "default",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=60, ge=12, le=100),
):
    state, user = _state_user(request)
    try:
        return state.workspace.list_project_assets(
            int(user["id"]),
            project_id,
            search=search,
            media_type=media_type,
            status=status,
            duration=duration,
            sort=sort,
            page=page,
            page_size=page_size,
        )
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.post("/chapters/{chapter_id}/assets")
def add_assets(chapter_id: str, payload: AddPathsRequest, request: Request):
    state, user = _mutating(request)
    try:
        return state.workspace.add_paths(int(user["id"]), chapter_id, payload.paths)
    except (WorkspaceNotFoundError, WorkspaceBusyError, PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)


@router.post("/assets/bulk")
def bulk_assets(payload: BulkAssetsRequest, request: Request):
    state, user = _mutating(request)
    try:
        return state.workspace.bulk_assets(
            int(user["id"]), payload.asset_ids, payload.action, payload.target_chapter_id
        )
    except (WorkspaceNotFoundError, ValueError) as exc:
        _raise_workspace_error(exc)


@router.get("/assets/{asset_id}")
def asset_detail(asset_id: str, request: Request):
    state, user = _state_user(request)
    try:
        return state.workspace.asset_detail(int(user["id"]), asset_id)
    except WorkspaceNotFoundError as exc:
        _raise_workspace_error(exc)


@router.post("/assets/{asset_id}/relink")
def relink_asset(asset_id: str, payload: RelinkRequest, request: Request):
    state, user = _mutating(request)
    try:
        return state.workspace.relink_asset(int(user["id"]), asset_id, payload.path)
    except (WorkspaceNotFoundError, PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)


@router.get("/assets/{asset_id}/thumbnail")
def asset_thumbnail(asset_id: str, request: Request):
    state, user = _state_user(request)
    try:
        path = state.workspace.thumbnail_file(int(user["id"]), asset_id)
        return FileResponse(path, media_type="image/jpeg")
    except (WorkspaceNotFoundError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/assets/{asset_id}/stream")
def asset_stream(asset_id: str, request: Request):
    state, user = _state_user(request)
    try:
        path = state.workspace.asset_file(int(user["id"]), asset_id)
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=media_type)
    except (WorkspaceNotFoundError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/files")
def file_picker(request: Request, path: str):
    state, user = _state_user(request)
    try:
        return state.workspace.file_picker(int(user["id"]), path)
    except (PathAccessError, ValueError, OSError) as exc:
        _raise_workspace_error(exc)
