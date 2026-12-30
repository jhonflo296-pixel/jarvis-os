"""Local view-only button with independently visible state transition."""
from __future__ import annotations

import re

from jarvis.tools.local_controls import _PROTECTED

_BLOCKED = re.compile(r"(?i)(guardar|save|export|import|imprim|print|descarg|download|archivo|file|banco|bank|pagar|payment|login|contrase|sistema|settings|configuraci[oó]n|elimina|delete|compart|share|submit|enviar|confirm|acept|autoriza|permitir)")


def is_local_button_request(goal: str) -> bool:
    return bool(re.search(r"(?i)(?:^|; )pulsa el bot[oó]n\b", str(goal or "").strip()) and re.search(r"(?i)comprueba que\b", str(goal or "")))


def parse_local_button_goal(goal: str) -> dict[str, str | bool] | None:
    m = re.fullmatch(r'(?i)Pulsa el botón «([\wÀ-ÿ ]{1,40})» y comprueba que «([\wÀ-ÿ :.-]{1,40})» cambie a «([\wÀ-ÿ :.-]{1,40})»[.!]?', str(goal or "").strip())
    if not m:
        return None
    label, before, after = (x.strip() for x in m.groups())
    if not all((label, before, after)) or before.casefold() == after.casefold():
        return None
    if not re.match(r"(?i)^(Mostrar|Ver|Vista previa|Visualizar)\b", label):
        return None
    if any(_PROTECTED.search(x) or _BLOCKED.search(x) for x in (label, before, after)):
        return None
    return {"role": "ButtonStatus", "label": label, "expected": before, "value": after, "replace": True}


def parse_local_navigation_button(goal: str) -> tuple[str, str] | None:
    from jarvis.tools.local_controls import parse_local_control_goal

    parts = str(goal or "").strip().split("; ")
    if len(parts) != 2:
        return None
    scroll, button = parts
    first = parse_local_control_goal(scroll)
    if not first or first.get("role") != "ScrollBar" or not parse_local_button_goal(button):
        return None
    return scroll, button


def is_local_menu_request(goal: str) -> bool:
    return bool(re.match(r"(?i)^Abre el men[uú]\b", str(goal or "").strip()) and re.search(r"(?i)comprueba que\b", str(goal or "")))


def parse_local_menu_goal(goal: str) -> dict[str, str | bool] | None:
    match = re.fullmatch(r'(?i)Abre el menú «([\wÀ-ÿ ]{1,40})» y selecciona «([\wÀ-ÿ ]{1,40})»; comprueba que «([\wÀ-ÿ :.-]{1,40})» cambie a «([\wÀ-ÿ :.-]{1,40})»[.!]?', str(goal or "").strip())
    if not match:
        return None
    label, item, before, after = (x.strip() for x in match.groups())
    if label.casefold() not in {"herramientas", "vista", "opciones de vista"}:
        return None
    view = parse_local_button_goal(f"Pulsa el botón «{item}» y comprueba que «{before}» cambie a «{after}».")
    if not view:
        return None
    return {"role": "MenuStatus", "label": label, "column": item, "expected": before, "value": after, "replace": True}
