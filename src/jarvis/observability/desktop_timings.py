"""Lightweight JSONL per-stage timing logger for desktop automation (measurement only)."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jarvis.observability.logging import redact_dict

_TIMING_LOCK = threading.Lock()
_DEFAULT_LOG_PATH = Path("logs") / "desktop_timings.jsonl"
STAGE_NAMES: tuple[str, ...] = ("input", "localization", "model", "action", "verification")


def resolve_desktop_timings_path(log_path: Path | str | None = None) -> Path:
    if log_path is not None:
        return Path(log_path)
    env_path = str(os.environ.get("NOVA_DESKTOP_TIMINGS_LOG") or "").strip()
    if env_path:
        return Path(env_path)
    return _DEFAULT_LOG_PATH


def record_desktop_stage_timing(
    *,
    session_id: str,
    step: int,
    action: str,
    status: str,
    stages_ms: dict[str, float],
    window_title: str = "",
    screen_changed: bool | None = None,
    model_source: str = "",
    error_code: str = "",
    dry_run: bool = False,
    log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Appends one redacted JSONL timing record for a desktop control step. Never raises."""
    clean_stages: dict[str, float] = {}
    for name in STAGE_NAMES:
        raw = stages_ms.get(name, 0.0)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = 0.0
        clean_stages[name] = round(max(0.0, val), 2)
    total_ms = round(sum(clean_stages.values()), 2)

    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": str(session_id or ""),
        "step": int(step),
        "action": str(action or ""),
        "status": str(status or ""),
        "window_title": str(window_title or "")[:120],
        "screen_changed": screen_changed,
        "model_source": str(model_source or ""),
        "error_code": str(error_code or ""),
        "dry_run": bool(dry_run),
        "stages_ms": clean_stages,
        "total_ms": total_ms,
    }
    safe_record = redact_dict(record)
    env_path = str(os.environ.get("NOVA_DESKTOP_TIMINGS_LOG") or "").strip()
    if log_path is None and not env_path and os.environ.get("PYTEST_CURRENT_TEST"):
        return safe_record
    target = resolve_desktop_timings_path(log_path)
    try:
        line = json.dumps(safe_record, ensure_ascii=False)
        with _TIMING_LOCK:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass
    return safe_record
