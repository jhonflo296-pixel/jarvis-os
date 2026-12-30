"""Explicit reversible local controls with narrowly scoped grammar."""
from __future__ import annotations

import re

_PROTECTED = re.compile(
    r"(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|confirm|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|borrar|autoriza|permitir|\b(?:y luego|despu[eé]s|pulsa|presiona)\b)"
)


def parse_local_control_goal(goal: str) -> dict[str, str | bool] | None:
    text = str(goal or "").strip()
    cell = re.fullmatch(
        r"(?i)En la tabla [\"«]([^\"»;\r\n]{1,40})[\"»], establece [\"«]([^\"»;\r\n]{1,40})[\"»] en la fila con [\"«]([^\"»;\r\n]{1,40})[\"»] igual a [\"«]([^\"»;\r\n]{1,40})[\"»] en (-?\d{1,5})[.!]?",
        text,
    )
    if cell:
        table, column, key_column, row_value, raw = cell.groups()
        names = [table, column, key_column, row_value]
        value = int(raw)
        if any(not name.strip() or _PROTECTED.search(name) for name in names) or not -10000 <= value <= 10000 or column.casefold() == key_column.casefold():
            return None
        return {"role": "TableCell", "label": table, "column": column, "key_column": key_column,
                "row_value": row_value, "value": str(value), "replace": True}
    scroll = re.fullmatch(
        r'(?i)Desplázate al (inicio|final) de la barra [«"]([\wÀ-ÿ ]{1,40})[»"][.!]?',
        text,
    )
    if scroll:
        direction, label = scroll.groups()
        label = label.strip()
        if not label or _PROTECTED.search(label) or re.search(r"(?i)\b(y|luego)\b", label):
            return None
        return {"role": "ScrollBar", "label": label, "value": "Start" if direction.casefold() == "inicio" else "End", "replace": True}
    checkbox = re.fullmatch(r"(?i)(Marca|Desmarca) la casilla [\"'«]?([\wÀ-ÿ ]{1,40})[\"'»]?[.!]?", text)
    if checkbox:
        verb, label = checkbox.groups()
        label = label.strip()
        if not label or _PROTECTED.search(label) or re.search(r"(?i)\b(y|luego)\b", label):
            return None
        return {"role": "CheckBox", "label": label, "value": "On" if verb.casefold() == "marca" else "Off", "replace": True}
    combo = re.fullmatch(r"(?i)Selecciona [\"'«]?([\wÀ-ÿ ]{1,40})[\"'»]? en el desplegable [\"'«]?([\wÀ-ÿ ]{1,40})[\"'»]?[.!]?", text)
    if combo:
        value, label = (part.strip() for part in combo.groups())
        if not value or not label or _PROTECTED.search(value + " " + label) or re.search(r"(?i)\b(y|luego)\b", value + " " + label):
            return None
        return {"role": "ComboBox", "label": label, "value": value, "replace": True}
    numeric = re.fullmatch(r"(?i)(?:Ajusta el deslizador a|Establece la cantidad en) (-?\d{1,5})[.!]?", text)
    if numeric:
        value = int(numeric.group(1))
        if not -10000 <= value <= 10000:
            return None
        slider = text.casefold().startswith("ajusta")
        return {"role": "Slider" if slider else "Spinner", "label": "Deslizador" if slider else "Cantidad",
                "value": str(value), "replace": True}
    return None
