"""Interacción con diálogos del sistema (v149).

Clasifica, planifica y gestiona ventanas nativas del sistema operativo
(selectores de archivos, alertas nativas, prompts de permisos, configuración
de Windows y pausas seguras ante elevación UAC) sin omitir controles de
seguridad del SO.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

__all__ = [
    "SystemDialogInfo",
    "SystemDialogActionPlan",
    "SystemDialogExecutionResult",
    "classify_system_dialog",
    "SystemDialogHandler",
]

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_UAC_CUES = (
    "control de cuentas de usuario",
    "user account control",
    "credential dialog",
    "seguridad de windows",
    "windows security",
)

_FILE_PICKER_TITLE_CUES = (
    "abrir",
    "guardar como",
    "save as",
    "seleccionar archivo",
    "select file",
    "choose file",
    "seleccionar carpeta",
    "select folder",
    "examinar",
    "open",
)

_FILE_PICKER_BUTTON_CUES = (
    "abrir",
    "guardar",
    "open",
    "save",
    "seleccionar carpeta",
    "select folder",
    "seleccionar",
    "select",
)

_PERMISSION_CUES = (
    "camara",
    "camera",
    "microfono",
    "microphone",
    "ubicacion",
    "location",
    "notificaciones",
    "notifications",
    "firewall",
    "permitir acceso",
    "allow access",
    "permiso",
    "permission",
)

_PERMISSION_BUTTON_CUES = (
    "permitir",
    "allow",
    "permitir acceso",
    "allow access",
    "denegar",
    "deny",
    "no permitir",
    "don t allow",
    "bloquear",
    "block",
)

_SETTINGS_CUES = (
    "configuracion",
    "settings",
    "panel de control",
    "control panel",
)

_ALERT_CUES = (
    "error",
    "advertencia",
    "warning",
    "alerta",
    "alert",
    "confirmar",
    "confirm",
    "atencion",
    "caution",
)

_ALERT_BUTTON_CUES = (
    "aceptar",
    "ok",
    "cancelar",
    "cancel",
    "reintentar",
    "retry",
    "si",
    "yes",
    "no",
    "omitir",
    "ignore",
)

_DESTRUCTIVE_CUES = (
    "eliminar",
    "borrar",
    "formatear",
    "desinstalar",
    "delete",
    "format",
    "uninstall",
    "permanentemente",
    "permanently",
)

_CONFIRM_BUTTON_PREFS = (
    "aceptar",
    "ok",
    "confirmar",
    "confirm",
    "si",
    "yes",
    "continuar",
    "continue",
    "aplicar",
    "apply",
    "eliminar",
    "delete",
    "desinstalar",
    "uninstall",
    "formatear",
    "format",
)

_DISMISS_BUTTON_PREFS = (
    "cancelar",
    "cancel",
    "cerrar",
    "close",
    "no",
    "omitir",
    "ignore",
)

_RETRY_BUTTON_PREFS = (
    "reintentar",
    "retry",
    "volver a intentar",
    "try again",
)

_FILE_CONFIRM_PREFS = (
    "abrir",
    "guardar",
    "open",
    "save",
    "seleccionar carpeta",
    "select folder",
    "seleccionar",
    "select",
)

_PERMISSION_ALLOW_PREFS = (
    "permitir acceso",
    "allow access",
    "permitir",
    "allow",
    "aceptar",
    "ok",
)

_PERMISSION_DENY_PREFS = (
    "denegar",
    "deny",
    "no permitir",
    "don t allow",
    "bloquear",
    "block",
    "cancelar",
    "cancel",
)

_SETTINGS_APPLY_PREFS = (
    "aplicar",
    "apply",
    "guardar",
    "save",
    "aceptar",
    "ok",
    "continuar",
    "continue",
)


def _norm(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", stripped.lower()).strip()


def _pick_button(buttons: Sequence[str], preferences: Sequence[str]) -> str:
    if not buttons:
        return ""
    norm_pairs = [(_norm(btn), btn) for btn in buttons]
    for pref in preferences:
        for n_btn, raw_btn in norm_pairs:
            if n_btn == pref:
                return raw_btn
    for pref in preferences:
        if len(pref) < 3:
            continue
        for n_btn, raw_btn in norm_pairs:
            if pref in n_btn:
                return raw_btn
    return ""


def _contains_any(haystack: str, cues: Sequence[str]) -> bool:
    return any(cue in haystack for cue in cues)


def _is_destructive(dialog: SystemDialogInfo) -> bool:
    combined = _norm(f"{dialog.title} {dialog.text_body} {' '.join(dialog.buttons)}")
    return _contains_any(combined, _DESTRUCTIVE_CUES)


def classify_system_dialog(
    title: str,
    window_class: str = "",
    text_body: str = "",
    buttons: Sequence[str] = (),
    process_name: str = "",
) -> tuple[str, bool]:
    """Clasifica un diálogo nativo del SO y determina si requiere elevación.

    Devuelve ``(dialog_kind, requires_elevation)``.
    """
    n_title = _norm(title)
    n_class = _norm(window_class)
    raw_class = window_class.strip()
    n_body = _norm(text_body)
    n_proc = _norm(process_name)
    norm_buttons = [_norm(b) for b in buttons]
    combined = f"{n_title} {n_class} {n_body}".strip()

    # 1. Elevación UAC / credenciales del sistema
    if "consent exe" in n_proc or _contains_any(combined, _UAC_CUES):
        return ("uac_elevation", True)

    # 2. Selector de archivos o carpetas
    has_file_btn = any(b in _FILE_PICKER_BUTTON_CUES for b in norm_buttons)
    if _contains_any(n_title, _FILE_PICKER_TITLE_CUES) or (
        raw_class == "#32770" and has_file_btn
    ):
        return ("file_picker", False)

    # 3. Solicitud de permisos del sistema (cámara, micrófono, firewall, etc.)
    has_perm_btn = any(b in _PERMISSION_BUTTON_CUES for b in norm_buttons)
    if _contains_any(combined, _PERMISSION_CUES) and (
        has_perm_btn or "permitir acceso" in combined or "allow access" in combined
    ):
        return ("permission_prompt", False)

    # 4. Configuración de Windows / Panel de control
    if "systemsettings exe" in n_proc or _contains_any(n_title, _SETTINGS_CUES):
        return ("system_settings", False)

    # 5. Alerta / MessageBox nativo
    has_alert_btn = any(b in _ALERT_BUTTON_CUES for b in norm_buttons)
    if (
        raw_class == "#32770"
        or "messagebox" in n_class
        or _contains_any(combined, _ALERT_CUES)
        or has_alert_btn
    ):
        return ("system_alert", False)

    return ("generic", False)


@dataclass(frozen=True)
class SystemDialogInfo:
    """Metadatos observados de una ventana o diálogo nativo del SO."""

    dialog_id: str
    title: str
    process_name: str = ""
    window_class: str = ""
    dialog_kind: str = "generic"
    text_body: str = ""
    buttons: tuple[str, ...] = ()
    input_fields: tuple[str, ...] = ()
    is_modal: bool = True
    requires_elevation: bool = False


@dataclass(frozen=True)
class SystemDialogActionPlan:
    """Plan seguro de interacción con un diálogo nativo."""

    dialog_id: str
    dialog_kind: str
    action: str
    target_button: str = ""
    input_value: str = ""
    keyboard_fallback: tuple[str, ...] = ()
    requires_user_confirmation: bool = False
    blocked_reason_es: str = ""
    reason_es: str = ""


@dataclass(frozen=True)
class SystemDialogExecutionResult:
    """Resultado de ejecutar un plan de diálogo del sistema."""

    handled: bool
    dialog_id: str
    dialog_kind: str
    action_taken: str
    requires_user_confirmation: bool
    message_es: str


ClickButtonFn = Callable[[str], bool]
TypeTextFn = Callable[[str], bool]
PressKeysFn = Callable[[tuple[str, ...]], bool]


class SystemDialogHandler:
    """Planifica y ejecuta interacciones seguras con diálogos nativos del SO."""

    def plan_action(
        self,
        dialog: SystemDialogInfo,
        *,
        intent: str = "confirm",
        file_path: str = "",
        allow_destructive: bool = False,
    ) -> SystemDialogActionPlan:
        """Genera un plan seguro para ``dialog`` según la intención indicada."""
        detected_kind, detected_elevation = classify_system_dialog(
            title=dialog.title,
            window_class=dialog.window_class,
            text_body=dialog.text_body,
            buttons=dialog.buttons,
            process_name=dialog.process_name,
        )

        kind = dialog.dialog_kind if dialog.dialog_kind != "generic" else detected_kind
        if detected_kind == "uac_elevation":
            kind = "uac_elevation"
        requires_elevation = dialog.requires_elevation or detected_elevation

        # Seguridad crítica: nunca automatizar ni omitir UAC / elevación
        if kind == "uac_elevation" or requires_elevation:
            return SystemDialogActionPlan(
                dialog_id=dialog.dialog_id,
                dialog_kind=kind,
                action="pause_for_user",
                requires_user_confirmation=True,
                blocked_reason_es="El diálogo requiere elevación UAC o credenciales del sistema.",
                reason_es="Pausa obligatoria para que el usuario resuelva el aviso UAC.",
            )

        norm_intent = _norm(intent) or "confirm"

        if kind == "file_picker":
            if norm_intent == "dismiss":
                btn = _pick_button(dialog.buttons, _DISMISS_BUTTON_PREFS)
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="dismiss_dialog",
                    target_button=btn,
                    keyboard_fallback=("escape",),
                    reason_es="Cerrar selector de archivos sin seleccionar ruta.",
                )
            clean_path = file_path.strip()
            if not clean_path:
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="pause_for_user",
                    requires_user_confirmation=True,
                    blocked_reason_es="No se proporcionó una ruta de archivo para el selector.",
                    reason_es="Se requiere la ruta del archivo o intervención del usuario.",
                )
            btn = _pick_button(dialog.buttons, _FILE_CONFIRM_PREFS)
            return SystemDialogActionPlan(
                dialog_id=dialog.dialog_id,
                dialog_kind=kind,
                action="fill_and_confirm",
                target_button=btn,
                input_value=clean_path,
                keyboard_fallback=("enter",),
                reason_es=f"Escribir ruta '{clean_path}' y confirmar en el selector de archivos.",
            )

        if kind == "permission_prompt":
            if norm_intent == "dismiss":
                btn = _pick_button(dialog.buttons, _PERMISSION_DENY_PREFS)
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="deny_permission",
                    target_button=btn,
                    keyboard_fallback=("escape",),
                    reason_es="Denegar o cancelar solicitud de permiso del sistema.",
                )
            btn = _pick_button(dialog.buttons, _PERMISSION_ALLOW_PREFS)
            return SystemDialogActionPlan(
                dialog_id=dialog.dialog_id,
                dialog_kind=kind,
                action="grant_permission",
                target_button=btn,
                keyboard_fallback=("enter",),
                reason_es="Aceptar solicitud de permiso del sistema.",
            )

        if kind == "system_alert":
            if norm_intent != "dismiss" and _is_destructive(dialog) and not allow_destructive:
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="pause_for_user",
                    requires_user_confirmation=True,
                    blocked_reason_es=(
                        "Alerta destructiva detectada; requiere confirmación explícita del usuario."
                    ),
                    reason_es="Pausa de seguridad antes de confirmar una acción destructiva.",
                )
            if norm_intent == "retry":
                btn = _pick_button(dialog.buttons, _RETRY_BUTTON_PREFS)
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="retry_alert",
                    target_button=btn,
                    keyboard_fallback=("enter",),
                    reason_es="Reintentar la operación indicada en la alerta nativa.",
                )
            if norm_intent == "dismiss":
                btn = _pick_button(dialog.buttons, _DISMISS_BUTTON_PREFS)
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="dismiss_alert",
                    target_button=btn,
                    keyboard_fallback=("escape",),
                    reason_es="Cancelar o cerrar la alerta nativa.",
                )
            btn = _pick_button(dialog.buttons, _CONFIRM_BUTTON_PREFS)
            return SystemDialogActionPlan(
                dialog_id=dialog.dialog_id,
                dialog_kind=kind,
                action="confirm_alert",
                target_button=btn,
                keyboard_fallback=("enter",),
                reason_es="Confirmar la alerta nativa del sistema.",
            )

        if kind == "system_settings":
            if norm_intent == "dismiss":
                btn = _pick_button(dialog.buttons, _DISMISS_BUTTON_PREFS)
                return SystemDialogActionPlan(
                    dialog_id=dialog.dialog_id,
                    dialog_kind=kind,
                    action="dismiss_settings",
                    target_button=btn,
                    keyboard_fallback=("escape",),
                    reason_es="Cerrar ventana de configuración sin aplicar cambios.",
                )
            btn = _pick_button(dialog.buttons, _SETTINGS_APPLY_PREFS)
            return SystemDialogActionPlan(
                dialog_id=dialog.dialog_id,
                dialog_kind=kind,
                action="focus_and_apply",
                target_button=btn,
                keyboard_fallback=("enter",) if btn else (),
                reason_es="Enfocar configuración del sistema y aplicar el cambio solicitado.",
            )

        # Fallback genérico
        if norm_intent == "dismiss":
            btn = _pick_button(dialog.buttons, _DISMISS_BUTTON_PREFS)
            kb = ("escape",)
        elif norm_intent == "retry":
            btn = _pick_button(dialog.buttons, _RETRY_BUTTON_PREFS)
            kb = ("enter",)
        else:
            btn = _pick_button(dialog.buttons, _CONFIRM_BUTTON_PREFS)
            kb = ("enter",)
        return SystemDialogActionPlan(
            dialog_id=dialog.dialog_id,
            dialog_kind=kind,
            action="click_button" if (btn or kb) else "pause_for_user",
            target_button=btn,
            keyboard_fallback=kb,
            requires_user_confirmation=not (btn or kb),
            reason_es="Resolver diálogo genérico del sistema.",
        )

    def execute_plan(
        self,
        plan: SystemDialogActionPlan,
        *,
        click_button_fn: Optional[ClickButtonFn] = None,
        type_text_fn: Optional[TypeTextFn] = None,
        press_keys_fn: Optional[PressKeysFn] = None,
    ) -> SystemDialogExecutionResult:
        """Ejecuta ``plan`` usando callbacks inyectables, respetando pausas de seguridad."""
        if plan.requires_user_confirmation or plan.action == "pause_for_user":
            reason = plan.blocked_reason_es or plan.reason_es or "Confirmación manual requerida."
            return SystemDialogExecutionResult(
                handled=False,
                dialog_id=plan.dialog_id,
                dialog_kind=plan.dialog_kind,
                action_taken="paused_for_user",
                requires_user_confirmation=True,
                message_es=reason,
            )

        typed = False
        if plan.input_value:
            if type_text_fn is None or not type_text_fn(plan.input_value):
                return SystemDialogExecutionResult(
                    handled=False,
                    dialog_id=plan.dialog_id,
                    dialog_kind=plan.dialog_kind,
                    action_taken="type_failed",
                    requires_user_confirmation=False,
                    message_es=(
                        f"No se pudo escribir el valor '{plan.input_value}' en el diálogo."
                    ),
                )
            typed = True

        if plan.target_button and click_button_fn is not None:
            if click_button_fn(plan.target_button):
                action_taken = "typed_and_clicked" if typed else "clicked_button"
                return SystemDialogExecutionResult(
                    handled=True,
                    dialog_id=plan.dialog_id,
                    dialog_kind=plan.dialog_kind,
                    action_taken=action_taken,
                    requires_user_confirmation=False,
                    message_es=f"Se pulsó el botón '{plan.target_button}' correctamente.",
                )

        if plan.keyboard_fallback and press_keys_fn is not None:
            if press_keys_fn(plan.keyboard_fallback):
                action_taken = "typed_and_key_fallback" if typed else "key_fallback"
                keys_label = "+".join(plan.keyboard_fallback)
                return SystemDialogExecutionResult(
                    handled=True,
                    dialog_id=plan.dialog_id,
                    dialog_kind=plan.dialog_kind,
                    action_taken=action_taken,
                    requires_user_confirmation=False,
                    message_es=f"Resuelto mediante respaldo de teclado ({keys_label}).",
                )

        return SystemDialogExecutionResult(
            handled=False,
            dialog_id=plan.dialog_id,
            dialog_kind=plan.dialog_kind,
            action_taken="no_executor_succeeded",
            requires_user_confirmation=False,
            message_es="Ningún ejecutor pudo completar la acción en el diálogo.",
        )
