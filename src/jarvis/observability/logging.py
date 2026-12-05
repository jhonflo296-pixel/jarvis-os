from __future__ import annotations

import json
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_SECRET_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9\-_]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9\-_.=]{10,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(x-goog-api-key['\":\s=]+)[^\s,'\"\}]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(password|secret|api_key|token)(['\":\s=]+)([^\s,'\"\}]{4,})"), r"\1\2[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    out = text or ""
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def redact_dict(data: Any) -> Any:
    if isinstance(data, dict):
        res: dict[str, Any] = {}
        for k, v in data.items():
            kl = str(k).lower()
            if any(s in kl for s in ("api_key", "secret", "password", "token", "credential", "authorization")):
                res[k] = "[REDACTED]"
            else:
                res[k] = redact_dict(v)
        return res
    if isinstance(data, list):
        return [redact_dict(x) for x in data]
    if isinstance(data, str):
        return redact_secrets(data)
    return data


class RedactingJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_secrets(record.getMessage()),
        }
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict):
            payload["data"] = redact_dict(extra)
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(log_file: Path, level: str = "INFO") -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("jarvis")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(RedactingJsonFormatter())
    logger.addHandler(fh)
    return logger
