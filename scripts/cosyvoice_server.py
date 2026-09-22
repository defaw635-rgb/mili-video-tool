from __future__ import annotations

import gc
import io
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.tts_config import ensure_config, config_path

CONFIG = ensure_config()
if CONFIG["device"] == "cpu":
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
source = config_path(CONFIG, "source_path")
sys.path[:0] = [str(source), str(source / "third_party" / "Matcha-TTS")]

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field


class PrivateLogs(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        if "synthesis text" in message or "prompt text" in message:
            record.msg, record.args = "TTS inference (text omitted)", ()
        return True


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
for handler in logging.getLogger().handlers:
    handler.addFilter(PrivateLogs())


class Engine:
    def __init__(self):
        self.model = None
        self.status = "loading"
        self.message = "CosyVoice 3 模型加载中…"
        self.device, self.cuda = "—", False
        self.lock = threading.Lock()
        self.load_count = 0

    def load(self):
        with self.lock:
            if self.model is not None:
                return
            self.status, self.message = "loading", "CosyVoice 3 模型加载中…"
            try:
                import torch
                torch.set_num_threads(4)
                self.cuda = torch.cuda.is_available()
                self.device = torch.cuda.get_device_name(0) if self.cuda else "CPU"
                path = config_path(CONFIG, "model_path")
                required = ["cosyvoice3.yaml", "llm.pt", "flow.pt", "hift.pt", "speech_tokenizer_v3.onnx", "campplus.onnx"]
                if not all((path / name).is_file() for name in required):
                    self.status, self.message = "not_installed", "模型未安装完整，请点击下载模型。"
                    return
                from cosyvoice.cli.cosyvoice import AutoModel
                self.model = AutoModel(model_dir=str(path), load_trt=False, load_vllm=False,
                                       fp16=bool(CONFIG["fp16"] and self.cuda))
                self.load_count += 1
                self.status = "ready"
                self.message = "本地配音服务已就绪" if self.cuda else "当前使用 CPU 配音，生成速度可能较慢。"
                logging.info("CosyVoice ready device=%s load_count=%d", self.device, self.load_count)
            except Exception:
                self.status, self.message = "load_failed", "CosyVoice 模型加载失败，请检查环境或查看本地 TTS 日志。"
                logging.exception("model load failed")

    def profile(self, voice_id):
        if not re.fullmatch(r"[a-f0-9]{32}", voice_id):
            raise HTTPException(400, "音色 ID 无效。")
        folder = config_path(CONFIG, "voice_path") / voice_id
        try:
            profile = json.loads((folder / "voice.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "音色不存在。")
        if profile.get("deleted") or not profile.get("authorized"):
            raise HTTPException(400, "该音色不可用或尚未确认授权。")
        return folder, profile

    def cache_voice(self, voice_id):
        import torch
        folder, profile = self.profile(voice_id)
        if voice_id not in self.model.frontend.spk2info:
            cache = folder / "speaker.pt"
            if cache.is_file():
                self.model.frontend.spk2info[voice_id] = torch.load(cache, map_location=self.model.frontend.device, weights_only=True)
            else:
                self.model.add_zero_shot_spk("You are a helpful assistant.<|endofprompt|>" + profile["reference_text"],
                    str(folder / "reference.wav"), voice_id)
                # Persist the official speaker cache separately from immutable model weights.
                info = {key: value.detach().cpu() if isinstance(value, torch.Tensor) else value
                        for key, value in self.model.frontend.spk2info[voice_id].items()}
                torch.save(info, folder / "speaker.tmp")
                os.replace(folder / "speaker.tmp", cache)
        return folder, profile


engine = Engine()
app = FastAPI(docs_url=None, redoc_url=None)


def authorize(token):
    import secrets
    if not token or not secrets.compare_digest(token, CONFIG["token"]):
        raise HTTPException(403, "仅允许本地 SmartCUT 调用。")


class Synthesis(BaseModel):
    voice_id: str
    text: str = Field(min_length=1, max_length=5000)
    speed: float = Field(default=1, ge=0.85, le=1.20)
    seed: int = Field(default=42, ge=0, le=2147483647)
    instruct: str = Field(default="", max_length=400)


@app.get("/health")
def health():
    result = {"status": engine.status, "engine": "cosyvoice", "model": CONFIG["model_id"], "device": engine.device,
              "cuda": engine.cuda, "loaded": engine.model is not None, "version": "smartcut-cosyvoice-1",
              "load_count": engine.load_count, "instance": str(ROOT), "message": engine.message, "port": CONFIG["port"]}
    if engine.cuda:
        try:
            import torch
            free, total = torch.cuda.mem_get_info()
            result.update(free_vram_mb=free // 1048576, total_vram_mb=total // 1048576)
        except Exception:
            pass
    return result


@app.post("/load")
def load(x_tts_token: str = Header(default="")):
    authorize(x_tts_token)
    if engine.status not in {"loading", "busy", "ready"}:
        threading.Thread(target=engine.load, daemon=True).start()
    return health()


@app.post("/clone/{voice_id}")
def clone(voice_id: str, x_tts_token: str = Header(default="")):
    authorize(x_tts_token)
    if engine.model is None:
        raise HTTPException(503, engine.message)
    if not engine.lock.acquire(blocking=False):
        raise HTTPException(409, "配音服务正在生成，请稍后创建音色。")
    try:
        engine.cache_voice(voice_id)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception:
        logging.exception("clone failed voice_id=%s", voice_id)
        raise HTTPException(400, "参考音频无法提取音色，请检查时长、清晰度和参考原文。")
    finally:
        engine.lock.release()


@app.post("/synthesize")
def synthesize(payload: Synthesis, x_tts_token: str = Header(default="")):
    authorize(x_tts_token)
    if engine.model is None:
        raise HTTPException(503, engine.message)
    if not engine.lock.acquire(blocking=False):
        raise HTTPException(409, "配音服务正在生成，请稍后重试。")
    engine.status = "busy"
    try:
        import torch
        import numpy as np
        import random
        import soundfile as sf
        random.seed(payload.seed)
        np.random.seed(payload.seed)
        torch.manual_seed(payload.seed)
        engine.cache_voice(payload.voice_id)
        # Natural default uses the transcript-aware official zero-shot speaker cache.
        # Instruct mode has a separate cache key because frontend_instruct2 reuses prompt_text.
        if payload.instruct:
            folder, profile = engine.profile(payload.voice_id)
            import hashlib
            key = payload.voice_id + "_" + hashlib.sha256(payload.instruct.encode()).hexdigest()[:12]
            if key not in engine.model.frontend.spk2info:
                info = dict(engine.model.frontend.spk2info[payload.voice_id])
                prompt, length = engine.model.frontend._extract_text_token(
                    "You are a helpful assistant. " + payload.instruct + "<|endofprompt|>")
                info.update(prompt_text=prompt, prompt_text_len=length)
                engine.model.frontend.spk2info[key] = info
            generator = engine.model.inference_instruct2(payload.text, "", "", zero_shot_spk_id=key,
                stream=False, speed=payload.speed, text_frontend=False)
        else:
            generator = engine.model.inference_zero_shot(payload.text, "", "", zero_shot_spk_id=payload.voice_id,
                stream=False, speed=payload.speed, text_frontend=False)
        pieces = [part["tts_speech"].detach().cpu() for part in generator]
        if not pieces:
            raise RuntimeError("empty result")
        samples = torch.cat(pieces, dim=1).squeeze().numpy()
        output = io.BytesIO()
        sf.write(output, samples, engine.model.sample_rate, format="WAV", subtype="PCM_16")
        return Response(output.getvalue(), media_type="audio/wav")
    except HTTPException:
        raise
    except Exception as exc:
        logging.exception("synthesis failed voice_id=%s", payload.voice_id)
        gc.collect()
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if isinstance(exc, torch.cuda.OutOfMemoryError) or "out of memory" in str(exc).lower():
            raise HTTPException(507, "显存不足，配音任务已停止，可降低并发后重试。")
        raise HTTPException(500, "本地配音生成失败，已保留完成的片段，请重试当前句。")
    finally:
        engine.status = "ready"
        engine.lock.release()


@app.post("/unload")
def unload(x_tts_token: str = Header(default="")):
    authorize(x_tts_token)
    if not engine.lock.acquire(blocking=False):
        raise HTTPException(409, "生成中不能卸载模型。")
    try:
        engine.model = None
        gc.collect()
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        engine.status, engine.message = "unloaded", "模型已卸载，可重新加载。"
        return health()
    finally:
        engine.lock.release()


if __name__ == "__main__":
    import uvicorn
    threading.Thread(target=engine.load, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=int(CONFIG["port"]), log_level="warning")
