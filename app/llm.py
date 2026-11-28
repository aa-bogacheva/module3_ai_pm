"""llm.py — клиент Yandex AI Studio через OpenAI-совместимый API.

Ключ берётся только из переменных окружения (.env) и нигде не логируется.
Реализация повторяет проверенный в предыдущих модулях паттерн подключения.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from openai import OpenAI

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://ai.api.cloud.yandex.net/v1"
DEFAULT_TEMPERATURE = 0.2
DEFAULT_MAX_TOKENS = 2400
REQUEST_TIMEOUT_SECONDS = 90
MAX_RETRIES = 2

# .env лежит в корне репозитория (module3_ai_pm/.env) — грузим его явно,
# чтобы конфигурация не зависела от того, из какой папки запущен сервер.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(_REPO_ROOT, ".env"))


def llm_configured() -> bool:
    return bool(os.getenv("YANDEX_API_KEY")) and bool(os.getenv("YANDEX_MODEL_URI"))


def model_name() -> str:
    return os.getenv("YANDEX_MODEL_URI", "(не задана)")


def chat(messages: list[dict]) -> tuple[str, dict]:
    """Одно обращение к модели. Возвращает (текст ответа, метаданные без секретов)."""
    if not llm_configured():
        raise RuntimeError(
            "Модель не настроена: задайте YANDEX_API_KEY и YANDEX_MODEL_URI в app/.env "
            "(см. .env.example)."
        )
    client = OpenAI(
        api_key=os.environ["YANDEX_API_KEY"],
        base_url=os.getenv("YANDEX_BASE_URL", DEFAULT_BASE_URL),
        timeout=REQUEST_TIMEOUT_SECONDS,
        max_retries=MAX_RETRIES,
    )
    response = client.chat.completions.create(
        model=os.environ["YANDEX_MODEL_URI"],
        messages=messages,
        temperature=float(os.getenv("YANDEX_TEMPERATURE", DEFAULT_TEMPERATURE)),
        max_tokens=int(os.getenv("YANDEX_MAX_TOKENS", DEFAULT_MAX_TOKENS)),
    )
    choice = response.choices[0]
    meta = {
        "model": os.environ["YANDEX_MODEL_URI"],
        "finish_reason": getattr(choice, "finish_reason", None),
        "usage": {
            "prompt_tokens": getattr(getattr(response, "usage", None), "prompt_tokens", None),
            "completion_tokens": getattr(getattr(response, "usage", None), "completion_tokens", None),
        },
    }
    logger.info("model responded: finish=%s", choice.finish_reason)
    return choice.message.content or "", meta
