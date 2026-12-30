"""Persistent store for user application preferences."""

from __future__ import annotations

import json
from pathlib import Path

_MAX_KEY_LEN = 64
_MAX_VALUE_LEN = 240


def _normalize_key(key: str) -> str:
    return str(key or "").strip().lower()[:_MAX_KEY_LEN]


def _normalize_value(value: str) -> str:
    return str(value or "").strip()[:_MAX_VALUE_LEN]


class AppPreferencesStore:
    """Thread-safe-friendly JSON store for lightweight app preferences."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._prefs: dict[str, str] = {}
        if self._path is not None:
            self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict):
            return
        cleaned: dict[str, str] = {}
        for k, v in raw.items():
            norm_k = _normalize_key(k)
            if not norm_k:
                continue
            cleaned[norm_k] = _normalize_value(v)
        self._prefs = cleaned

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(self._prefs, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def set_preference(self, key: str, value: str) -> dict[str, str]:
        norm_k = _normalize_key(key)
        norm_v = _normalize_value(value)
        if not norm_k:
            return dict(self._prefs)
        self._prefs[norm_k] = norm_v
        self._save()
        return dict(self._prefs)

    def get_preference(self, key: str, default: str = "") -> str:
        norm_k = _normalize_key(key)
        if not norm_k:
            return default
        return self._prefs.get(norm_k, default)

    def remove_preference(self, key: str) -> bool:
        norm_k = _normalize_key(key)
        if not norm_k or norm_k not in self._prefs:
            return False
        del self._prefs[norm_k]
        self._save()
        return True

    def all_preferences(self) -> dict[str, str]:
        return dict(self._prefs)

    def format_summary(self, limit: int = 8) -> str:
        if not self._prefs or limit <= 0:
            return ""
        items = list(self._prefs.items())[:limit]
        return "; ".join(f"{k}={v}" for k, v in items)
