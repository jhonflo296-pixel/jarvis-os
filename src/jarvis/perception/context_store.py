from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from jarvis.observability.logging import redact_secrets


def _redact_obj(val: Any) -> Any:
    if isinstance(val, str):
        return redact_secrets(val)
    if isinstance(val, dict):
        return {str(k): _redact_obj(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_obj(x) for x in val]
    return val


class ContextStore:
    """
    Thread-safe live digital environment context store (JARVIS v5.0).
    Explicitly separates:
    - `direct_observations`: timestamped facts measured from OS/hardware/browser/screen APIs.
    - `inferences`: derived context labels (activity summary, mode classification, staleness).
    - `unknown_or_unavailable`: sensors, devices, or blocked surfaces that could not be observed.
    Never persists raw passwords, OTP codes, cookies, or historical screenshot binaries.
    """

    def __init__(self, *, max_events: int = 250) -> None:
        self._lock = threading.RLock()
        self._paused: bool = False
        self._session_paused = False
        self._announce_changes: bool = False
        self._active_window: dict[str, Any] = {}
        self._open_windows: list[dict[str, Any]] = []
        self._active_browser: dict[str, Any] = {}
        self._screen_observation: dict[str, Any] = {}
        self._telemetry: dict[str, Any] = {}
        self._android: dict[str, Any] = {"adb_available": False, "devices": [], "status": "no_consultado"}
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._last_screen_update_ts: float = 0.0
        self._last_telemetry_update_ts: float = 0.0

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused or self._session_paused

    @property
    def announce_changes(self) -> bool:
        with self._lock:
            return self._announce_changes

    def set_session_paused(self, paused: bool) -> None:
        """Release only the voice/desktop hold, never a manual pause or emergency stop."""
        with self._lock:
            self._session_paused = bool(paused)

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self._paused = bool(paused)
            self.record_event("perception.paused" if self._paused else "perception.resumed", {"paused": self._paused})
            return self._paused or self._session_paused

    def set_announce_changes(self, announce: bool) -> bool:
        with self._lock:
            self._announce_changes = bool(announce)
            return self._announce_changes

    def record_event(self, kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        evt = {
            "ts": time.time(),
            "mono": time.monotonic(),
            "kind": str(kind),
            "payload": _redact_obj(payload or {}),
        }
        with self._lock:
            self._recent_events.append(evt)
        return evt

    def update_window_state(
        self,
        *,
        active_window: dict[str, Any] | None,
        open_windows: list[dict[str, Any]] | None = None,
        source: str = "win32",
    ) -> None:
        if not isinstance(active_window, dict):
            return
        clean_active = _redact_obj(dict(active_window))
        clean_active.setdefault("timestamp", time.time())
        clean_active.setdefault("source", source)
        with self._lock:
            prev_hwnd = self._active_window.get("hwnd")
            prev_title = self._active_window.get("title")
            self._active_window = clean_active
            if isinstance(open_windows, list):
                self._open_windows = _redact_obj([w for w in open_windows[:80] if isinstance(w, dict)])
            if clean_active.get("hwnd") != prev_hwnd or clean_active.get("title") != prev_title:
                self.record_event(
                    "window.focus_changed",
                    {
                        "title": clean_active.get("title", ""),
                        "process_name": clean_active.get("process_name", ""),
                        "pid": clean_active.get("pid"),
                        "display_mode": clean_active.get("display_mode", "unknown"),
                        "category": clean_active.get("category", "unknown"),
                        "source": source,
                    },
                )

    def update_browser_state(self, browser_state: dict[str, Any] | None) -> None:
        if not isinstance(browser_state, dict):
            return
        clean = _redact_obj(dict(browser_state))
        clean.setdefault("timestamp", time.time())
        with self._lock:
            prev_tab = self._active_browser.get("active_tab")
            self._active_browser = clean
            new_tab = clean.get("active_tab")
            if new_tab and new_tab != prev_tab:
                self.record_event("browser.tab_changed", {"active_tab": new_tab, "browser": clean.get("active_app", "")})

    def update_screen_observation(self, obs: dict[str, Any] | None) -> None:
        if not isinstance(obs, dict):
            return
        # Never retain raw image bytes inside ContextStore metadata history
        meta = {k: v for k, v in obs.items() if k != "jpeg_bytes"}
        clean = _redact_obj(meta)
        now = time.time()
        clean.setdefault("timestamp", now)
        with self._lock:
            self._screen_observation = clean
            self._last_screen_update_ts = now
            if clean.get("screen_changed"):
                self.record_event(
                    "screen.changed",
                    {
                        "monitor_index": clean.get("monitor_index"),
                        "window_title": clean.get("window_title", ""),
                        "change_ratio": clean.get("change_ratio", 0.0),
                    },
                )

    def update_telemetry(self, telemetry: dict[str, Any] | None) -> None:
        if not isinstance(telemetry, dict):
            return
        clean = _redact_obj(dict(telemetry))
        now = time.time()
        clean.setdefault("timestamp", now)
        with self._lock:
            self._telemetry = clean
            self._last_telemetry_update_ts = now

    def update_android_state(self, android_state: dict[str, Any] | None) -> None:
        if not isinstance(android_state, dict):
            return
        clean = _redact_obj(dict(android_state))
        clean.setdefault("timestamp", time.time())
        with self._lock:
            self._android = clean

    def clear_short_term_history(self) -> int:
        with self._lock:
            n = len(self._recent_events)
            self._recent_events.clear()
            return n

    def snapshot(self, *, event_limit: int = 20, stale_after_s: float = 5.0) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            aw = dict(self._active_window)
            open_wins = list(self._open_windows)
            scr = dict(self._screen_observation)
            tel = dict(self._telemetry)
            brw = dict(self._active_browser)
            andr = dict(self._android)
            events = list(self._recent_events)[-max(1, min(100, event_limit)) :]
            paused = self._paused or self._session_paused
            announce = self._announce_changes

        scr_ts = float(scr.get("timestamp") or 0.0)
        scr_age = round(max(0.0, now - scr_ts), 2) if scr_ts else None
        if scr:
            scr["age_seconds"] = scr_age
            scr["is_stale"] = bool(scr_age is None or scr_age > stale_after_s)

        tel_ts = float(tel.get("timestamp") or 0.0)
        tel_age = round(max(0.0, now - tel_ts), 2) if tel_ts else None

        unknown: list[str] = []
        temps = tel.get("temperatures") if isinstance(tel.get("temperatures"), dict) else {}
        gpu = tel.get("gpu") if isinstance(tel.get("gpu"), dict) else {}
        if not aw:
            unknown.append("Ventana activa aún no observada")
        if not scr or scr.get("blocked"):
            reason = scr.get("block_reason") or scr.get("reason") or "Observación visual no disponible o pausada"
            unknown.append(f"Pantalla: {reason}")
        if temps.get("available") is False:
            unknown.append("Sensores de temperatura CPU/GPU no expuestos por hardware/SO Windows")
        if gpu.get("cuda_vram_available") is False and not gpu.get("vram_available"):
            unknown.append("VRAM GPU dedicada no disponible")
        if not andr.get("devices"):
            unknown.append("Ningún dispositivo o emulador Android conectado por ADB")

        inferences = {
            "activity_category": aw.get("category", "desconocido"),
            "display_mode": aw.get("display_mode", "desconocido"),
            "screen_fresh": bool(scr_age is not None and scr_age <= stale_after_s and not scr.get("blocked")),
            "telemetry_fresh": bool(tel_age is not None and tel_age <= 10.0),
            "human_note": (
                f"Trabajando en '{aw.get('title', 'sin ventana')}' ({aw.get('process_name', 'desconocido')})"
                if aw
                else "Sin observación activa reciente"
            ),
        }

        return {
            "paused": paused,
            "announce_changes": announce,
            "captured_at": now,
            "direct_observations": {
                "active_window": aw,
                "open_windows_count": len(open_wins),
                "open_windows": open_wins[:25],
                "browser": brw,
                "screen": scr,
                "telemetry": tel,
                "telemetry_age_seconds": tel_age,
                "android": andr,
            },
            "inferences": inferences,
            "unknown_or_unavailable": unknown,
            "recent_events": events,
        }

    def compact_voice_summary(self) -> str:
        snap = self.snapshot(event_limit=6)
        obs = snap["direct_observations"]
        aw = obs["active_window"]
        tel = obs["telemetry"]
        brw = obs["browser"]
        scr = obs["screen"]
        lines = [
            f"- Estado percepción: {'PAUSADA' if snap['paused'] else 'ACTIVA en tiempo real'}",
        ]
        if aw:
            lines.append(
                f"- Ventana activa: '{aw.get('title', '')}' (app={aw.get('process_name', '')}, pid={aw.get('pid')}, modo={aw.get('display_mode', 'windowed')})"
            )
        if brw.get("active_tab"):
            lines.append(f"- Navegador: {brw.get('active_app', 'Chrome')} · pestaña='{brw.get('active_tab')}'")
        if scr:
            age = scr.get("age_seconds")
            lines.append(
                f"- Visión pantalla: {'BLOQUEADA: ' + str(scr.get('block_reason') or '') if scr.get('blocked') else str(scr.get('resolution', '')) + f' (hace {age}s)'}"
            )
        if tel:
            ram = tel.get("ram") if isinstance(tel.get("ram"), dict) else {}
            cpu = tel.get("cpu") if isinstance(tel.get("cpu"), dict) else {}
            lines.append(
                f"- Hardware: CPU {cpu.get('usage_percent', '?')}% | RAM {ram.get('used_percent', '?')}% ({ram.get('available_gb', '?')}/{ram.get('total_gb', '?')} GB libres)"
            )
        return "\n".join(lines)
