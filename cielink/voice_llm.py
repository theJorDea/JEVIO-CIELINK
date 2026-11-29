"""Optional conversational LLM used only for unstructured voice turns."""

from __future__ import annotations

import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class VoiceLLMError(RuntimeError):
    pass


_COMMITMENTS = re.compile(
    r'\d|\b(?:рубл\w*|копе\w*|скидк\w*|бесплат\w*|гарантир\w*|'
    r'оформил\w*|сохранил\w*|назначил\w*|записал\w*|проверил\w*|'
    r'(?:покрытие|подключение) (?:есть|доступно|подтверждено)|заявк[ау] (?:принят[аы]?|оформлен[аы]?)|'
    r'мастер (?:приедет|позвонит)|имя|имени|фамили\w*|отчеств\w*|зовут|представьтесь|'
    r'как (?:я могу |можно )?к вам обращаться|на кого (?:записать|оформить))\b', re.I
)


class VoiceLLM:
    def __init__(self, *, provider: str, model: str, base_url: str, api_key: str | None, timeout: float):
        self.provider = provider
        self.model = model
        self.url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    @staticmethod
    def configured_provider() -> str:
        return (os.getenv("CIELINK_LLM_PROVIDER") or os.getenv("CIELINK_LLM") or "rules").strip().lower()

    @classmethod
    def from_env(cls) -> VoiceLLM | None:
        provider = cls.configured_provider()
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
        if provider == "polza":
            key = os.getenv("POLZA_API_KEY") or os.getenv("CIELINK_ADVISOR_POLZA_API_KEY")
            if not key:
                return None
            return cls(
                provider=provider,
                model=os.getenv("CIELINK_LLM_MODEL", "openai/gpt-6-luna"),
                base_url="https://polza.ai/api/v1/chat/completions",
                api_key=key,
                timeout=float(os.getenv("CIELINK_LLM_TIMEOUT", "2.0")),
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

    @staticmethod
    def valid_social_reply(text: str) -> bool:
        return isinstance(text, str) and 0 < len(text.strip()) <= 400 and not _COMMITMENTS.search(text)

    def respond(self, text: str, *, context: str, history: list[dict[str, str]]) -> str:
        system = (
            "Ты живой голосовой помощник провайдера SkyNet. Отвечай по-русски естественно, "
            "коротко, без канцелярита и без шаблонных приветствий. Отреагируй именно на "
            "последнюю реплику клиента с учётом этапа и предыдущих ответов. Можно объяснить, кто "
            "ты, поддержать сомнение или задать один уместный вопрос. Помогай с новым подключением, "
            "выбором тарифа и роутера. Имя для заявки не требуется. Не собирай персональные данные. "
            "Не обещай техническую поддержку. Не повторяй прошлый "
            "ответ. Адрес, покрытие, тарифы, цены, заявки и действия определяются правилами "
            "сервера. Не выдумывай их и не утверждай, что что-то проверено. "
            f"Текущее состояние сервера: {context}"
        )
        messages = [{"role": "system", "content": system}, *history[-8:], {"role": "user", "content": text}]
        return self._complete(messages, tokens=100, timeout=self.timeout)

    def offer_topic(self, question: str, *, timeout: float) -> str:
        """Select a read-only fact. Model output is never a customer-facing answer or CRM action."""
        instruction = (
            "Клиент обсуждает уже выбранный домашний тариф. Какой проверенный факт отвечает на вопрос? "
            "Верни ровно одну метку: speed (скорость линии), recurring (абонентская плата), "
            "after_promo (плата после акции), upfront (полная сумма при подключении) или other "
            "(всё остальное, в том числе действия, выбор, согласие, смена адреса или несколько разных вопросов)."
        )
        return self._complete([{"role": "system", "content": instruction},
                               {"role": "user", "content": question}], tokens=12, timeout=timeout)

    def _complete(self, messages, *, tokens: int, timeout: float) -> str:
        if self.provider == "ollama":
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": False,
                "keep_alive": os.getenv("CIELINK_LLM_KEEP_ALIVE", "10m"),
                "options": {"temperature": 0.7, "num_predict": tokens, "num_ctx": int(os.getenv("CIELINK_LLM_CONTEXT", "4096"))},
            }
        else:
            payload = {"model": self.model, "messages": messages, "temperature": 0.7, "max_tokens": tokens, "stream": False}
            if self.provider == "polza":
                payload.pop("temperature")
                payload["reasoning"] = {"effort": "none"}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            with urlopen(Request(self.url, data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers, method="POST"), timeout=timeout) as response:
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
