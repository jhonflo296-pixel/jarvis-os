"""Exact ordinary date/time fields; never adjustment of the system clock."""
from __future__ import annotations

import itertools
import re
from datetime import date, time

from jarvis.tools.local_controls import _PROTECTED

TEMPORAL_PROTECTED = re.compile(r"(?i)(sistema|reloj|zona horaria|time\s*zone|system clock|date and time|fecha y hora|configuraci[oó]n|settings|reserv|booking|cita|appointment|agenda|vencimiento|deadline|factura|invoice|transferencia|transfer|payment|contrase|login)")


def is_local_temporal_request(goal: str) -> bool:
    return bool(re.match(r"(?i)^Establece la (fecha|hora) del campo\b", str(goal or "").strip()))


def parse_temporal_value(role: str, value: str) -> tuple[int, ...] | None:
    try:
        if role == "DateField" and re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", value):
            d, m, y = map(int, value.split("/"))
            if 1900 <= y <= 2100:
                date(y, m, d)
                return d, m, y
        if role == "TimeField" and re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
            h, m = map(int, value.split(":"))
            time(h, m)
            return h, m
    except ValueError:
        pass
    return None


def parse_local_temporal_goal(goal: str) -> dict[str, str] | None:
    m = re.fullmatch(r'(?i)Establece la (fecha|hora) del campo «([\wÀ-ÿ ]{1,40})» en ([0-9/:]{5,10})[.!]?', str(goal or "").strip())
    if not m:
        return None
    kind, label, value = m.groups()
    label = label.strip()
    role = "DateField" if kind.casefold() == "fecha" else "TimeField"
    if not label or _PROTECTED.search(label) or TEMPORAL_PROTECTED.search(label) or parse_temporal_value(role, value) is None:
        return None
    return {"role": role, "label": label, "value": value}


def temporal_steps(role: str, current: str, target: str) -> list[tuple[str, str, str]] | None:
    """Select a bounded order with valid intermediate dates; (section, digits, expected)."""
    old, new = parse_temporal_value(role, current), parse_temporal_value(role, target)
    if old is None or new is None:
        return None
    names = ("day", "month", "year") if role == "DateField" else ("hour", "minute")
    changed = [i for i in range(len(old)) if old[i] != new[i]]
    for order in itertools.permutations(changed):
        values = list(old)
        steps = []
        for i in order:
            values[i] = new[i]
            expected = f"{values[0]:02d}/{values[1]:02d}/{values[2]:04d}" if role == "DateField" else f"{values[0]:02d}:{values[1]:02d}"
            if parse_temporal_value(role, expected) is None:
                break
            steps.append((names[i], f"{new[i]:04d}" if role == "DateField" and i == 2 else f"{new[i]:02d}", expected))
        else:
            return steps
    return None
