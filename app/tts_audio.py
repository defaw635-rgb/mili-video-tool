from __future__ import annotations

import array
import math
import os
import subprocess
import tempfile
import wave
from pathlib import Path


class AudioProcessor:
    def __init__(self, ffmpeg: Path, config: dict):
        self.ffmpeg, self.config = Path(ffmpeg), config

    def convert(self, source: Path, target: Path, sample_rate: int = 48000):
        target.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run([str(self.ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-vn", "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(target)], capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=120)
        if result.returncode:
            raise ValueError("音频无法读取，请使用有效的 WAV、MP3 或 M4A 文件。")

    @staticmethod
    def read(path: Path):
        with wave.open(str(path), "rb") as stream:
            if stream.getnchannels() != 1 or stream.getsampwidth() != 2:
                raise ValueError("音频必须为单声道 PCM16。")
            return array.array("h", stream.readframes(stream.getnframes())), stream.getframerate()

    @staticmethod
    def write(path: Path, samples, rate):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.stem + ".pending.wav")
        with wave.open(str(temporary), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes(array.array("h", samples).tobytes())
        os.replace(temporary, path)

    def inspect_reference(self, path: Path):
        samples, rate = self.read(path)
        duration = len(samples) / rate
        if not 2 <= duration <= 30:
            raise ValueError("参考音频请控制在 2～30 秒，推荐 5～15 秒。")
        peak = max((abs(x) for x in samples), default=0)
        rms = math.sqrt(sum(x*x for x in samples) / max(1, len(samples)))
        if rms < 20:
            raise ValueError("参考音频为空或音量过低，请换一段清晰的说话录音。")
        clipping = sum(abs(x) >= 32700 for x in samples) / len(samples)
        warnings = []
        if clipping > 0.001:
            warnings.append("参考音频有明显削波，建议使用音量更合适的录音。")
        if rms < 180:
            warnings.append("参考音频音量偏低，可能降低克隆效果。")
        return {"duration": round(duration, 3), "peak": peak / 32768, "clipping_ratio": clipping, "warnings": warnings}

    def process(self, raw: Path, output: Path, gap_ms: int = 150) -> dict:
        rate = int(self.config["sample_rate"])
        with tempfile.TemporaryDirectory(dir=str(raw.parent), prefix="pcm_") as name:
            converted = Path(name) / "pcm.wav"
            self.convert(raw, converted, rate)
            samples, rate = self.read(converted)
        block = max(1, rate // 100)
        threshold = 32768 * 10 ** (float(self.config["silence_db"]) / 20)
        voiced = [i for i in range(0, len(samples), block)
                  if math.sqrt(sum(x*x for x in samples[i:i+block]) / max(1, len(samples[i:i+block]))) > threshold]
        if not voiced:
            raise ValueError("生成的音频没有可辨识声音，请重试当前句。")
        start = max(0, voiced[0] - int(rate * .025))
        release = int(rate * int(self.config["natural_release_ms"]) / 1000)
        end = min(len(samples), voiced[-1] + block + release)
        # Preserve every sample inside speech and natural decay. No fades or noise reduction.
        speech = samples[start:end]
        active = [x for x in speech if abs(x) > threshold]
        rms = math.sqrt(sum(x*x for x in active) / max(1, len(active)))
        peak = max(abs(x) for x in speech)
        gain = min(10 ** (float(self.config["max_gain_db"]) / 20),
                   (32768 * 10 ** (float(self.config["target_rms_db"]) / 20)) / max(rms, 1),
                   (32768 * 10 ** (float(self.config["peak_db"]) / 20)) / max(peak, 1))
        processed = array.array("h", (int(x * gain) for x in speech))
        speech_frames = len(processed)
        processed.extend([0] * round(rate * gap_ms / 1000))
        self.write(output, processed, rate)
        return {"duration": len(processed)/rate, "speech_frames": speech_frames, "sample_rate": rate,
                "gap_ms": gap_ms, "gain_db": round(20 * math.log10(max(gain, 1e-9)), 2), "raw_path": str(raw),
                "audio_path": str(output), "postprocess_version": 1}

    def merge(self, items: list[dict], target: Path, gap_ms: int):
        joined = array.array("h")
        rate = int(self.config["sample_rate"])
        for index, item in enumerate(items):
            samples, current_rate = self.read(Path(item["audio_path"]))
            if current_rate != rate:
                raise ValueError("片段采样率不一致，请重新生成不兼容片段。")
            frames = int(item.get("speech_frames", len(samples)))
            joined.extend(samples[:frames])
            if index < len(items) - 1:
                joined.extend([0] * round(rate * gap_ms / 1000))
        joined.extend([0] * round(rate * gap_ms / 1000))
        self.write(target, joined, rate)
        return len(joined) / rate
