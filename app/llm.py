"""Клиент LLM через OpenAI-совместимый API (Ollama, vLLM, LM Studio, llama.cpp server)."""
from __future__ import annotations

import json
import re

import httpx

THINK_RE = re.compile(r"<think>.*?</think>", re.S)


class LLMError(Exception):
    pass


class LLMClient:
    def __init__(self, cfg: dict):
        self.base_url = (cfg.get("base_url") or "").rstrip("/")
        self.model = cfg.get("model") or ""
        self.api_key = cfg.get("api_key") or ""
        self.temperature = float(cfg.get("temperature", 0.3))
        self.max_tokens = int(cfg.get("max_tokens", 700))
        self.timeout = float(cfg.get("timeout", 120))
        self.json_mode = bool(cfg.get("json_mode", True))
        self.disable_thinking = bool(cfg.get("disable_thinking", True))
        if not self.base_url or not self.model:
            raise LLMError("Не задан адрес или модель LLM")

    def chat(self, messages: list[dict], json_mode: bool | None = None) -> str:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if self.json_mode if json_mode is None else json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.disable_thinking:
            # vLLM / SGLang читают chat_template_kwargs, Ollama — think / reasoning_effort.
            payload["chat_template_kwargs"] = {"enable_thinking": False}
            payload["think"] = False
            payload["reasoning_effort"] = "none"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", json=payload, headers=headers, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise LLMError(f"LLM недоступна: {e}") from e
        if r.status_code >= 400:
            raise LLMError(f"LLM ответила {r.status_code}: {r.text[:400]}")
        try:
            content = r.json()["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError) as e:
            raise LLMError(f"Некорректный ответ LLM: {r.text[:400]}") from e
        return THINK_RE.sub("", content).strip()


def extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("В ответе нет JSON")
        data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("JSON не является объектом")
    return data
