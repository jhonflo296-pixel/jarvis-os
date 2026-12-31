from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import re
import subprocess
import time
import urllib.parse
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.http_lazy import LazyHttpxClient
from jarvis.core.interfaces import SecretStore
from jarvis.tools.browser import CHROME_EXE, focus_chrome_foreground, resolve_chrome_profile
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import _downscale_jpeg_for_grounding, locate_element_on_screen
from jarvis.tools.windows_control import (
    enum_visible_windows,
    perform_click_at,
    send_unicode_text,
    send_vk_combo,
)
from jarvis.vision.capture import ScreenCaptureService, get_foreground_window_title

_MEETING_HTTP = LazyHttpxClient(lambda: httpx.Client(timeout=10.0))
_SW_RESTORE = 9
_VK_MENU = 0x12
_KEYEVENTF_KEYUP = 0x0002

_MEET_CODE_RE = re.compile(r"\b([a-z]{3})-?([a-z]{4})-?([a-z]{3})\b", flags=re.IGNORECASE)
_ZOOM_ID_RE = re.compile(r"^\D*(\d[\d\s\-]{7,13}\d)\D*$")
_CAPTCHA_TEXT_RE = re.compile(r"(?:captcha|recaptcha|turnstile|hcaptcha|verify you are human|iniciar sesi[oó]n)", re.IGNORECASE)

MEETING_PLATFORMS: dict[str, dict[str, Any]] = {
    "google_meet": {
        "hosts": ("meet.google.com",),
        "title_tokens": ("meet.google.com", "google meet"),
        "base_url": "https://meet.google.com",
    },
    "zoom": {
        "hosts": ("zoom.us", "app.zoom.us"),
        "title_tokens": ("zoom workplace", "zoom meeting", "zoom"),
        "base_url": "https://app.zoom.us/wc",
    },
    "teams": {
        "hosts": ("teams.microsoft.com", "teams.live.com"),
        "title_tokens": ("microsoft teams", "teams.microsoft.com"),
        "base_url": "https://teams.microsoft.com",
    },
    "jitsi": {
        "hosts": ("meet.jit.si",),
        "title_tokens": ("jitsi meet", "meet.jit.si"),
        "base_url": "https://meet.jit.si",
    },
    "webex": {
        "hosts": ("webex.com", "web.webex.com"),
        "title_tokens": ("webex", "cisco webex"),
        "base_url": "https://web.webex.com",
    },
    "whereby": {
        "hosts": ("whereby.com",),
        "title_tokens": ("whereby",),
        "base_url": "https://whereby.com",
    },
    "discord": {
        "hosts": ("discord.com", "discord.gg"),
        "title_tokens": ("discord",),
        "base_url": "https://discord.com/app",
    },
}

MEETING_SHORTCUTS: dict[str, dict[str, str]] = {
    "google_meet": {
        "toggle_mic": "ctrl+d",
        "toggle_cam": "ctrl+e",
        "raise_hand": "ctrl+alt+h",
        "toggle_captions": "c",
    },
    "zoom": {
        "toggle_mic": "alt+a",
        "toggle_cam": "alt+v",
        "raise_hand": "alt+y",
        "open_chat": "alt+h",
        "leave": "alt+q",
    },
    "teams": {
        "toggle_mic": "ctrl+shift+m",
        "toggle_cam": "ctrl+shift+o",
        "raise_hand": "ctrl+shift+k",
        "leave": "ctrl+shift+h",
    },
    "jitsi": {
        "toggle_mic": "m",
        "toggle_cam": "v",
        "raise_hand": "r",
        "open_chat": "c",
    },
    "webex": {
        "toggle_mic": "ctrl+m",
        "toggle_cam": "ctrl+shift+v",
        "raise_hand": "ctrl+shift+r",
    },
    "discord": {
        "toggle_mic": "ctrl+shift+m",
    },
}


def _detect_platform_from_hint(hint: str) -> str:
    low = (hint or "").strip().lower()
    if "zoom" in low:
        return "zoom"
    if "teams" in low:
        return "teams"
    if "jitsi" in low:
        return "jitsi"
    if "webex" in low:
        return "webex"
    if "whereby" in low:
        return "whereby"
    if "discord" in low:
        return "discord"
    if "meet" in low or "google" in low:
        return "google_meet"
    return ""


