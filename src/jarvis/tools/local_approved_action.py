"""Exact local UI confirmations/shortcuts, always gated by an R2 approval."""
from __future__ import annotations

import re

PROTECTED_CONTEXT = re.compile(r"(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|bank|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|delete|borrar|autoriza|permitir|login|sistema|settings|configuraci[oó]n|export|descarg|imprim|print|overwrite|sobrescri|navegador|browser|whatsapp|chrome|edge|firefox)")
ORDINARY_TITLE = re.compile(r"(?i)\b(muestra|borrador|documento|notas|editor|prueba|QA)\b")


def is_local_approved_action_request(goal: str) -> bool:
    text = str(goal or "").strip()
    return bool(re.match(r"(?i)^En la ventana «", text) and re.search(r"(?i), (?:pulsa el bot[oó]n|usa Ctrl\+S)\b", text) and re.search(r"(?i)comprueba que\b", text))


def parse_local_approved_action(goal: str) -> dict[str, str | bool] | None:
    m = re.fullmatch(r'(?i)En la ventana «([^»;\r\n]{1,80})», (?:pulsa el botón «(Confirmar|Validar formulario)»|(usa Ctrl\+S)); comprueba que «([\wÀ-ÿ :.-]{1,40})» cambie a «([\wÀ-ÿ :.-]{1,40})»[.!]?', str(goal or "").strip())
    if not m:
        return None
    title, button, shortcut, before, after = m.groups()
    title, before, after = title.strip(), before.strip(), after.strip()
    if not title or not ORDINARY_TITLE.search(title) or not before or not after or before.casefold() == after.casefold():
        return None
    if any(PROTECTED_CONTEXT.search(x) for x in (title, before, after)) or any(not c.isprintable() for c in title):
        return None
    if button:
        # Canonical exact labels; no arbitrary action chosen at execution.
        label = "Confirmar" if button.casefold() == "confirmar" else "Validar formulario"
    else:
        label = "Ctrl+S"
    return {"role": "ApprovedShortcut" if shortcut else "ApprovedButton", "label": label,
            "expected": before, "value": after, "window_title": title, "replace": True}


def is_local_approved_form_request(goal: str) -> bool:
    return bool(re.match(r"(?i)^En la ventana «", str(goal or "").strip()) and re.search(r"(?i)completa el formulario local\b", str(goal or "")))


def parse_local_approved_form(goal: str) -> dict[str, object] | None:
    from jarvis.tools.local_controls import parse_local_control_goal
    from jarvis.tools.local_text_edit import parse_local_text_goal

    m = re.fullmatch(r'(?i)En la ventana «([^»;\r\n]{1,80})», completa el formulario local: escribe en el campo «([^»;\r\n]{1,40})»: «([^»;\r\n]{1,64})»; selecciona «([\wÀ-ÿ ]{1,40})» en el desplegable «([\wÀ-ÿ ]{1,40})»; marca la casilla «([\wÀ-ÿ ]{1,40})»; pulsa el botón «Validar formulario»; comprueba que «([\wÀ-ÿ :.-]{1,40})» cambie a «([\wÀ-ÿ :.-]{1,40})»[.!]?', str(goal or "").strip())
    if not m:
        return None
    title, field, literal, option, combo, checkbox, before, after = (part.strip() for part in m.groups())
    if any(PROTECTED_CONTEXT.search(x) for x in (title, field, literal, option, combo, checkbox, before, after)):
        return None
    if len({field.casefold(), combo.casefold(), checkbox.casefold()}) != 3:
        return None
    text = f"Escribe en el campo «{field}»: {literal}"
    choose = f"Selecciona «{option}» en el desplegable «{combo}»"
    mark = f"Marca la casilla «{checkbox}»"
    validate = f"En la ventana «{title}», pulsa el botón «Validar formulario»; comprueba que «{before}» cambie a «{after}»."
    if not parse_local_text_goal(text) or not parse_local_control_goal(choose) or not parse_local_control_goal(mark) or not parse_local_approved_action(validate):
        return None
    return {"window_title": title, "steps": [("edit", text), ("control", choose), ("control", mark)], "validate": validate}


def is_local_approved_dialog_request(goal: str) -> bool:
    return bool(re.match(r"(?i)^En la ventana «", str(goal or "").strip()) and re.search(r"(?i)abre el diálogo\b", str(goal or "")))


def parse_local_approved_dialog(goal: str) -> dict[str, str] | None:
    from jarvis.tools.local_text_edit import parse_local_text_goal

    m = re.fullmatch(r'(?i)En la ventana «([^»;\r\n]{1,80})», abre el diálogo «([^»;\r\n]{1,80})» con el botón «Abrir diálogo»; escribe en el campo «([^»;\r\n]{1,40})»: «([^»;\r\n]{1,64})»; pulsa «Aceptar»; comprueba que «([\wÀ-ÿ :.-]{1,40})» cambie a «([\wÀ-ÿ :.-]{1,40})»[.!]?', str(goal or "").strip())
    if not m:
        return None
    parent, dialog, field, value, before, after = (part.strip() for part in m.groups())
    if not ORDINARY_TITLE.search(parent) or not ORDINARY_TITLE.search(dialog) or parent.casefold() == dialog.casefold() or before.casefold() == after.casefold():
        return None
    if any(not x or PROTECTED_CONTEXT.search(x) for x in (parent, dialog, field, value, before, after)):
        return None
    edit = f"Escribe en el campo «{field}»: {value}"
    if not parse_local_text_goal(edit):
        return None
    return {"window_title": parent, "dialog_title": dialog, "field_label": field, "field_value": value,
            "label": "Abrir diálogo", "expected": before, "value": after, "role": "DialogFlow", "edit_goal": edit}
