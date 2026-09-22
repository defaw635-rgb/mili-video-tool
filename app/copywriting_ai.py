from __future__ import annotations

import os
from dataclasses import dataclass

import httpx


class AIProviderError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AIProviderInfo:
    name: str
    model: str
    available: bool
    message: str


class AIProvider:
    def info(self) -> AIProviderInfo:
        raise NotImplementedError

    def rewrite(self, text: str, *, style: str, audience: str) -> str:
        raise NotImplementedError


def _prompt(text: str, style: str, audience: str) -> str:
    target_length = len("".join(str(text or "").split()))
    return (
        "你是资深中文短视频口播编导。请对文案进行高差异改写，而不是只替换几个近义词。\n"
        f"语言风格：{style or '生活化、亲切自然'}\n"
        f"目标受众：{audience or '普通消费者'}\n"
        "硬性要求：\n"
        "1. 保留原意、事实、产品信息和核心卖点，不虚构承诺；\n"
        "2. 必须重构句式、措辞、语序和口播节奏，避免与原文出现连续大段相同表达；\n"
        "3. 可以更换切入角度、开头和收尾，但不能漏掉核心信息；\n"
        "4. 表达自然口语化，不能输出标题、编号、引号、解释或改写说明；\n"
        f"5. 原文约 {target_length} 字，严格执行上面的长度要求，只返回可直接配音的一段正文。\n"
        "6. 原文没提到的产品、人物、功能、场景、数据一律禁止添加；拿不准时宁可保守改写。\n"
        f"原文：{text.strip()}"
    )


class OpenAICompatibleProvider(AIProvider):
    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def info(self) -> AIProviderInfo:
        configured = bool(self.base_url and self.model)
        return AIProviderInfo("OpenAI Compatible", self.model, configured, "已配置" if configured else "AI 配置不完整")

    def rewrite(self, text: str, *, style: str, audience: str) -> str:
        if not self.info().available:
            raise AIProviderError(self.info().message)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json={
                    "model": self.model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "你是严格忠实的中文改写器。只能改写用户提供的原文，禁止补充原文不存在的事实、产品、功能、人物、场景和数字。",
                        },
                        {"role": "user", "content": _prompt(text, style, audience)},
                    ],
                    "temperature": 0.82,
                    "top_p": 0.92,
                    "frequency_penalty": 0.45,
                },
                timeout=90,
            )
            response.raise_for_status()
            value = response.json()["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            raise AIProviderError(f"AI 改写请求失败：{exc}") from exc
        if not value:
            raise AIProviderError("AI 返回了空内容，原文未被修改。")
        return value


class OllamaProvider(AIProvider):
    def __init__(self, base_url: str, model: str):
        self.base_url = base_url.rstrip("/")
        self.model = model

    def info(self) -> AIProviderInfo:
        if not self.base_url or not self.model:
            return AIProviderInfo("Ollama", self.model, False, "未配置本地模型")
        try:
            response = httpx.get(f"{self.base_url}/api/tags", timeout=3)
            response.raise_for_status()
            names = {str(item.get("name") or "") for item in response.json().get("models", [])}
            available = self.model in names or any(name.split(":", 1)[0] == self.model for name in names)
            return AIProviderInfo("Ollama", self.model, available, "本地模型可用" if available else f"本地模型尚未下载：{self.model}")
        except Exception as exc:
            return AIProviderInfo("Ollama", self.model, False, f"Ollama 未运行：{exc}")

    def rewrite(self, text: str, *, style: str, audience: str) -> str:
        if not self.info().available:
            raise AIProviderError(self.info().message)
        try:
            response = httpx.post(
                f"{self.base_url}/api/generate",
                json={
                    "model": self.model,
                    "system": "你是严格忠实的中文改写器。只能改写原文，禁止补充原文不存在的事实、产品、功能、人物、场景和数字。输出必须满足长度要求并且只包含改写正文。",
                    "prompt": _prompt(text, style, audience),
                    "stream": False,
                    "options": {
                        "temperature": 0.82,
                        "top_p": 0.92,
                        "repeat_penalty": 1.16,
                    },
                },
                timeout=180,
            )
            response.raise_for_status()
            value = str(response.json().get("response") or "").strip()
        except Exception as exc:
            raise AIProviderError(f"本地 AI 改写失败：{exc}") from exc
        if not value:
            raise AIProviderError("本地 AI 返回了空内容，原文未被修改。")
        return value


class UnconfiguredProvider(AIProvider):
    def info(self) -> AIProviderInfo:
        return AIProviderInfo("未配置", "", False, "尚未配置 AI 服务；可继续手工编辑，配置后再执行自动改写。")

    def rewrite(self, text: str, *, style: str, audience: str) -> str:
        raise AIProviderError(self.info().message)


def build_ai_provider() -> AIProvider:
    ollama_model = os.getenv("SMARTCUT_OLLAMA_MODEL", "").strip()
    if ollama_model:
        return OllamaProvider(os.getenv("SMARTCUT_OLLAMA_URL", "http://127.0.0.1:11434"), ollama_model)
    base_url = os.getenv("SMARTCUT_AI_BASE_URL", "").strip()
    model = os.getenv("SMARTCUT_AI_MODEL", "").strip()
    if base_url and model:
        return OpenAICompatibleProvider(base_url, os.getenv("SMARTCUT_AI_API_KEY", ""), model)
    return UnconfiguredProvider()
