from __future__ import annotations

import ctypes
import os
import re
import time
import uuid
from ctypes import wintypes
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CMONITORS = 80

VIRTUAL_DESKTOP_ACTIONS: tuple[str, ...] = (
    "info",
    "next",
    "previous",
    "new",
    "close",
    "task_view",
)

VIRTUAL_DESKTOP_COMBOS: dict[str, str] = {
    "next": "ctrl+win+right",
    "previous": "ctrl+win+left",
    "new": "ctrl+win+d",
    "close": "ctrl+win+f4",
    "task_view": "win+tab",
}

CLIPBOARD_EDIT_ACTIONS: tuple[str, ...] = (
    "select_all",
    "copy",
    "cut",
    "paste",
    "undo",
    "redo",
    "save_check",
)

CLIPBOARD_EDIT_COMBOS: dict[str, str] = {
    "select_all": "ctrl+a",
    "copy": "ctrl+c",
    "cut": "ctrl+x",
    "paste": "ctrl+v",
    "undo": "ctrl+z",
    "redo": "ctrl+y",
}

_VD_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops"
_VD_LIMITATION_NOTE = (
    "Windows no expone mediante Win32 público el nombre o índice exacto del escritorio virtual "
    "activo; la información de registro puede estar ausente o desactualizada."
)
_UNSAVED_WORD_RE = re.compile(
    r"\b(?:unsaved|sin\s+guardar|no\s+guardad[oa]|modified|modificad[oa])\b",
    re.IGNORECASE,
)
_TRAILING_STAR_RE = re.compile(r"\*(?:\s*[-—–|]|$)")


def _normalize_action(raw: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())


def _lazy_windows_control() -> Any:
    from jarvis.tools import windows_control

    return windows_control


def _query_monitor_info() -> dict[str, Any]:
    """Safely queries monitor count and virtual screen bounds via Win32 GetSystemMetrics."""
    if os.name != "nt":
        return {"monitor_count": None, "virtual_screen": None}
    try:
        user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
        if user32 is None:
            return {"monitor_count": None, "virtual_screen": None}
        get_metric = user32.GetSystemMetrics
        raw_count = int(get_metric(SM_CMONITORS) or 0)
        left = int(get_metric(SM_XVIRTUALSCREEN) or 0)
        top = int(get_metric(SM_YVIRTUALSCREEN) or 0)
        width = int(get_metric(SM_CXVIRTUALSCREEN) or 0)
        height = int(get_metric(SM_CYVIRTUALSCREEN) or 0)
        virtual_screen = (
            {"left": left, "top": top, "width": width, "height": height}
            if width > 0 and height > 0
            else None
        )
        return {
            "monitor_count": raw_count if raw_count > 0 else None,
            "virtual_screen": virtual_screen,
        }
    except Exception:
        return {"monitor_count": None, "virtual_screen": None}


def _bytes_to_guid_list(raw: Any) -> list[str]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 16:
        return []
    guids: list[str] = []
    usable = len(raw) - (len(raw) % 16)
    for offset in range(0, usable, 16):
        chunk = bytes(raw[offset : offset + 16])
        try:
            guids.append(f"{{{str(uuid.UUID(bytes_le=chunk)).upper()}}}")
        except (ValueError, TypeError):
            continue
    return guids


