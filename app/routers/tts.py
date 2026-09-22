from __future__ import annotations

import base64
import hashlib
import json
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .copywriting import _user, _mutating, _fail
from app.copywriting_tts import TTSProviderError
from app.database import now_text
from app.tts_text import STYLES, DEFAULT_DICTIONARY, preprocess
from app.tts_workflow import dictionary, manifest_path, read_manifest, write_manifest, merged
from app import tts_process

router = APIRouter(prefix="/api/copywriting/tts", tags=["local-tts"])


class VoiceEdit(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    tags: list[str] = Field(default_factory=list, max_length=12)


class Preview(BaseModel):
    voice_id: str
    text: str = Field(default="有时候不是孩子故意磨蹭，而是他根本不知道十分钟到底有多久。", min_length=1, max_length=500)
    speed: float = Field(default=1, ge=.85, le=1.2)
    style: str = "douyin_ecommerce_natural"
    custom_instruct: str = Field(default="", max_length=300)
    gap_ms: int = Field(default=150, ge=0, le=2000)
    project_id: str = ""
    regenerate: bool = False


class DictionaryEdit(BaseModel):
    entries: dict[str, str]
    project_id: str = ""


def idle(state, project_id):
    if state.database.fetch_one("SELECT id FROM copy_tasks WHERE project_id=? AND status IN ('等待中','处理中')", (project_id,)):
        raise HTTPException(409, "该项目任务正在运行，请等待完成或取消后再修改音频。")


async def limited_body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, "文件过大，请选择 30MB 以内的参考音频。")
    return bytes(body)


@router.get("/health")
def health(request: Request):
    state, _ = _user(request)
    return {**state.copywriting_jobs.tts.health(), "styles": STYLES,
            "defaults": {"style": "douyin_ecommerce_natural", "speed": 1, "gap_ms": 150}}


@router.post("/start")
def start(request: Request):
    state, _ = _mutating(request)
    return state.copywriting_jobs.tts.load()


@router.post("/download")
def download(request: Request):
    state, _ = _mutating(request)
    try:
        return tts_process.download(state.config.base_dir)
    except RuntimeError as exc:
        _fail(exc)


@router.post("/voices")
async def create_voice(request: Request):
    state, user = _mutating(request)
    try:
        data = json.loads(await limited_body(request, 42*1024*1024))
        if data.get("authorized") is not True:
            raise ValueError("请确认拥有该声音的使用或克隆授权。")
        name, text = str(data.get("name", "")), str(data.get("reference_text", ""))
        tags = data.get("tags", [])
        if len(name) > 80 or len(text) > 5000 or not isinstance(tags, list) or len(tags) > 12:
            raise ValueError("音色信息超过允许长度。")
        audio = base64.b64decode(data.get("audio", ""), validate=True)
        # Model work runs in a thread; uploading and cloning never block the page's event loop.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(state.copywriting_jobs.tts.clone_voice,
            int(user["id"]), name, audio, str(data.get("extension", "")).lower(), text, tags, True)
    except (ValueError, RuntimeError) as exc:
        _fail(exc)