def parse_meeting_target(raw_target: str, platform_hint: str = "") -> dict[str, Any]:
    """Normalizes meeting links, Google Meet codes, Zoom IDs, Jitsi rooms, or in-screen join requests."""
    clean = (raw_target or "").strip()
    hinted_plat = _detect_platform_from_hint(platform_hint)

    if not clean:
        return {
            "platform": hinted_plat or "google_meet",
            "url": "",
            "meeting_code": "",
            "join_current_screen": True,
        }

    low = clean.lower()

    # Instant meeting creation keywords
    if low in ("new", "nueva", "crear", "nueva llamada", "crear llamada", "nueva reunion", "nueva reunión"):
        if hinted_plat == "jitsi":
            room = f"JarvisSala-{int(time.time()) % 100000}"
            return {"platform": "jitsi", "url": f"https://meet.jit.si/{room}", "meeting_code": room, "join_current_screen": False}
        plat = hinted_plat or "google_meet"
        url = "https://meet.google.com/new" if plat == "google_meet" else MEETING_PLATFORMS[plat]["base_url"]
        return {"platform": plat, "url": url, "meeting_code": "new", "join_current_screen": False}

    # Explicit or schemeless URL (rejecting unsafe schemes such as javascript:/file:/data:)
    raw_scheme = urllib.parse.urlparse(clean).scheme.lower()
    if raw_scheme in ("javascript", "vbscript", "data", "file"):
        return {
            "platform": hinted_plat or "google_meet",
            "url": "",
            "meeting_code": "",
            "join_current_screen": True,
            "rejected_scheme": raw_scheme,
        }
    url_candidate = clean
    if not low.startswith(("http://", "https://")) and "." in clean and " " not in clean and "://" not in clean:
        url_candidate = f"https://{clean}"
    parsed = urllib.parse.urlparse(url_candidate)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        host = parsed.netloc.lower()
        detected = hinted_plat or "generic_webrtc"
        for plat_name, spec in MEETING_PLATFORMS.items():
            if any(h in host for h in spec["hosts"]):
                detected = plat_name
                break
        code = parsed.path.strip("/").split("/")[-1] if parsed.path.strip("/") else ""
        return {"platform": detected, "url": url_candidate, "meeting_code": code, "join_current_screen": False}

    # Google Meet pure code (abc-defg-hij or abcdefghij)
    m_code = _MEET_CODE_RE.fullmatch(clean.replace(" ", ""))
    if m_code and hinted_plat in ("", "google_meet"):
        formatted = f"{m_code.group(1)}-{m_code.group(2)}-{m_code.group(3)}".lower()
        return {
            "platform": "google_meet",
            "url": f"https://meet.google.com/{formatted}",
            "meeting_code": formatted,
            "join_current_screen": False,
        }

    # Zoom numeric ID (9-11 digits)
    m_zoom = _ZOOM_ID_RE.match(clean)
    if m_zoom:
        digits = re.sub(r"\D", "", m_zoom.group(1))
        if 9 <= len(digits) <= 11:
            return {
                "platform": "zoom",
                "url": f"https://app.zoom.us/wc/join/{digits}",
                "meeting_code": digits,
                "join_current_screen": False,
            }

    # Jitsi room slug
    if hinted_plat == "jitsi":
        slug = re.sub(r"[^a-zA-Z0-9_-]", "", clean.replace(" ", "-")) or f"JarvisSala-{int(time.time()) % 10000}"
        return {"platform": "jitsi", "url": f"https://meet.jit.si/{slug}", "meeting_code": slug, "join_current_screen": False}

    base_plat = hinted_plat or "google_meet"
    return {
        "platform": base_plat,
        "url": MEETING_PLATFORMS.get(base_plat, MEETING_PLATFORMS["google_meet"])["base_url"],
        "meeting_code": clean,
        "join_current_screen": False,
    }