def _query_virtual_desktop_registry() -> dict[str, Any]:
    """Best-effort read of Windows VirtualDesktops registry metadata; never throws."""
    empty = {
        "virtual_desktop_count": None,
        "current_desktop_index": None,
        "current_desktop_name": None,
        "desktop_ids_available": False,
        "desktop_index_available": False,
        "desktop_name_available": False,
        "registry_source_ok": False,
    }
    if os.name != "nt":
        return empty
    try:
        import winreg
    except Exception:
        return empty

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _VD_REGISTRY_PATH) as key:
            ids_raw: Any = None
            cur_raw: Any = None
            try:
                ids_raw, _ = winreg.QueryValueEx(key, "VirtualDesktopIDs")
            except OSError:
                ids_raw = None
            try:
                cur_raw, _ = winreg.QueryValueEx(key, "CurrentVirtualDesktop")
            except OSError:
                cur_raw = None

            desktop_ids = _bytes_to_guid_list(ids_raw)
            cur_ids = _bytes_to_guid_list(cur_raw)
            current_guid = cur_ids[0] if cur_ids else None

            desktop_count = len(desktop_ids) if desktop_ids else None
            current_index: int | None = None
            if current_guid and desktop_ids:
                for idx, gid in enumerate(desktop_ids, start=1):
                    if gid == current_guid:
                        current_index = idx
                        break

            current_name: str | None = None
            if current_guid:
                name_path = rf"{_VD_REGISTRY_PATH}\Desktops\{current_guid}"
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, name_path) as subkey:
                        raw_name, _ = winreg.QueryValueEx(subkey, "Name")
                        if isinstance(raw_name, str) and raw_name.strip():
                            current_name = raw_name.strip()
                except OSError:
                    current_name = None

            return {
                "virtual_desktop_count": desktop_count,
                "current_desktop_index": current_index,
                "current_desktop_name": current_name,
                "desktop_ids_available": bool(desktop_ids),
                "desktop_index_available": current_index is not None,
                "desktop_name_available": bool(current_name),
                "registry_source_ok": True,
            }
    except Exception:
        return empty


def _get_foreground_window_info(wc: Any | None = None) -> tuple[int, str]:
    """Reads foreground HWND and window title safely without throwing."""
    if os.name != "nt":
        return 0, ""
    try:
        hwnd = 0
        if wc is not None and callable(getattr(wc, "get_foreground_hwnd", None)):
            hwnd = int(wc.get_foreground_hwnd() or 0)
        else:
            user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
            if user32 is None:
                return 0, ""
            hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd <= 0:
            return 0, ""
        user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
        if user32 is None:
            return hwnd, ""
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if length <= 0:
            return hwnd, ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
        return hwnd, str(buf.value or "").strip()
    except Exception:
        return 0, ""


def _read_clipboard_safe(wc: Any) -> tuple[bool, str | None]:
    reader = getattr(wc, "_clipboard_read_text", None)
    if not callable(reader):
        return False, None
    try:
        res = reader()
        if isinstance(res, tuple) and len(res) == 2:
            ok, data = res
            return bool(ok), (str(data) if data is not None else None)
    except Exception:
        pass
    return False, None


def _detect_unsaved_indicators(title: str) -> tuple[bool, list[str]]:
    text = str(title or "").strip()
    if not text:
        return False, []
    reasons: list[str] = []
    if text.startswith("*"):
        reasons.append("leading_asterisk")
    elif _TRAILING_STAR_RE.search(text):
        reasons.append("asterisk_marker")
    if "•" in text:
        reasons.append("bullet_marker")
    if _UNSAVED_WORD_RE.search(text):
        reasons.append("unsaved_keyword")
    return bool(reasons), reasons


