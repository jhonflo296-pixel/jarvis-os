"""Executor-scoped proof that a single-use R2 grant was consumed."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from jarvis.core.contracts import canonical_params_sha256

_current: ContextVar[tuple[str, str] | None] = ContextVar("nova_r2_context", default=None)


@contextmanager
def consumed_r2_scope(tool_name: str, arguments: dict[str, Any], granted: bool):
    token = _current.set((tool_name, canonical_params_sha256(arguments)) if granted else None)
    try:
        yield
    finally:
        _current.reset(token)


def has_consumed_r2_scope(tool_name: str, arguments: dict[str, Any]) -> bool:
    return _current.get() == (tool_name, canonical_params_sha256(arguments))
