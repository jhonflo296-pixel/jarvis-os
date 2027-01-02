"""Read-only checks at the boundary between a visual plan and Windows input."""
from __future__ import annotations

import re
import unicodedata

from jarvis.tools.human_takeover import InputInterrupted, interruptible_observation

_DELETE = re.compile(
    r"\b(?:delete|remove|trash|erase|eliminar|elimina|borrar|borra|suprimir|suprime|papelera|"
    r"vaciar|destruir|discard|descartar|permanently delete|mover a la papelera)\b|deletebutton|btnDelete|🗑", re.I)
_SEND = re.compile(r"^(?:button |botón )?(?:send|enviar|mandar)(?:\b|button)", re.I)
_CHAT = re.compile(r"\b(?:whatsapp|telegram|messenger|gmail|outlook|slack|teams|discord|signal|webmail|chat)\b", re.I)
_ADDRESS = re.compile(r"^(?:to|para|cc|bcc|cco|destinatarios?|recipients?|chat con|chat with|conversación con|conversation with)\s*[:：]?\s*$", re.I)
_HEADER = re.compile(r"^(?:to|para|cc|bcc|cco|destinatarios?|recipients?|chat con|chat with|conversación con|conversation with)\s*[:：]\s*(.+)$", re.I)


class SafetyStop(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)

    def result(self):
        prompt = {
            "recipient_changed": "El destinatario cambió o no pude comprobarlo. Revisa el chat antes de continuar.",
            "deletion_risk": "Detecté una posible eliminación. Revisa la selección y confirma manualmente.",
            "send_risk": "El control puede enviar un mensaje. Revisa el destinatario y confirma manualmente.",
            "partial_input": "No pude comprobar la escritura completa. Revisa el borrador antes de continuar.",
        }.get(self.reason, "Cambió la ventana o no pude identificar el control. Revisa la pantalla antes de continuar.")
        return {"ok": False, "verified": False, "blocked": True, "sent": False,
                "status": "awaiting_user_input", "blocker_type": "confirmation_required",
                "safety_reason": self.reason, "retry_safe": False, "do_not_retry": True,
                "summary_es": prompt, "user_action_prompt": prompt}


def norm(value):
    return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())


def recipient_identity(title, controls, expected):
    # Only explicitly labelled address fields and chat headers count, never contact search results.
    values = set()
    for control in controls or ():
        name = norm(control.get("name"))
        header = _HEADER.fullmatch(name)
        if header:
            values.add(norm(header[1]))
        elif _ADDRESS.fullmatch(name) and control.get("value"):
            values.add(norm(control["value"]))
    first = re.split(r"\s+[-–—|]\s+", norm(title))[0]
    if first and _CHAT.search(title) and not _CHAT.fullmatch(first):
        values.add(first.removesuffix(" chat"))
    if len(values) != 1 or (expected and norm(expected) not in values):
        raise SafetyStop("recipient_changed")
    return next(iter(values))


def check_intent(label, combo):
    if _DELETE.search(label) or set(norm(combo).split("+")) & {"delete", "del", "supr"}:
        raise SafetyStop("deletion_risk")


def probe(hwnd, xy):
    from jarvis.perception.uia_worker import WORKER
    request = {"action": "input_target"}
    if xy is not None:
        request.update(x=int(xy[0]), y=int(xy[1]))
    return WORKER.desktop_action(hwnd, request, timeout_s=0.45)


def dispatch_guard(hwnd, foreground, cancelled, *, allow_send=False, title=""):
    def check(kind, detail):
        key = norm(detail) if kind == "key" else ""
        if kind == "key" and key.split("+")[-1] not in ("enter", "delete", "backspace", "space", "v", "a"):
            return
        check_intent("", key)
        if not hwnd or foreground() != hwnd:
            raise SafetyStop("window_changed")
        try:
            state = interruptible_observation(cancelled, probe, hwnd, detail if kind == "click" else None)
        except InputInterrupted:
            raise
        except Exception:
            raise SafetyStop("unknown_target") from None
        if not state or not state.get("ok") or foreground() != hwnd:
            raise SafetyStop("unknown_target")
        labels = state.get("labels") or []
        live = str(state.get("title") or "")
        if _DELETE.search(live) or any(_DELETE.search(str(s)) for s in labels):
            raise SafetyStop("deletion_risk")
        if key == "backspace" and state.get("role") not in ("Edit", "Document"):
            raise SafetyStop("deletion_risk")
        if not allow_send and (
            any(_SEND.search(norm(s)) for s in labels)
            or (key.endswith("enter") and (_CHAT.search(live) or _CHAT.search(title)))
        ):
            raise SafetyStop("send_risk")
        if title and _CHAT.search(title) and norm(live) != norm(title):
            raise SafetyStop("recipient_changed")
    return check