def manage_virtual_desktop(
    action: str = "info",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Query or control Windows virtual desktops via documented keyboard shortcuts."""
    norm = _normalize_action(action)
    if norm not in VIRTUAL_DESKTOP_ACTIONS:
        return {
            "ok": False,
            "verified": False,
            "action": norm,
            "supported_actions": list(VIRTUAL_DESKTOP_ACTIONS),
            "error": (
                f"Acción de escritorio virtual no válida: '{action}'. "
                f"Permitidas: {', '.join(VIRTUAL_DESKTOP_ACTIONS)}."
            ),
        }

    is_dry_run = bool(dry_run)
    if norm == "info":
        if os.name != "nt":
            return {
                "ok": True,
                "verified": False,
                "supported": False,
                "platform": os.name,
                "action": "info",
                "dry_run": is_dry_run,
                "monitor_count": None,
                "virtual_screen": None,
                "virtual_desktop_count": None,
                "current_desktop_index": None,
                "current_desktop_name": None,
                "desktop_ids_available": False,
                "desktop_index_available": False,
                "desktop_name_available": False,
                "note": "La consulta de escritorios virtuales solo está disponible en Windows.",
            }
        monitors = _query_monitor_info()
        vd_meta = _query_virtual_desktop_registry()
        return {
            "ok": True,
            "verified": True,
            "supported": True,
            "platform": os.name,
            "action": "info",
            "dry_run": is_dry_run,
            "monitor_count": monitors["monitor_count"],
            "virtual_screen": monitors["virtual_screen"],
            "virtual_desktop_count": vd_meta["virtual_desktop_count"],
            "current_desktop_index": vd_meta["current_desktop_index"],
            "current_desktop_name": vd_meta["current_desktop_name"],
            "desktop_ids_available": vd_meta["desktop_ids_available"],
            "desktop_index_available": vd_meta["desktop_index_available"],
            "desktop_name_available": vd_meta["desktop_name_available"],
            "registry_source_ok": vd_meta["registry_source_ok"],
            "note": _VD_LIMITATION_NOTE,
        }

    combo = VIRTUAL_DESKTOP_COMBOS[norm]
    if is_dry_run:
        return {
            "ok": True,
            "verified": True,
            "supported": os.name == "nt",
            "platform": os.name,
            "action": norm,
            "combo": combo,
            "dispatched": False,
            "dry_run": True,
            "desktop_index_available": False,
            "desktop_name_available": False,
            "note": _VD_LIMITATION_NOTE,
            "summary_es": f"Vista previa (dry_run): se enviaría '{combo}' para '{norm}'.",
        }

    if os.name != "nt":
        return {
            "ok": False,
            "verified": False,
            "supported": False,
            "platform": os.name,
            "action": norm,
            "combo": combo,
            "dispatched": False,
            "dry_run": False,
            "desktop_index_available": False,
            "desktop_name_available": False,
            "error": "El control de escritorios virtuales solo está disponible en Windows.",
            "note": _VD_LIMITATION_NOTE,
        }

    try:
        wc = _lazy_windows_control()
        sent = bool(wc.send_vk_combo(combo))
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "supported": True,
            "platform": os.name,
            "action": norm,
            "combo": combo,
            "dispatched": False,
            "dry_run": False,
            "desktop_index_available": False,
            "desktop_name_available": False,
            "error": f"Error al enviar '{combo}': {type(exc).__name__}: {exc}",
            "note": _VD_LIMITATION_NOTE,
        }

    result: dict[str, Any] = {
        "ok": sent,
        "verified": sent,
        "supported": True,
        "platform": os.name,
        "action": norm,
        "combo": combo,
        "dispatched": sent,
        "dry_run": False,
        "desktop_index_available": False,
        "desktop_name_available": False,
        "note": _VD_LIMITATION_NOTE,
        "summary_es": (
            f"Se envió '{combo}' para la acción '{norm}'."
            if sent
            else f"No se pudo enviar '{combo}' para la acción '{norm}'."
        ),
    }
    if not sent and norm == "close":
        vk_map = getattr(wc, "VK_MAP", None)
        if isinstance(vk_map, dict) and "f4" not in vk_map:
            result["error"] = (
                "windows_control.VK_MAP no incluye la tecla 'f4' (0x73) requerida para 'ctrl+win+f4'."
            )
    return result


def clipboard_edit_action(
    action: str,
    *,
    window_hint: str = "",
    check_clipboard: bool = True,
    settle_ms: int = 40,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute explicit, non-submitting text editing or clipboard actions safely."""
    norm = _normalize_action(action)
    if norm not in CLIPBOARD_EDIT_ACTIONS:
        return {
            "ok": False,
            "verified": False,
            "action": norm,
            "auto_submit": False,
            "supported_actions": list(CLIPBOARD_EDIT_ACTIONS),
            "error": (
                f"Acción de edición no válida: '{action}'. "
                f"Permitidas: {', '.join(CLIPBOARD_EDIT_ACTIONS)}."
            ),
        }

    clean_hint = str(window_hint or "").strip()
    is_dry_run = bool(dry_run)
    combo = CLIPBOARD_EDIT_COMBOS.get(norm)
    wants_clip_check = bool(check_clipboard) and norm in ("copy", "cut")

    try:
        clamped_settle_ms = max(0, min(500, int(settle_ms)))
    except (TypeError, ValueError):
        clamped_settle_ms = 40

    if is_dry_run:
        return {
            "ok": True,
            "verified": True,
            "supported": os.name == "nt",
            "platform": os.name,
            "action": norm,
            "combo": combo,
            "window_hint": clean_hint,
            "dispatched": False,
            "auto_submit": False,
            "will_check_clipboard": wants_clip_check,
            "dry_run": True,
            "summary_es": (
                f"Vista previa (dry_run): se comprobaría el título de la ventana activa para '{norm}'."
                if norm == "save_check"
                else f"Vista previa (dry_run): se enviaría '{combo}' sin pulsar Enter."
            ),
        }

    if os.name != "nt":
        return {
            "ok": False,
            "verified": False,
            "supported": False,
            "platform": os.name,
            "action": norm,
            "combo": combo,
            "window_hint": clean_hint,
            "dispatched": False,
            "auto_submit": False,
            "dry_run": False,
            "error": "Las acciones de edición y portapapeles de escritorio solo están disponibles en Windows.",
        }

    wc = _lazy_windows_control()
    focus_result: dict[str, Any] | None = None
    if clean_hint:
        try:
            focus_result = wc.focus_window_by_query(clean_hint)
        except Exception as exc:
            return {
                "ok": False,
                "verified": False,
                "action": norm,
                "combo": combo,
                "window_hint": clean_hint,
                "dispatched": False,
                "auto_submit": False,
                "dry_run": False,
                "error": f"Error al enfocar la ventana '{clean_hint}': {type(exc).__name__}: {exc}",
            }
        if not (isinstance(focus_result, dict) and focus_result.get("ok")):
            return {
                "ok": False,
                "verified": False,
                "action": norm,
                "combo": combo,
                "window_hint": clean_hint,
                "focus_result": focus_result,
                "dispatched": False,
                "auto_submit": False,
                "dry_run": False,
                "error": f"No se pudo enfocar la ventana '{clean_hint}'.",
            }

    if norm == "save_check":
        fg_hwnd, fg_title = _get_foreground_window_info(wc)
        has_unsaved, reasons = _detect_unsaved_indicators(fg_title)
        return {
            "ok": True,
            "verified": bool(fg_title),
            "supported": True,
            "platform": os.name,
            "action": "save_check",
            "combo": None,
            "window_hint": clean_hint,
            "focus_result": focus_result,
            "foreground_hwnd": fg_hwnd,
            "foreground_window_title": fg_title,
            "has_unsaved_indicator": has_unsaved,
            "unsaved_reasons": reasons,
            "dispatched": False,
            "auto_submit": False,
            "dry_run": False,
            "note": (
                "Comprobación heurística basada en el título de la ventana activa; "
                "no se enviaron teclas ni se guardó ningún archivo."
            ),
        }

    assert combo is not None
    hwnd_before, title_before = _get_foreground_window_info(wc)
    clip_before_ok = False
    clip_before_text: str | None = None
    if wants_clip_check:
        clip_before_ok, clip_before_text = _read_clipboard_safe(wc)

    try:
        sent = bool(wc.send_vk_combo(combo))
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "action": norm,
            "combo": combo,
            "window_hint": clean_hint,
            "focus_result": focus_result,
            "foreground_hwnd": hwnd_before,
            "foreground_window_title": title_before,
            "dispatched": False,
            "auto_submit": False,
            "dry_run": False,
            "error": f"Error al enviar '{combo}': {type(exc).__name__}: {exc}",
        }

    clip_after_ok = False
    clip_after_text: str | None = None
    if sent and wants_clip_check:
        if clamped_settle_ms > 0:
            time.sleep(clamped_settle_ms / 1000.0)
        clip_after_ok, clip_after_text = _read_clipboard_safe(wc)

    hwnd_after, title_after = _get_foreground_window_info(wc)

    clipboard_check_available = bool(wants_clip_check and clip_before_ok and clip_after_ok)
    clipboard_changed: bool | None = (
        bool(clip_after_text != clip_before_text) if clipboard_check_available else None
    )
    clipboard_before_len = (
        len(clip_before_text) if (clip_before_ok and isinstance(clip_before_text, str)) else None
    )
    clipboard_after_len = (
        len(clip_after_text) if (clip_after_ok and isinstance(clip_after_text, str)) else None
    )
    clipboard_has_text = bool(clip_after_text) if clip_after_ok else None

    result: dict[str, Any] = {
        "ok": sent,
        "verified": sent,
        "supported": True,
        "platform": os.name,
        "action": norm,
        "combo": combo,
        "window_hint": clean_hint,
        "focus_result": focus_result,
        "foreground_hwnd": hwnd_after or hwnd_before,
        "foreground_window_title": title_after or title_before,
        "dispatched": sent,
        "auto_submit": False,
        "dry_run": False,
        "clipboard_check_available": clipboard_check_available,
        "clipboard_changed": clipboard_changed,
        "clipboard_before_len": clipboard_before_len,
        "clipboard_after_len": clipboard_after_len,
        "clipboard_has_text": clipboard_has_text,
    }
    if sent and wants_clip_check and clipboard_check_available and not clipboard_changed:
        result["note"] = (
            "El portapapeles no cambió tras la acción "
            "(posiblemente no había texto seleccionado o el contenido ya era idéntico)."
        )
    elif not sent:
        result["error"] = f"No se pudo enviar '{combo}' para la acción '{norm}'."
    return result