def _match_platform_in_title(title: str) -> str:
    low = (title or "").lower()
    if not low:
        return ""
    for plat, spec in MEETING_PLATFORMS.items():
        if any(tok in low for tok in spec["title_tokens"]):
            return plat
    if _MEET_CODE_RE.search(low) and ("chrome" in low or "edge" in low):
        return "google_meet"
    return ""


def detect_active_meeting_window(
    windows: list[dict[str, Any]] | None = None,
    foreground_title: str | None = None,
) -> dict[str, Any]:
    """Detects an open video meeting window across active desktop or browser tabs."""
    fg = get_foreground_window_title() if foreground_title is None else foreground_title
    fg_plat = _match_platform_in_title(fg)
    if fg_plat:
        return {"found": True, "platform": fg_plat, "title": fg, "hwnd": 0}

    win_list = enum_visible_windows() if windows is None else windows
    for w in win_list:
        title = str(w.get("title") or "")
        plat = _match_platform_in_title(title)
        if plat:
            return {"found": True, "platform": plat, "title": title, "hwnd": int(w.get("hwnd") or 0)}

    return {"found": False, "platform": "", "title": fg, "hwnd": 0}


def focus_hwnd(hwnd: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    user32 = ctypes.windll.user32
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.keybd_event(_VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


def _scale_xy(x_norm: Any, y_norm: Any, width: int, height: int) -> list[int] | None:
    if x_norm is None or y_norm is None:
        return None
    try:
        xf = float(x_norm)
        yf = float(y_norm)
        if not (math.isfinite(xf) and math.isfinite(yf)):
            return None
        xn = max(0, min(1000, int(round(xf))))
        yn = max(0, min(1000, int(round(yf))))
    except (TypeError, ValueError, OverflowError):
        return None
    w = max(10, int(width))
    h = max(10, int(height))
    px = max(2, min(w - 2, int(round((xn / 1000.0) * w))))
    py = max(2, min(h - 2, int(round((yn / 1000.0) * h))))
    return [px, py]


def _extract_interaction_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    for step in payload.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for c in step.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "text":
                    parts.append(str(c.get("text") or ""))
    return "".join(parts)


def _safe_lobby_wait(val: Any, default: float = 3.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return min(6.0, max(0.5, num))


def _configure_lobby_and_join(
    *,
    lobby: dict[str, Any],
    platform: str,
    mute_mic: bool,
    disable_cam: bool,
    guest_name: str,
    auto_click: bool,
    dry_run: bool,
    event_bus: Any,
    emit_cursor: Any,
) -> tuple[str, list[str]]:
    actions_taken: list[str] = []
    shortcuts = MEETING_SHORTCUTS.get(platform, {})

    if (lobby.get("mic_is_on") is True and mute_mic) or (lobby.get("mic_is_on") is False and not mute_mic):
        if not dry_run:
            if lobby.get("mic_xy"):
                perform_click_at(lobby["mic_xy"][0], lobby["mic_xy"][1], event_bus=event_bus, label="Micrófono")
            elif "toggle_mic" in shortcuts:
                send_vk_combo(shortcuts["toggle_mic"])
            time.sleep(0.1)
        actions_taken.append("mic_muted" if mute_mic else "mic_unmuted")

    if (lobby.get("cam_is_on") is True and disable_cam) or (lobby.get("cam_is_on") is False and not disable_cam):
        if not dry_run:
            if lobby.get("cam_xy"):
                perform_click_at(lobby["cam_xy"][0], lobby["cam_xy"][1], event_bus=event_bus, label="Cámara")
            elif "toggle_cam" in shortcuts:
                send_vk_combo(shortcuts["toggle_cam"])
            time.sleep(0.1)
        actions_taken.append("cam_disabled" if disable_cam else "cam_enabled")

    if guest_name and lobby.get("name_box_xy"):
        if not dry_run:
            perform_click_at(lobby["name_box_xy"][0], lobby["name_box_xy"][1], event_bus=event_bus, label="Nombre")
            time.sleep(0.08)
            send_vk_combo("ctrl+a")
            send_unicode_text(guest_name)
        actions_taken.append("guest_name_filled")

    meeting_status = "lobby_opened"
    if lobby.get("already_in_call"):
        meeting_status = "joined"
    elif auto_click and lobby.get("join_found") and lobby.get("join_xy"):
        jx, jy = lobby["join_xy"]
        emit_cursor("click", xy=[jx, jy], label=lobby.get("join_label") or "Unirse")
        if not dry_run:
            perform_click_at(jx, jy, event_bus=event_bus, label=lobby.get("join_label") or "Unirse")
        jlow = (lobby.get("join_label") or "").lower()
        meeting_status = "asked_to_join" if ("solicitar" in jlow or "ask" in jlow or "request" in jlow) else "joined"
        actions_taken.append(f"clicked:{lobby.get('join_label') or 'join'}")

    return meeting_status, actions_taken


def _summarize_meeting_with_vision(
    capture_service: ScreenCaptureService,
    *,
    api_key: str,
    platform: str,
    title: str,
    focus_topic: str,
) -> str:
    if not api_key:
        return ""
    cap_fn = getattr(capture_service, "capture_stream_jpeg", None)
    cap = cap_fn(1280, 720, 68) if callable(cap_fn) else capture_service.capture_screen(with_local_ocr=False)
    jpeg = cap.get("jpeg_bytes") if isinstance(cap, dict) else None
    if not (isinstance(cap, dict) and cap.get("ok") and isinstance(jpeg, bytes) and jpeg):
        return ""
    b64 = base64.b64encode(jpeg).decode("ascii")
    try:
        resp = _MEETING_HTTP.post(
            "https://generativelanguage.googleapis.com/v1/interactions",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "model": "gemini-3.1-flash-lite",
                "store": False,
                "input": [{
                    "type": "user_input",
                    "content": [
                        {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                        {
                            "type": "text",
                            "text": (
                                f"Reunión activa ({platform}: '{title}'). Resume en español participantes visibles, "
                                f"subtítulos/diapositivas y acuerdos clave. {('Enfoque: ' + focus_topic) if focus_topic else ''}"
                            ),
                        },
                    ],
                }],
            },
        )
        if resp.status_code == 200:
            return _extract_interaction_text(resp.json())
    except Exception:
        pass
    return ""


def inspect_and_ground_meeting_lobby(
    jpeg_bytes: bytes,
    width: int,
    height: int,
    *,
    api_key: str,
    platform: str,
    lobby_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyzes a meeting pre-call lobby/screen in one Vision pass and detects CAPTCHA/login gates."""
    raw: dict[str, Any]
    if lobby_override is not None:
        raw = dict(lobby_override)
    else:
        if not api_key or not jpeg_bytes:
            return {"ok": False, "blocked_by_captcha_or_login": False, "join_found": False}
        prompt = (
            f"Analiza la pantalla actual de videollamada ({platform}, resolución {width}x{height}). "
            "Responde ÚNICAMENTE con un objeto JSON válido:\n"
            '{"blocked_by_captcha_or_login": false, "block_reason": "", '
            '"mic_is_on": true|false|null, "mic_x_norm": 0..1000|null, "mic_y_norm": 0..1000|null, '
            '"cam_is_on": true|false|null, "cam_x_norm": 0..1000|null, "cam_y_norm": 0..1000|null, '
            '"name_box_x_norm": 0..1000|null, "name_box_y_norm": 0..1000|null, '
            '"join_found": true|false, "join_label": "Unirse ahora|Solicitar unirse|Join|...", '
            '"join_x_norm": 0..1000|null, "join_y_norm": 0..1000|null, "already_in_call": false}'
        )
        b64 = base64.b64encode(_downscale_jpeg_for_grounding(jpeg_bytes, max_w=960, max_h=540, quality=62)).decode("ascii")
        try:
            resp = _MEETING_HTTP.post(
                "https://generativelanguage.googleapis.com/v1/interactions",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "model": "gemini-3.1-flash-lite",
                    "store": False,
                    "input": [
                        {
                            "type": "user_input",
                            "content": [
                                {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                                {"type": "text", "text": prompt},
                            ],
                        }
                    ],
                },
            )
            if resp.status_code != 200:
                return {"ok": False, "blocked_by_captcha_or_login": False, "join_found": False, "error": f"HTTP {resp.status_code}"}
            txt = _extract_interaction_text(resp.json())
            m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            parsed_raw = json.loads(m.group(0) if m else txt)
            if not isinstance(parsed_raw, dict):
                return {"ok": False, "blocked_by_captcha_or_login": False, "join_found": False, "error": "InvalidLobbyJson"}
            raw = parsed_raw
        except Exception as exc:
            return {"ok": False, "blocked_by_captcha_or_login": False, "join_found": False, "error": type(exc).__name__}

    block_reason = str(raw.get("block_reason") or "").strip()
    blocked = bool(raw.get("blocked_by_captcha_or_login", False)) or bool(_CAPTCHA_TEXT_RE.search(block_reason))
    return {
        "ok": True,
        "blocked_by_captcha_or_login": blocked,
        "block_reason": block_reason,
        "mic_is_on": raw.get("mic_is_on"),
        "mic_xy": _scale_xy(raw.get("mic_x_norm"), raw.get("mic_y_norm"), width, height),
        "cam_is_on": raw.get("cam_is_on"),
        "cam_xy": _scale_xy(raw.get("cam_x_norm"), raw.get("cam_y_norm"), width, height),
        "name_box_xy": _scale_xy(raw.get("name_box_x_norm"), raw.get("name_box_y_norm"), width, height),
        "join_found": bool(raw.get("join_found", False)),
        "join_label": str(raw.get("join_label") or "").strip(),
        "join_xy": _scale_xy(raw.get("join_x_norm"), raw.get("join_y_norm"), width, height),
        "already_in_call": bool(raw.get("already_in_call", False)),
    }


def register_meeting_tools(
    registry: InMemoryToolRegistry,
    *,
    capture_service: ScreenCaptureService,
    secrets: SecretStore,
    learning: Any = None,
    event_bus: Any = None,
    meet_participant: Any = None,
) -> None:
    """Registers universal video meeting tools + independent participant & social learning tools."""

    def _emit_cursor(state: str, *, xy: list[int] | None = None, label: str = "") -> None:
        if event_bus is None:
            return
        payload: dict[str, Any] = {"state": state, "label": label}
        if xy:
            payload["x"], payload["y"] = int(xy[0]), int(xy[1])
        event_bus.publish("agent.cursor", payload)

    def join_video_meeting(args: dict[str, Any]) -> dict[str, Any]:
        raw_link = str(args.get("link_or_code") or "").strip()
        platform_hint = str(args.get("platform_hint") or "").strip()
        profile_hint = str(args.get("profile_hint") or "").strip()
        explicit_as_participant = "as_participant" in args
        as_participant = bool(args.get("as_participant", True))
        participant_name = str(args.get("participant_name") or args.get("guest_name") or "NOVA").strip() or "NOVA"
        disable_cam = bool(args.get("disable_cam_on_join", True))
        auto_click = bool(args.get("auto_click_join", True))
        guest_name = str(args.get("guest_name") or "").strip()
        lobby_wait_s = _safe_lobby_wait(args.get("lobby_wait_s", 3.0))
        dry_run = bool(args.get("dry_run", False))
        lobby_ov = args.get("lobby_override")
        cdp_ov = args.get("cdp_override")

        target = parse_meeting_target(raw_link, platform_hint)
        if target.get("rejected_scheme"):
            return {
                "ok": False,
                "meeting_status": "invalid_url_scheme",
                "platform": target["platform"],
                "error": f"Esquema de URL no permitido para videollamadas: '{target['rejected_scheme']}'.",
            }
        platform = target["platform"]
        url = target["url"]

        use_independent = (
            meet_participant is not None
            and lobby_ov is None
            and as_participant
            and (explicit_as_participant or not profile_hint)
        )
        if use_independent:
            mute_mic = bool(args.get("mute_mic_on_join", False))
            out = meet_participant.join_as_participant(
                url,
                platform=platform,
                participant_name=participant_name,
                mute_mic_on_join=mute_mic,
                disable_cam_on_join=disable_cam,
                lobby_wait_s=lobby_wait_s,
                dry_run=dry_run,
                cdp_override=cdp_ov,
            )
            out["meeting_code"] = target["meeting_code"]
            return out

        mute_mic = bool(args.get("mute_mic_on_join", True))
        prof_dir = ""
        prof_label = "default"
        if profile_hint:
            resolved = resolve_chrome_profile(profile_hint)
            if resolved:
                prof_dir, prof_label = resolved

        try:
            if not target["join_current_screen"] and url and not dry_run:
                if not CHROME_EXE.exists():
                    raise FileNotFoundError("Google Chrome no está instalado en la ruta esperada.")
                cmd = [str(CHROME_EXE)]
                if prof_dir:
                    cmd.append(f"--profile-directory={prof_dir}")
                cmd.append(url)
                subprocess.Popen(cmd, shell=False)
                deadline = time.monotonic() + lobby_wait_s
                while time.monotonic() < deadline:
                    time.sleep(0.35)
                    if detect_active_meeting_window().get("found"):
                        break
                focus_chrome_foreground()

            api_key = secrets.get_secret("GEMINI_API_KEY") or ""
            if dry_run and lobby_ov is not None:
                cap = {"ok": True, "jpeg_bytes": b"", "width": 1920, "height": 1080}
            else:
                cap = capture_service.capture_screen(with_local_ocr=False)
                if not cap.get("ok"):
                    return {
                        "ok": False,
                        "meeting_status": "screen_blocked",
                        "platform": platform,
                        "url": url,
                        "reason": cap.get("reason", "No se pudo capturar pantalla para revisar la antesala."),
                    }

            lobby = inspect_and_ground_meeting_lobby(
                cap.get("jpeg_bytes") or b"",
                int(cap.get("width") or 1920),
                int(cap.get("height") or 1080),
                api_key=api_key,
                platform=platform,
                lobby_override=lobby_ov,
            )

            if lobby.get("blocked_by_captcha_or_login"):
                return {
                    "ok": False,
                    "blocked_by_auth_or_captcha": True,
                    "meeting_status": "blocked_by_auth_or_captcha",
                    "platform": platform,
                    "url": url,
                    "reason": lobby.get("block_reason") or "Se detectó inicio de sesión o verificación CAPTCHA en pantalla.",
                }

            meeting_status, actions_taken = _configure_lobby_and_join(
                lobby=lobby,
                platform=platform,
                mute_mic=mute_mic,
                disable_cam=disable_cam,
                guest_name=guest_name,
                auto_click=auto_click,
                dry_run=dry_run,
                event_bus=event_bus,
                emit_cursor=_emit_cursor,
            )

            return {
                "ok": True,
                "meeting_status": meeting_status,
                "platform": platform,
                "url": url,
                "meeting_code": target["meeting_code"],
                "profile_directory": prof_dir or "default",
                "profile_label": prof_label,
                "mic_muted": mute_mic,
                "cam_disabled": disable_cam,
                "actions_taken": actions_taken,
                "dry_run": dry_run,
            }
        finally:
            _emit_cursor("idle", label="")

    def verify_join(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="meeting_session_joined_or_lobby")
        ok = bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="meeting_session_joined_or_lobby",
            evidence={
                "meeting_status": out.get("meeting_status"),
                "platform": out.get("platform"),
                "url": out.get("url"),
            },
        )

    def control_video_meeting(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").strip().lower()
        chat_msg = str(args.get("chat_message") or "").strip()
        platform_hint = str(args.get("platform_hint") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        grounding_ov = args.get("grounding_override")

        if (
            meet_participant is not None
            and grounding_ov is None
            and (meet_participant.is_active_in_call or getattr(meet_participant, "_ws", None) is not None)
        ):
            return meet_participant.control(action, chat_message=chat_msg, dry_run=dry_run)

        detected = detect_active_meeting_window()
        platform = _detect_platform_from_hint(platform_hint) or detected.get("platform") or "google_meet"
        if not dry_run and detected.get("hwnd"):
            focus_hwnd(int(detected["hwnd"]))
        elif not dry_run and platform != "zoom":
            focus_chrome_foreground()

        if action == "status":
            return {
                "ok": True,
                "meeting_action": "status",
                "platform": platform,
                "window_title": detected.get("title", ""),
                "active_meeting_found": bool(detected.get("found")),
            }

        shortcuts = MEETING_SHORTCUTS.get(platform, MEETING_SHORTCUTS["google_meet"])
        method = "shortcut"
        clicked_xy: list[int] | None = None

        if action in ("toggle_mic", "toggle_cam", "raise_hand", "toggle_captions") and action in shortcuts:
            combo = shortcuts[action]
            if not dry_run:
                send_vk_combo(combo)
            method = f"hotkey:{combo}"
        elif action == "send_chat":
            if not chat_msg:
                return {"ok": False, "meeting_action": action, "platform": platform, "error": "Mensaje vacío."}
            if not dry_run:
                if "open_chat" in shortcuts:
                    send_vk_combo(shortcuts["open_chat"])
                    time.sleep(0.25)
                send_unicode_text(chat_msg)
                send_vk_combo("enter")
            method = "chat_send_unicode"
        elif action == "leave":
            if "leave" in shortcuts and grounding_ov is None:
                if not dry_run:
                    send_vk_combo(shortcuts["leave"])
                method = f"hotkey:{shortcuts['leave']}"
            else:
                api_key = secrets.get_secret("GEMINI_API_KEY") or ""
                if dry_run and grounding_ov is not None:
                    cap = {"ok": True, "jpeg_bytes": b"", "width": 1920, "height": 1080}
                else:
                    cap = capture_service.capture_screen(with_local_ocr=False)
                if cap.get("ok"):
                    pos = locate_element_on_screen(
                        cap.get("jpeg_bytes") or b"",
                        int(cap.get("width") or 1920),
                        int(cap.get("height") or 1080),
                        "Botón rojo colgar o salir de la llamada (Leave / End call)",
                        api_key=api_key,
                        override_result=grounding_ov,
                    )
                    if pos.get("found"):
                        clicked_xy = [pos["px"], pos["py"]]
                        if not dry_run:
                            perform_click_at(pos["px"], pos["py"], event_bus=event_bus, label="Salir llamada")
                        method = "visual_leave_click"
        else:
            return {"ok": False, "meeting_action": action, "platform": platform, "error": f"Acción no soportada: {action}"}

        return {
            "ok": True,
            "meeting_action": action,
            "platform": platform,
            "window_title": detected.get("title", ""),
            "method": method,
            "target_xy": clicked_xy,
            "dry_run": dry_run,
        }

    def verify_control(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="meeting_control_executed",
            evidence={"meeting_action": (out or {}).get("meeting_action"), "platform": (out or {}).get("platform")},
        )

    def summarize_live_meeting(args: dict[str, Any]) -> dict[str, Any]:
        focus_topic = str(args.get("focus_topic") or "").strip()
        save_to_memory = bool(args.get("save_to_memory", True))
        detected = detect_active_meeting_window()
        platform = detected.get("platform") or "videollamada"
        title = detected.get("title") or get_foreground_window_title()

        api_key = secrets.get_secret("GEMINI_API_KEY") or ""
        summary_text = _summarize_meeting_with_vision(
            capture_service,
            api_key=api_key,
            platform=platform,
            title=title,
            focus_topic=focus_topic,
        )

        if not summary_text.strip():
            cap_ocr = capture_service.capture_screen(with_local_ocr=True)
            ocr_txt = str(cap_ocr.get("ocr_text") or "").strip()
            summary_text = (
                f"Reunión '{title or platform}': {ocr_txt[:360]}"
                if ocr_txt
                else f"Reunión activa detectada en {platform} ('{title or 'ventana actual'}') sin subtítulos OCR visibles."
            )

        summary_clean = summary_text.strip()
        saved = False
        if save_to_memory and learning is not None and summary_clean:
            topic = f"Notas reunión {platform}: {title[:38] or 'en curso'}"
            learn_res = learning.learn(
                topic,
                summary_clean,
                category="procedimiento",
                source="meeting_summary",
                tags=["reunion", platform],
            )
            saved = bool(learn_res.get("ok"))

        return {
            "ok": True,
            "platform": platform,
            "window_title": title,
            "meeting_summary": summary_clean,
            "saved_to_memory": saved,
        }

    def verify_summary(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("meeting_summary"))
        return VerificationResult(
            verified=ok,
            strategy="meeting_screen_summary",
            evidence={"platform": (out or {}).get("platform"), "saved": (out or {}).get("saved_to_memory")},
        )

    def setup_agent_meeting_account(args: dict[str, Any]) -> dict[str, Any]:
        if meet_participant is None:
            return {"ok": False, "error": "Puente de participante Meet no inicializado."}
        url = str(args.get("url") or "https://accounts.google.com").strip() or "https://accounts.google.com"
        dry_run = bool(args.get("dry_run", False))
        return meet_participant.open_account_setup(url=url, dry_run=dry_run)

    def verify_account_setup(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("profile_dir"))
        return VerificationResult(
            verified=ok,
            strategy="agent_meet_profile_ready",
            evidence={"profile_dir": (out or {}).get("profile_dir"), "has_saved_state": (out or {}).get("has_saved_profile_state")},
        )

    def interact_with_meeting_participants(args: dict[str, Any]) -> dict[str, Any]:
        if meet_participant is None:
            return {"ok": False, "error": "Puente de participante Meet no inicializado."}
        return meet_participant.interact_and_learn(
            say_text=str(args.get("say_text") or ""),
            chat_message=str(args.get("chat_message") or ""),
            notes=str(args.get("notes") or ""),
            learn_participants=bool(args.get("learn_participants", True)),
        )

    def verify_interact(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="meet_participant_interaction",
            evidence={
                "participants_count": len((out or {}).get("participants") or []),
                "saved_experience": (out or {}).get("saved_experience"),
            },
        )

    registry.register(
        ToolSpec(
            name="join_video_meeting",
            description="Une a JARVIS como participante autónomo (audio WebRTC propio) o vía navegador a Google Meet, Zoom, Microsoft Teams, Jitsi, Webex o Whereby configurando mic/cámara y respetando CAPTCHA/login.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_navigation", "meeting_join"],
            verification_strategy="meeting_session_joined_or_lobby",
            parameters_schema={
                "link_or_code": "string",
                "platform_hint": "string",
                "profile_hint": "string",
                "as_participant": "boolean",
                "participant_name": "string",
                "mute_mic_on_join": "boolean",
                "disable_cam_on_join": "boolean",
                "guest_name": "string",
            },
        ),
        join_video_meeting,
        verify_join,
    )
    registry.register(
        ToolSpec(
            name="control_video_meeting",
            description="Controla una videollamada activa (silenciar/activar micrófono, cámara, levantar mano, subtítulos, enviar chat o salir de la llamada).",
            risk_level=RiskLevel.R1,
            side_effects=["meeting_control"],
            verification_strategy="meeting_control_executed",
            parameters_schema={"action": "string", "chat_message": "string", "platform_hint": "string"},
        ),
        control_video_meeting,
        verify_control,
    )
    registry.register(
        ToolSpec(
            name="summarize_live_meeting",
            description="Captura y resume participantes, diapositivas y subtítulos visibles de una videollamada en curso guardando notas en memoria.",
            risk_level=RiskLevel.R0,
            verification_strategy="meeting_screen_summary",
            parameters_schema={"focus_topic": "string", "save_to_memory": "boolean"},
        ),
        summarize_live_meeting,
        verify_summary,
    )
    registry.register(
        ToolSpec(
            name="setup_agent_meeting_account",
            description="Abre el perfil aislado de Chrome propio de JARVIS (data/agent_meet_profile) para iniciar sesión una sola vez con su cuenta independiente de Google.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_navigation"],
            verification_strategy="agent_meet_profile_ready",
            parameters_schema={"url": "string", "dry_run": "boolean"},
        ),
        setup_agent_meeting_account,
        verify_account_setup,
    )
    registry.register(
        ToolSpec(
            name="interact_with_meeting_participants",
            description="Consulta e interactúa con los participantes activos de Google Meet, envía mensajes o registra nombres y experiencia social en memoria continua.",
            risk_level=RiskLevel.R1,
            side_effects=["meeting_control", "memory_write"],
            verification_strategy="meet_participant_interaction",
            parameters_schema={"say_text": "string", "chat_message": "string", "notes": "string", "learn_participants": "boolean"},
        ),
        interact_with_meeting_participants,
        verify_interact,
    )
