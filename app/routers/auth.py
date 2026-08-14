from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.auth import COOKIE_NAME
from app.dependencies import services


router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    auth = services(request).auth
    try:
        token, csrf, user = auth.login(payload.username, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="strict", secure=False,
        max_age=auth.session_hours * 3600, path="/",
    )
    return {"ok": True, "csrf_token": csrf, "username": user["username"]}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    state = services(request)
    user = state.auth.require_user(request)
    state.auth.verify_csrf(request, user)
    state.auth.logout(request.cookies.get(COOKIE_NAME, ""))
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}