def register_desktop_workspace_tools(registry: InMemoryToolRegistry) -> None:
    """Register virtual desktop workspace and safe explicit text-editing tools."""

    def _handle_virtual_desktop(args: dict[str, Any]) -> dict[str, Any]:
        return manage_virtual_desktop(
            action=str(args.get("action") or "info"),
            dry_run=bool(args.get("dry_run", False)),
        )

    def _verify_virtual_desktop(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        data = out if isinstance(out, dict) else {}
        return VerificationResult(
            verified=ok,
            strategy="virtual_desktop_dispatch",
            evidence={
                "action": data.get("action"),
                "combo": data.get("combo"),
                "dry_run": data.get("dry_run"),
                "dispatched": data.get("dispatched"),
                "monitor_count": data.get("monitor_count"),
                "desktop_index_available": data.get("desktop_index_available"),
                "desktop_name_available": data.get("desktop_name_available"),
            },
            message="" if ok else str(data.get("error") or "No se pudo gestionar el escritorio virtual."),
        )

    def _handle_clipboard_edit(args: dict[str, Any]) -> dict[str, Any]:
        raw_check = args.get("check_clipboard")
        return clipboard_edit_action(
            action=str(args.get("action") or ""),
            window_hint=str(args.get("window_hint") or ""),
            check_clipboard=True if raw_check is None else bool(raw_check),
            settle_ms=40 if args.get("settle_ms") is None else args["settle_ms"],
            dry_run=bool(args.get("dry_run", False)),
        )

    def _verify_clipboard_edit(_args: dict[str, Any], out: Any) -> VerificationResult:
        data = out if isinstance(out, dict) else {}
        ok = isinstance(out, dict) and bool(out.get("ok")) and data.get("auto_submit") is False
        return VerificationResult(
            verified=ok,
            strategy="foreground_and_clipboard_delta",
            evidence={
                "action": data.get("action"),
                "combo": data.get("combo"),
                "dry_run": data.get("dry_run"),
                "dispatched": data.get("dispatched"),
                "foreground_window_title": data.get("foreground_window_title"),
                "clipboard_changed": data.get("clipboard_changed"),
                "has_unsaved_indicator": data.get("has_unsaved_indicator"),
                "auto_submit": data.get("auto_submit"),
            },
            message="" if ok else str(data.get("error") or "No se pudo completar la acción de edición."),
        )

    registry.register(
        ToolSpec(
            name="manage_virtual_desktop",
            description=(
                "Consulta monitores/escritorios virtuales o cambia entre escritorios virtuales de Windows "
                "(info, next, previous, new, close, task_view) con soporte dry_run."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["desktop_workspace"],
            reversible=True,
            verification_strategy="virtual_desktop_dispatch",
            parameters_schema={
                "action": "string (info|next|previous|new|close|task_view)",
                "dry_run": "boolean",
            },
        ),
        _handle_virtual_desktop,
        _verify_virtual_desktop,
    )
    registry.register(
        ToolSpec(
            name="clipboard_edit_action",
            description=(
                "Ejecuta acciones explícitas y seguras de edición de texto/portapapeles "
                "(select_all, copy, cut, paste, undo, redo, save_check) sin pulsar Enter automáticamente."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["keyboard_input", "clipboard"],
            reversible=True,
            verification_strategy="foreground_and_clipboard_delta",
            parameters_schema={
                "action": "string (select_all|copy|cut|paste|undo|redo|save_check)",
                "window_hint": "string",
                "check_clipboard": "boolean",
                "settle_ms": "integer",
                "dry_run": "boolean",
            },
        ),
        _handle_clipboard_edit,
        _verify_clipboard_edit,
    )
