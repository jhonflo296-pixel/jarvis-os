"""Conservative grammar for local, non-submitting, literal single-field edits."""
from __future__ import annotations

import re

_SENSITIVE = re.compile(
    r"(?i)(password|passwd|passcode|contrase|clave|cvv|cvc|\bpin\b|token|secret|otp|2fa|totp|tarjeta|card|cuenta bancaria|correo|email|@|https?://)"
)
_COMPOUND = re.compile(r"(?i)\b(y luego|después|pulsa|presiona|envía|enviar|confirma|acepta|enter|submit)\b")


def parse_local_text_goal(goal: str) -> dict[str, str | bool] | None:
    text = str(goal or "").strip()
    multiline = re.fullmatch(
        r"(?i)Escribe dos l[ií]neas(?: en el campo [\"'«]([^\"'»\r\n]{1,40})[\"'»])?:[ ]+[\"«]([^\"»\r\n]{1,40})[\"»][ ]*/[ ]*[\"«]([^\"»\r\n]{1,40})[\"»][.!]?",
        text,
    )
    if multiline is not None:
        label, first, second = multiline.groups()
        value = first + "\n" + second
        if len(value) > 64 or not first.strip() or not second.strip():
            return None
        if any(not c.isprintable() for c in first + second) or _SENSITIVE.search(value) or _COMPOUND.search(value):
            return None
        if re.search(r"\d{10,}", re.sub(r"[ -]", "", first + second)):
            return None
        if label and (_SENSITIVE.search(label) or _COMPOUND.search(label)):
            return None
        return {"label": label or "", "value": value, "replace": False, "multiline": True}
    match = re.fullmatch(
        r"(?i)(Escribe|Reemplaza el contenido por)(?: en el campo [\"'«]([^\"'»\r\n]{1,40})[\"'»])?:[ ]+([^\r\n]{1,64})",
        text,
    )
    if match is None:
        return None
    verb, label, value = match.groups()
    if not value.strip() or any(not c.isprintable() for c in value) or _SENSITIVE.search(value) or _COMPOUND.search(value):
        return None
    if re.search(r"\d{10,}", re.sub(r"[ -]", "", value)):
        return None
    if label and (_SENSITIVE.search(label) or _COMPOUND.search(label)):
        return None
    return {"label": label or "", "value": value, "replace": verb.casefold().startswith("reemplaza")}

def is_local_draft_sequence_request(goal: str) -> bool:
    """Reserve explicit scoped editor sequences, even malformed ones, for fail-closed handling."""
    text = str(goal or "").strip()
    return bool(re.match(r"(?i)^En la ventana [\"«']", text) and ";" in text and re.search(r"(?i)\bescribe\b", text))


def parse_window_pair(goal: str) -> list[tuple[str, str]] | None:
    """Two named windows, one literal insertion each. Never infer content from a window."""
    parts = goal.strip().split(";")
    if len(parts) != 2:
        return None
    result = []
    for part in parts:
        match = re.fullmatch(
            r"""(?i)En la ventana ["'«]([^"'»;\r\n]{1,80})["'»],\s*(escribe en el campo ["'«][^"'»;\r\n]{1,40}["'»]: [^;\r\n]+)""",
            part.strip(),
        )
        if not match:
            return None
        title, command = match.groups()
        if (not title.strip() or not title.isprintable() or _SENSITIVE.search(title)
                or re.search(r"(?i)terminal|powershell|símbolo del sistema|cmd\.exe|password|banc[ao]|pago|login", title)
                or not parse_local_text_goal(command)):
            return None
        result.append((title.strip(), command))
    return result if result[0][0].casefold() != result[1][0].casefold() else None


def parse_local_draft_sequence(goal: str) -> dict[str, object] | None:
    """One explicitly named window, one exact field, insert then replace, two literal edits."""
    match = re.fullmatch(
        r"(?i)En la ventana [\"'«]([^\"'»;\r\n]{1,80})[\"'»], escribe en el campo [\"'«]([^\"'»;\r\n]{1,40})[\"'»]:[ ]+([^;\r\n]{1,64});[ ]+despu[eé]s reemplaza el contenido por:[ ]+([^;\r\n]{1,64})",
        str(goal or "").strip(),
    )
    if match is None:
        return None
    title, field, initial, final = match.groups()
    if _SENSITIVE.search(title) or not title.strip() or any(not c.isprintable() for c in title):
        return None
    steps = [f'Escribe en el campo "{field}": {initial}', f'Reemplaza el contenido por en el campo "{field}": {final}']
    if any(parse_local_text_goal(step) is None for step in steps):
        return None
    return {"window_title": title.strip(), "steps": steps}


