"""Exact local ordinary-list reorder grammar; no generic drag targets."""
from __future__ import annotations

import re

from jarvis.tools.local_approved_action import ORDINARY_TITLE, PROTECTED_CONTEXT
from jarvis.tools.local_controls import _PROTECTED


def is_local_reorder_request(goal: str) -> bool:
    return bool(re.match(r"(?i)^En la ventana «", str(goal or "").strip()) and re.search(r"(?i), arrastra\b", str(goal or "")))


def parse_local_reorder(goal: str) -> dict[str, str] | None:
    m = re.fullmatch(r'(?i)En la ventana «([^»;\r\n]{1,80})», arrastra «([\wÀ-ÿ ]{1,40})» al primer lugar de la lista «([\wÀ-ÿ ]{1,40})»[.!]?', str(goal or "").strip())
    if not m:
        return None
    title, source, label = (x.strip() for x in m.groups())
    if not ORDINARY_TITLE.search(title) or any(not x or PROTECTED_CONTEXT.search(x) or _PROTECTED.search(x) for x in (title, source, label)):
        return None
    return {"role": "ListReorder", "window_title": title, "label": label, "value": source}
