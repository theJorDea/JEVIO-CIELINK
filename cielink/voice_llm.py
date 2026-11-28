"""Optional conversational LLM used only for unstructured voice turns."""

from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class VoiceLLMError(RuntimeError):
    pass


class VoiceLLM:
    def __init__(self, *, provider: str, model: str, base_url: str, api_key: str | None, timeout: float):
        self.provider = provider
        self.model = model
        self.url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> VoiceLLM | None:
        provider = os.getenv("CIELINK_LLM_PROVIDER", "none").strip().lower()
        if provider == "none":
            return None
        if provider == "ollama":
            return cls(
                provider=provider,
                model=os.getenv("CIELINK_LLM_MODEL", "qwen3:4b"),
                base_url=os.getenv("CIELINK_LLM_BASE_URL", "http://127.0.0.1:11434/api/chat"),
                api_key=None,
                timeout=float(os.getenv("CIELINK_LLM_TIMEOUT", "20")),
            )
        if provider == "openai-compatible":
            key = os.getenv("CIELINK_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
            if not key:
                return None
            return cls(
                provider=provider,
                model=os.getenv("CIELINK_LLM_MODEL", "gpt-4o-mini"),
                base_url=os.getenv("CIELINK_LLM_BASE_URL", "https://api.openai.com/v1/chat/completions"),
                api_key=key,
                timeout=float(os.getenv("CIELINK_LLM_TIMEOUT", "20")),
            )
        return None

    def respond(self, text: str, *, context: str, history: list[dict[str, str]]) -> str:
        system = (
            "Ты живой голосовой помощник провайдера SkyNet. Отвечай по-русски естественно, "
            "коротко, без канцелярита и без шаблонных приветствий. Отреагируй именно на "
            "последнюю реплику клиента. Можно спокойно ответить на грубость, объяснить кто "
            "ты, поддержать сомнение или задать один уместный вопрос. Не повторяй прошлый "
            "ответ. Адрес, покрытие, тарифы, цены, заявки и действия определяются правилами "
            "сервера. Не выдумывай их и не утверждай, что что-то проверено. "
            f"Текущее состояние сервера: {context}"
        )
        messages = [{"role": "system", "content": system}, *history[-8:], {"role": "user", "content": text}]
        if self.provider == "ollama":
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": False,
                "keep_alive": os.getenv("CIELINK_LLM_KEEP_ALIVE", "10m"),
                "options": {"temperature": 0.7, "num_predict": 100, "num_ctx": int(os.getenv("CIELINK_LLM_CONTEXT", "4096"))},
            }
        else:
            payload = {"model": self.model, "messages": messages, "temperature": 0.7, "max_tokens": 100, "stream": False}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            with urlopen(Request(self.url, data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers, method="POST"), timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise VoiceLLMError(str(exc)) from exc
        try:
            content = result["message"]["content"] if self.provider == "ollama" else result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VoiceLLMError("LLM response does not contain assistant text") from exc
        if not isinstance(content, str) or not content.strip():
            raise VoiceLLMError("LLM returned an empty response")
        return content.strip()
