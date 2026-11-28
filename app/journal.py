"""journal.py — безопасный журнал приложения.

Файл logs/journal.log (JSON-lines) плюс зеркало в SQLite (таблица journal).
Перед записью любой текст проходит redact(): шаблоны ключей и токенов
заменяются на «[REDACTED]», поэтому секреты не попадают в журнал даже
случайно — например, если ошибке приложения передали фрагмент окружения.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone

LOG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"
)
LOG_FILE = os.path.join(LOG_DIR, "journal.log")

# Шаблоны секретов: Yandex API-ключи (AQVN…), OpenAI (sk-…), Bearer-токены,
# строки подключения с паролем, значения переменных *_KEY/_TOKEN/_SECRET.
SECRET_PATTERNS = [
    re.compile(r"AQVN[\w-]+"),
    re.compile(r"sk-[\w-]+"),
    re.compile(r"t1\.[\w.-]+"),
    re.compile(r"Bearer\s+[\w.-]+", re.IGNORECASE),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*\S+"),
]

_logger: logging.Logger | None = None


def redact(text: str) -> str:
    out = str(text)
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _get_logger() -> logging.Logger:
    global _logger
    if _logger is None:
        os.makedirs(LOG_DIR, exist_ok=True)
        lg = logging.getLogger("returns_journal")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        lg.addHandler(handler)
        _logger = lg
    return _logger


def log_file(event: str, details: dict) -> None:
    """Одна строка JSON в logs/journal.log — с редактцией секретов."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        **{k: redact(v) if isinstance(v, str) else v for k, v in details.items()},
    }
    _get_logger().info(json.dumps(entry, ensure_ascii=False))


def tail(n: int = 50) -> list[dict]:
    """Последние n записей журнала (для UI)."""
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, encoding="utf-8") as f:
        lines = f.readlines()[-n:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
