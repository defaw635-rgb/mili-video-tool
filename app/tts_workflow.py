from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

from .database import now_text
from .tts_text import STYLES, preprocess


def dictionary(manager, user_id):
    value = manager.service.database.server_setting(f"tts_dictionary_{user_id}", {})
    return value if isinstance(value, dict) else {}


def options(manager, project, style=None, gap_ms=None, custom_instruct=None):
    settings = project["settings"]
    cfg = manager.tts.config
    result = {"style": style or settings.get("tts_style") or cfg["default_style"],
              "gap_ms": int(gap_ms if gap_ms is not None else settings.get("gap_ms", cfg["default_gap_ms"])),
              "custom_instruct": custom_instruct if custom_instruct is not None else settings.get("custom_instruct", "")}
    if result["style"] not in STYLES or not 0 <= result["gap_ms"] <= 2000:
        raise ValueError("口播风格或句间间隔无效。")
    return result


def version_root(manager, user_id, project_id, version):
    path = manager.service.project_directory(user_id, project_id) / "tts" / f"V{version['version_number']}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def manifest_path(manager, user_id, project_id, version):
    return version_root(manager, user_id, project_id, version) / "metadata.json"


def read_manifest(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"segments": {}}


def write_manifest(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def merged(manager, user_id, project_id, version, gap_ms):
    path = manifest_path(manager, user_id, project_id, version)
    data = read_manifest(path)
    items = [data["segments"].get(cell["segment_id"]) for cell in version["segments"]]
    if not items or any(not item or item.get("status") != "已完成" or item.get("text") != cell["text"] or not Path(item["audio_path"]).is_file() for item, cell in zip(items, version["segments"])):
        data.pop("merged_path", None)
        write_manifest(path, data)
        return None
    target = path.parent / "merged.wav"
    duration = manager.tts.audio.merge(items, target, gap_ms)
    data.update(merged_path=str(target), merged_duration=duration, gap_ms=gap_ms)
    write_manifest(path, data)
    return target


def submit(manager, user_id, project_id, version_ids, segment_ids, targets, voice_id, speed, *, style=None, gap_ms=None, custom_instruct=None, resume=True):
    project = manager.service.get_project(user_id, project_id)
    profile = manager.tts.profile(user_id, voice_id)
    if not .85 <= speed <= 1.20:
        raise ValueError("语速范围为 0.85～1.20 倍。")
    state = manager.tts.info()
    if not state["available"]:
        raise RuntimeError(state["message"])
    versions = [v for v in project["versions"] if v["id"] in version_ids]
    if len(versions) != len(set(version_ids)):
        raise ValueError("选择的文案版本无效。")
    opts = options(manager, project, style, gap_ms, custom_instruct)
    engine_name = manager.tts.provider_engine(voice_id) if hasattr(manager.tts, "provider_engine") else "cosyvoice"
    model_name = manager.tts.model_name(voice_id) if hasattr(manager.tts, "model_name") else manager.tts.config["model_id"]
    scoped = bool(segment_ids or targets)
    if scoped:
        # Compare immutable generated metadata, not settings the UI may just have changed.
        for version in project["versions"]:
            for old in read_manifest(manifest_path(manager, user_id, project_id, version))["segments"].values():
                if old.get("status") != "已完成" or old.get("replacement"):
                    continue
                if (old.get("voice_id") != voice_id or abs(float(old.get("speed", 1)) - speed) > .001
                    or old.get("style") != opts["style"] or old.get("custom_instruct", "") != opts["custom_instruct"]):
                    raise ValueError("单句重试请保持本项目原音色、风格和语速；更换整套声音请生成全部配音。")
    global_dict = dictionary(manager, user_id)
    project_dict = project["settings"].get("pronunciation_dictionary", {})
    pairs = {tuple(item.split(":", 1)) for item in targets if ":" in item}
    jobs = [(v, c) for v in versions for c in v["segments"]
            if (not pairs and (not segment_ids or c["segment_id"] in segment_ids)) or (v["id"], c["segment_id"]) in pairs]
    if not jobs:
        raise ValueError("没有需要生成的有效分句。")
    params = {"voice_id": voice_id, "voice_name": profile["voice_name"], "speed": speed, **opts,
              "version_ids": version_ids, "targets": targets, "engine": engine_name, "model": model_name, "resume": resume}

    def worker(task_id, cancel):
        failures, generated, skipped = [], 0, 0
        for index, (version, cell) in enumerate(jobs, 1):
            if cancel.is_set():
                break
            root = version_root(manager, user_id, project_id, version)
            manifest_file = root / "metadata.json"
            data = read_manifest(manifest_file)
            data.update(engine=engine_name, model=model_name, voice_id=voice_id,
                        voice_name=profile["voice_name"], style=opts["style"], speed=speed)
            prepared = preprocess(cell["text"], global_dict, project_dict)
            fingerprint = hashlib.sha256(json.dumps({**prepared, **params, "targets": [], "version_ids": [], "resume": True,
                "audio_config": manager.tts.config["audio"]}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            existing = data["segments"].get(cell["segment_id"], {})
            if resume and not scoped and existing.get("fingerprint") == fingerprint and existing.get("status") == "已完成" and Path(existing.get("audio_path", "")).is_file():
                skipped += 1
                manager.service.update_task(task_id, progress=index / len(jobs), message=f"已复用 {index}/{len(jobs)}：{cell['text'][:80]}")
                continue
            manager.service.update_task(task_id, progress=(index-1)/len(jobs), message=f"配音生成中 {index}/{len(jobs)}：{cell['text'][:100]}")
            manager._log(task_id, f"生成 project_id={project_id} segment_id={cell['segment_id']} voice_id={voice_id}")
            stem = f"{cell['sort_order']:03d}_{cell['segment_id'][:12]}"
            raw, processed = root / "raw" / (stem + ".wav"), root / "processed" / (stem + ".wav")
            staging = root / "staging" / uuid.uuid4().hex
            staging.mkdir(parents=True)
            metadata = {"segment_id": cell["segment_id"], "version_id": version["id"], "segment_index": cell["sort_order"],
                "segment_name": cell["name"], "text": cell["text"], "script": cell["text"], **prepared,
                "voice_id": voice_id, "voice_name": profile["voice_name"], "style": opts["style"], "speed": speed,
                "custom_instruct": opts["custom_instruct"], "engine": engine_name, "model": model_name,
                "seed": 42, "fingerprint": fingerprint, "created_at": now_text(), "status": "已完成"}
            try:
                if not prepared["tts_text"]:
                    raise ValueError("该句文案为空，请填写内容。")
                instruction = opts["custom_instruct"] if opts["style"] == "custom" else STYLES[opts["style"]]["instruct"]
                manager.tts.synthesize_raw(prepared["tts_text"], voice_id, speed, staging / "raw.wav", seed=42, instruct=instruction)
                audio_meta = manager.tts.audio.process(staging / "raw.wav", staging / "processed.wav", opts["gap_ms"])
                raw.parent.mkdir(parents=True, exist_ok=True)
                processed.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging / "raw.wav", raw)
                os.replace(staging / "processed.wav", processed)
                metadata.update(audio_meta, raw_path=str(raw), audio_path=str(processed))
                legacy = manager.service.segment_directory(user_id, project_id, version, cell)
                shutil.copy2(processed, legacy / "voice.wav")
                (legacy / "script.txt").write_text(cell["text"], encoding="utf-8")
                (legacy / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
                data["segments"][cell["segment_id"]] = metadata
                write_manifest(manifest_file, data)
                manager.service.record_voice(project_id, version["id"], cell["segment_id"], manager.tts.name, voice_id, speed, processed)
                generated += 1
            except Exception as exc:
                detail = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "当前句生成失败，请检查日志后重试。"
                failures.append(f"{version['name']} / 第{cell['sort_order']}句：{detail}")
                manager._log(task_id, f"生成失败 segment_id={cell['segment_id']} error_type={type(exc).__name__}")
                manager.service.record_voice(project_id, version["id"], cell["segment_id"], manager.tts.name, voice_id, speed, processed, "失败", detail)
                data["segments"][cell["segment_id"]] = {**existing, **metadata, "status": "失败", "error": detail, "audio_path": str(processed)}
                write_manifest(manifest_file, data)
                if "显存不足" in detail or "服务不可用" in detail or "超时" in detail:
                    break
            finally:
                # Remove only the empty owned staging directory; never user's reference/source files.
                if staging.exists() and not any(staging.iterdir()):
                    staging.rmdir()
            manager.service.update_task(task_id, progress=index/len(jobs), message=f"已处理 {index}/{len(jobs)}")
        settings = {"voice_id": voice_id, "voice_name": profile["voice_name"], "tts_style": opts["style"], "speed": speed,
                    "gap_ms": opts["gap_ms"], "custom_instruct": opts["custom_instruct"], "tts_engine": engine_name, "voice_outdated": bool(failures or cancel.is_set())}
        manager.service.update_project(user_id, project_id, {"settings": settings, "current_step": 4,
            "status": "配音已取消" if cancel.is_set() else "配音部分失败" if failures else "配音完成"})
        synced = []
        if not cancel.is_set():
            for version in versions:
                merged(manager, user_id, project_id, version, opts["gap_ms"])
            if not failures:
                try:
                    # A single-row retry must retain the other versions already in the pool.
                    sync_ids = set(version_ids)
                    if scoped:
                        prior = manager.service.database.fetch_all("SELECT version_id FROM copy_mix_syncs WHERE project_id=? AND status='已同步'", (project_id,))
                        sync_ids.update(row["version_id"] for row in prior)
                    synced.append(manager.sync.sync_versions(user_id, project_id, list(sync_ids), project["settings"].get("source_project_path", "")))
                except RuntimeError as exc:
                    failures.append("配音已保留，自动同步未完成：" + str(exc))
        return {"message": f"生成 {generated} 句，复用 {skipped} 句" + ("；已自动同步混剪" if synced else ""),
                "generated": generated, "skipped": skipped, "failures": failures, "projects": synced}

    return manager._start(user_id, project_id, "AI配音", params, worker)