@router.patch("/voices/{voice_id}")
def edit_voice(voice_id: str, payload: VoiceEdit, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting_jobs.tts.update_voice(int(user["id"]), voice_id, payload.name, payload.tags)
    except ValueError as exc:
        _fail(exc)


@router.delete("/voices/{voice_id}")
def delete_voice(voice_id: str, request: Request):
    state, user = _mutating(request)
    try:
        state.copywriting_jobs.tts.delete_voice(int(user["id"]), voice_id)
        return {"ok": True, "message": "音色已从库中移除，参考文件和已有项目配音保留。"}
    except ValueError as exc:
        _fail(exc)


@router.post("/voices/{voice_id}/copy")
def copy_voice(voice_id: str, request: Request):
    state, user = _mutating(request)
    try:
        return state.copywriting_jobs.tts.copy_voice(int(user["id"]), voice_id)
    except ValueError as exc:
        _fail(exc)


@router.get("/voices/{voice_id}/reference")
def reference(voice_id: str, request: Request):
    state, user = _user(request)
    try:
        profile = state.copywriting_jobs.tts.profile(int(user["id"]), voice_id)
        if profile.get("built_in"):
            raise ValueError("原有内置音色没有用户上传的参考音频。")
        return FileResponse(profile["reference_audio"], media_type="audio/wav")
    except ValueError as exc:
        _fail(exc)


@router.get("/dictionary")
def get_dictionary(request: Request, project_id: str = ""):
    state, user = _user(request)
    project = state.copywriting.get_project(int(user["id"]), project_id) if project_id else None
    return {"built_in": DEFAULT_DICTIONARY, "global": dictionary(state.copywriting_jobs, int(user["id"])),
            "project": project["settings"].get("pronunciation_dictionary", {}) if project else {}}


@router.put("/dictionary")
def put_dictionary(payload: DictionaryEdit, request: Request):
    state, user = _mutating(request)
    if len(payload.entries) > 500 or any(not k or len(k) > 100 or not v or len(v) > 200 for k,v in payload.entries.items()):
        raise HTTPException(400, "词典最多 500 条，每条请填写简短的原词和读法。")
    if payload.project_id:
        state.copywriting.update_project(int(user["id"]), payload.project_id, {"settings": {"pronunciation_dictionary": payload.entries}})
    else:
        state.database.set_server_setting(f"tts_dictionary_{user['id']}", payload.entries)
    return {"ok": True}


@router.post("/preview")
def preview(payload: Preview, request: Request):
    state, user = _mutating(request)
    manager = state.copywriting_jobs
    try:
        manager.tts.profile(int(user["id"]), payload.voice_id)
        if payload.style not in STYLES:
            raise ValueError("请选择有效的口播风格。")
        project = state.copywriting.get_project(int(user["id"]), payload.project_id) if payload.project_id else None
        text = preprocess(payload.text, dictionary(manager, int(user["id"])), project["settings"].get("pronunciation_dictionary", {}) if project else {})
        settings = payload.model_dump(exclude={"regenerate"})
        key = hashlib.sha256(json.dumps({**settings, **text, "processing": manager.tts.config["audio"]}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        if payload.regenerate:
            key += "_" + uuid.uuid4().hex[:8]
        target = manager.preview_dir / str(user["id"]) / (key + ".wav")
        if not target.is_file():
            raw = target.with_name(key + ".raw.wav")
            instruct = payload.custom_instruct if payload.style == "custom" else STYLES[payload.style]["instruct"]
            manager.tts.synthesize_raw(text["tts_text"], payload.voice_id, payload.speed, raw, instruct=instruct)
            manager.tts.audio.process(raw, target, payload.gap_ms)
        return FileResponse(target, media_type="audio/wav", headers={"Cache-Control": "no-store"})
    except (ValueError, RuntimeError) as exc:
        _fail(exc)


@router.get("/projects/{project_id}/audio")
def list_audio(project_id: str, request: Request):
    state, user = _user(request)
    project = state.copywriting.get_project(int(user["id"]), project_id)
    versions = {}
    for version in project["versions"]:
        versions[version["id"]] = read_manifest(manifest_path(state.copywriting_jobs, int(user["id"]), project_id, version))
    return {"versions": versions}


def audio_item(state, user_id, project_id, version_id, segment_id):
    version = state.copywriting.version(user_id, project_id, version_id)
    cell = next((c for c in version["segments"] if c["segment_id"] == segment_id), None)
    if not cell:
        raise HTTPException(404, "分句不存在。")
    path = manifest_path(state.copywriting_jobs, user_id, project_id, version)
    data = read_manifest(path)
    return version, cell, path, data, data["segments"].get(segment_id)


@router.get("/projects/{project_id}/{version_id}/merged")
def stream_merged(project_id: str, version_id: str, request: Request):
    state, user = _user(request)
    version = state.copywriting.version(int(user["id"]), project_id, version_id)
    data = read_manifest(manifest_path(state.copywriting_jobs, int(user["id"]), project_id, version))
    if not data.get("merged_path") or not Path(data["merged_path"]).is_file():
        raise HTTPException(404, "全部分句完成后会生成完整口播。")
    return FileResponse(data["merged_path"], media_type="audio/wav", filename="merged.wav")


@router.get("/projects/{project_id}/{version_id}/{segment_id}/audio")
def stream_audio(project_id: str, version_id: str, segment_id: str, request: Request, raw: bool = False):
    state, user = _user(request)
    version, cell, path, data, item = audio_item(state, int(user["id"]), project_id, version_id, segment_id)
    if not item:
        # Existing pre-upgrade audio remains playable.
        row = next((r for r in state.copywriting.get_project(int(user["id"]), project_id)["voice_outputs"] if r["version_id"] == version_id and r["segment_id"] == segment_id and r["status"] == "已完成"), None)
        selected = Path(row["audio_path"]) if row else None
    else:
        selected = Path(item.get("raw_path" if raw else "audio_path", "")) if item.get("status") == "已完成" else None
    if selected is None or not selected.is_file():
        raise HTTPException(404, "该句还没有可播放音频。")
    return FileResponse(selected, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.delete("/projects/{project_id}/{version_id}/{segment_id}/audio")
def remove_audio(project_id: str, version_id: str, segment_id: str, request: Request):
    state, user = _mutating(request)
    idle(state, project_id)
    version, cell, path, data, item = audio_item(state, int(user["id"]), project_id, version_id, segment_id)
    if item:
        item["status"] = "已移除"
        data.pop("merged_path", None)
        write_manifest(path, data)
    state.database.execute("UPDATE copy_voice_outputs SET status='已移除' WHERE project_id=? AND version_id=? AND segment_id=?", (project_id, version_id, segment_id))
    return {"ok": True, "message": "已移除当前句配音关联，原音频保留。"}


@router.put("/projects/{project_id}/{version_id}/{segment_id}/audio")
async def replace_audio(project_id: str, version_id: str, segment_id: str, request: Request, extension: str = ".wav"):
    state, user = _mutating(request)
    idle(state, project_id)
    version, cell, manifest, data, item = audio_item(state, int(user["id"]), project_id, version_id, segment_id)
    if extension.lower() not in (".wav", ".mp3", ".m4a"):
        raise HTTPException(400, "支持 WAV / MP3 / M4A。")
    body = await limited_body(request, 30*1024*1024)
    folder = manifest.parent / "replacements" / uuid.uuid4().hex
    folder.mkdir(parents=True)
    raw = folder / ("original" + extension.lower())
    raw.write_bytes(body)
    project = state.copywriting.get_project(int(user["id"]), project_id)
    from starlette.concurrency import run_in_threadpool
    try:
        details = await run_in_threadpool(state.copywriting_jobs.tts.audio.process, raw, folder / "processed.wav", int(project["settings"].get("gap_ms", 150)))
    except ValueError as exc:
        _fail(exc)
    metadata = {**(item or {}), **details, "segment_id": segment_id, "version_id": version_id, "text": cell["text"], "script": cell["text"],
                "display_text": cell["text"], "status": "已完成", "replacement": True, "created_at": now_text()}
    data["segments"][segment_id] = metadata
    write_manifest(manifest, data)
    legacy = state.copywriting.segment_directory(int(user["id"]), project_id, version, cell)
    shutil.copy2(folder / "processed.wav", legacy / "voice.wav")
    (legacy / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    state.copywriting.record_voice(project_id, version_id, segment_id, "用户替换", project["settings"].get("voice_id", ""), float(project["settings"].get("speed", 1)), folder / "processed.wav")
    await run_in_threadpool(merged, state.copywriting_jobs, int(user["id"]), project_id, version, int(project["settings"].get("gap_ms", 150)))
    return {"ok": True}