def is_local_draft_form_request(goal: str) -> bool:
    """Reserve the scoped draft command even when its grammar is invalid."""
    return bool(re.match(r"(?i)^En la ventana\b", str(goal or "").strip()) and re.search(r"(?i)prepara el borrador\b", str(goal or "")))


def parse_local_draft_form(goal: str) -> dict[str, object] | None:
    """Two or three named ordinary fields; literal insertions and explicit checkbox state."""
    from jarvis.tools.local_controls import _PROTECTED, parse_local_control_goal

    match = re.fullmatch(
        r'(?i)En la ventana «([^»;\r\n]{1,80})», prepara el borrador: (.{1,300})',
        str(goal or "").strip(),
    )
    if match is None:
        return None
    title, body = match.groups()
    if not title.strip() or _SENSITIVE.search(title) or _PROTECTED.search(title) or any(not c.isprintable() for c in title):
        return None
    parts = body.split("; ")
    if not 2 <= len(parts) <= 3:
        return None
    steps = []
    labels = set()
    for part in parts:
        text_field = re.fullmatch(r'(?i)escribe en el campo «([^»;\r\n]{1,40})»: «([^»;\r\n]{1,64})»[.]?', part)
        if text_field:
            label, literal = text_field.groups()
            command = f'Escribe en el campo «{label}»: {literal}'
            parsed = parse_local_text_goal(command)
            kind = "edit"
        else:
            toggle = re.fullmatch(r"(?i)(marca|desmarca) la casilla «([^»;\r\n]{1,40})»[.]?", part)
            if not toggle:
                return None
            verb, label = toggle.groups()
            command = f'{verb} la casilla «{label}»'
            parsed = parse_local_control_goal(command)
            kind = "control"
        key = label.strip().casefold()
        if not parsed or not key or key in labels or _PROTECTED.search(label) or _SENSITIVE.search(label):
            return None
        labels.add(key)
        steps.append((kind, command))
    if not any(kind == "edit" for kind, _command in steps):
        return None
    return {"window_title": title.strip(), "steps": steps}


def structured_local_text_goal(args: dict) -> tuple[str, str] | None:
    """Convert only an exact, ordinary, literal insertion into the existing local grammar."""
    from jarvis.tools.local_controls import _PROTECTED

    if set(args) != {"window_title", "field_label", "value"}:
        return None
    title, label, value = (args.get(k) for k in ("window_title", "field_label", "value"))
    if not all(isinstance(x, str) for x in (title, label, value)):
        return None
    if not (1 <= len(title) <= 160 and 1 <= len(label) <= 40 and 1 <= len(value) <= 64):
        return None
    if any(x != x.strip() or any(not c.isprintable() for c in x) for x in (title, label, value)):
        return None
    if (_PROTECTED.search(title) or _PROTECTED.search(label) or _SENSITIVE.search(title)
            or re.search(r"(?i)\b(banca|banking|login|sign in|iniciar sesi[oó]n|payment)\b", title)):
        return None
    command = f"Escribe en el campo «{label}»: {value}"
    parsed = parse_local_text_goal(command)
    if not parsed or parsed.get("label") != label or parsed.get("value") != value or parsed.get("replace"):
        return None
    return title, command


def spoken_literal_edit_authorized(utterance: str, literal: str) -> bool:
    """Require an explicit recent edit instruction and the actual dictated literal."""
    folded = _fold_text(utterance)
    if not re.search(r"\b(escribe|pon|introduce|anota|rellena|completa|ingresa)\b", folded):
        return False
    if re.search(r"\b(no|sin)\s+(escrib\w*|pon\w*|introduc\w*|anot\w*|rellen\w*|complet\w*|ingres\w*)\b", folded):
        return False
    words = " ".join(re.findall(r"\w+", _fold_text(literal)))
    speech = " ".join(re.findall(r"\w+", folded))
    return bool(words and f" {words} " in f" {speech} ")


def _fold_text(text: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFKD", str(text).casefold()) if not unicodedata.combining(c))
