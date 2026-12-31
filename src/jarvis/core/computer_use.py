"""Unified Skydive-style Computer Use facade and Windows readiness/permissions probe (v143).

Connects NOVA's existing screen capture, OCR/UIA perception, SendInput mouse/keyboard,
canvas drawing (Paint and other canvas apps), visual guidance overlay, and v139
irreversible-action confirmation gate behind one clean, testable controller without
modifying protected ``src/jarvis/security/`` modules or prompt budgets.
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from jarvis.core.skydive_v127 import FastRiskProbe, IrreversibleActionGate

ComputerUseActionKind = Literal[
    "observe",
    "guide",
    "click",
    "type",
    "hotkey",
    "scroll",
    "draw",
    "operate",
]

__all__ = [
    "ComputerUseActionKind",
    "ComputerUseReadiness",
    "ComputerUseResult",
    "ComputerUseController",
    "probe_windows_computer_use_readiness",
    "describe_windows_permissions_es",
]


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _is_windows_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _has_win32_send_input() -> bool:
    if os.name != "nt":
        return False
    try:
        return callable(getattr(ctypes.windll.user32, "SendInput", None))
    except Exception:
        return False


@dataclass(frozen=True)
class ComputerUseReadiness:
    """Snapshot of real host capabilities and Windows permissions for Computer Use."""

    os_name: str
    is_windows: bool
    is_admin: bool
    send_input_available: bool
    mss_available: bool
    pil_available: bool
    cv2_available: bool
    sounddevice_available: bool
    pyside6_available: bool
    screen_enabled: bool = True
    screen_consent_active: bool = True
    keyboard_mouse_allowed: bool = True
    warnings: tuple[str, ...] = ()

    @property
    def can_observe(self) -> bool:
        return bool(self.mss_available and self.pil_available and self.screen_enabled and self.screen_consent_active)

    @property
    def can_act(self) -> bool:
        return bool(self.is_windows and self.send_input_available and self.keyboard_mouse_allowed)

    @property
    def ready(self) -> bool:
        return self.can_observe and self.can_act

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_name": self.os_name,
            "is_windows": self.is_windows,
            "is_admin": self.is_admin,
            "send_input_available": self.send_input_available,
            "mss_available": self.mss_available,
            "pil_available": self.pil_available,
            "cv2_available": self.cv2_available,
            "sounddevice_available": self.sounddevice_available,
            "pyside6_available": self.pyside6_available,
            "screen_enabled": self.screen_enabled,
            "screen_consent_active": self.screen_consent_active,
            "keyboard_mouse_allowed": self.keyboard_mouse_allowed,
            "can_observe": self.can_observe,
            "can_act": self.can_act,
            "ready": self.ready,
            "warnings": list(self.warnings),
        }


def probe_windows_computer_use_readiness(
    *,
    screen_enabled: bool = True,
    screen_consent_active: bool = True,
    keyboard_mouse_allowed: bool = True,
) -> ComputerUseReadiness:
    """Probes host OS, Win32 SendInput, media dependencies, and active consent flags."""
    is_win = os.name == "nt"
    is_admin = _is_windows_admin()
    send_input = _has_win32_send_input()
    mss_ok = _has_module("mss")
    pil_ok = _has_module("PIL")
    cv2_ok = _has_module("cv2")
    sd_ok = _has_module("sounddevice")
    qt_ok = _has_module("PySide6")

    warnings: list[str] = []
    if not is_win:
        warnings.append("Control nativo Win32 SendInput solo está disponible en Windows.")
    elif not send_input:
        warnings.append("user32.SendInput no está disponible; no se puede controlar ratón ni teclado.")
    if is_win and not is_admin:
        warnings.append(
            "Sin privilegios de administrador (UIPI): Windows bloqueará clics/teclas sobre apps elevadas."
        )
    if not mss_ok or not pil_ok:
        warnings.append("Falta mss o Pillow para capturar la pantalla.")
    if not screen_enabled:
        warnings.append("Captura de pantalla desactivada en NOVA.")
    if not screen_consent_active:
        warnings.append("Consentimiento de pantalla compartido no activo.")
    if not keyboard_mouse_allowed:
        warnings.append("Permiso de ratón/teclado (keyboard_mouse) denegado por política.")

    return ComputerUseReadiness(
        os_name=os.name,
        is_windows=is_win,
        is_admin=is_admin,
        send_input_available=send_input,
        mss_available=mss_ok,
        pil_available=pil_ok,
        cv2_available=cv2_ok,
        sounddevice_available=sd_ok,
        pyside6_available=qt_ok,
        screen_enabled=bool(screen_enabled),
        screen_consent_active=bool(screen_consent_active),
        keyboard_mouse_allowed=bool(keyboard_mouse_allowed),
        warnings=tuple(warnings),
    )


def describe_windows_permissions_es(readiness: ComputerUseReadiness | None = None) -> list[dict[str, str]]:
    """Returns a factual, concise Windows permissions checklist in Spanish."""
    snap = readiness or probe_windows_computer_use_readiness()
    return [
        {
            "permiso": "Control de ratón y teclado (Win32 SendInput)",
            "estado": "disponible" if snap.send_input_available else "faltante",
            "accion": "Automático en apps normales de Windows (no requiere ajuste manual).",
        },
        {
            "permiso": "Elevación / Administrador (UIPI)",
            "estado": "activo" if snap.is_admin else "no elevado (estándar)",
            "accion": (
                "Solo necesario si quieres controlar ventanas ejecutadas como administrador "
                "(Task Manager, CMD admin, instaladores). Ejecutar NOVA como administrador "
                "cuando haga falta."
            ),
        },
        {
            "permiso": "Captura de pantalla (mss + consentimiento NOVA)",
            "estado": "activo" if snap.can_observe else "requiere permiso",
            "accion": "Asegura consentimiento de pantalla activo en NOVA (no bloquea Windows Defender).",
        },
        {
            "permiso": "Micrófono (Configuración → Privacidad y seguridad → Micrófono)",
            "estado": "dependencia OK" if snap.sounddevice_available else "falta sounddevice",
            "accion": "Conceder acceso al micrófono a aplicaciones de escritorio en Windows.",
        },
        {
            "permiso": "Cámara (opcional, webcam → checklist)",
            "estado": "dependencia OK" if snap.cv2_available else "falta opencv",
            "accion": "Conceder acceso a la cámara solo si usarás lectura de objetos por webcam.",
        },
    ]


@dataclass
class ComputerUseResult:
    """Structured outcome returned by ``ComputerUseController.execute(...)``."""

    ok: bool
    action: ComputerUseActionKind
    status: str
    output: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    confirmation_prompt_es: str = ""
    error: str = ""


class ComputerUseController:
    """Thin unified Skydive-style Computer Use dispatcher over NOVA's real tools."""

    def __init__(
        self,
        *,
        capture_fn: Callable[[], dict[str, Any]] | None = None,
        guide_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        input_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        draw_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        operate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        risk_probe: FastRiskProbe | None = None,
        confirmation_gate: IrreversibleActionGate | None = None,
        enforce_confirmation_gate: bool = True,
    ) -> None:
        self._capture_fn = capture_fn
        self._guide_fn = guide_fn
        self._input_fn = input_fn
        self._draw_fn = draw_fn
        self._operate_fn = operate_fn
        self._risk_probe = risk_probe or FastRiskProbe()
        self._confirmation_gate = confirmation_gate or IrreversibleActionGate()
        self.enforce_confirmation_gate = bool(enforce_confirmation_gate)

    def execute(
        self,
        action: ComputerUseActionKind,
        payload: dict[str, Any] | None = None,
        *,
        user_confirmed: bool = False,
    ) -> ComputerUseResult:
        data = dict(payload or {})
        goal_text = str(data.get("goal") or data.get("description") or data.get("text") or "").strip()

        # Check Stage-1 risk probe + irreversible confirmation gate before mutating actions.
        if (
            self.enforce_confirmation_gate
            and action in ("click", "type", "hotkey", "operate")
            and goal_text
            and not user_confirmed
        ):
            probe_res = self._risk_probe.probe(goal_text)
            if probe_res.tier == "critical":
                gate_res = self._confirmation_gate.evaluate(goal_text)
                if gate_res.requires_confirmation:
                    return ComputerUseResult(
                        ok=True,
                        action=action,
                        status="awaiting_user_input",
                        output={"risk_tier": probe_res.tier, "category": gate_res.category},
                        requires_confirmation=True,
                        confirmation_prompt_es=gate_res.prompt_es,
                    )

        handler_map: dict[ComputerUseActionKind, Callable[[dict[str, Any]], dict[str, Any]] | None] = {
            "observe": (lambda _p: self._capture_fn()) if self._capture_fn is not None else None,
            "guide": self._guide_fn,
            "click": self._input_fn,
            "type": self._input_fn,
            "hotkey": self._input_fn,
            "scroll": self._input_fn,
            "draw": self._draw_fn,
            "operate": self._operate_fn,
        }
        fn = handler_map.get(action)
        if fn is None:
            return ComputerUseResult(
                ok=False,
                action=action,
                status="unavailable",
                error=f"Backend de computer use no configurado para '{action}'.",
            )

        if action in ("click", "type", "hotkey", "scroll"):
            data.setdefault("action", action)
        try:
            raw = fn(data)
        except Exception as exc:
            return ComputerUseResult(
                ok=False,
                action=action,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        out = dict(raw) if isinstance(raw, dict) else {"value": raw}
        ok = bool(out.get("ok", True))
        status = str(out.get("status") or ("completed" if ok else "failed"))
        return ComputerUseResult(
            ok=ok,
            action=action,
            status=status,
            output=out,
            error=str(out.get("error") or ""),
        )
