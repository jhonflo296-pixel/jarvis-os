from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from jarvis.core.state import BoundedEventBus
from jarvis.perception.context_store import ContextStore
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.browser import list_chrome_profiles, resolve_chrome_profile
from jarvis.tools.visual_agent import (
    list_chrome_tab_strip,
    list_open_browser_windows,
    parse_active_window_tab,
)
from jarvis.vision.capture import get_foreground_window_title

CREATE_NO_WINDOW = 0x08000000
CHROME_EXE = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
EDGE_EXE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")


def list_edge_profiles() -> dict[str, dict[str, str]]:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return {}
    local_state = Path(local_app) / "Microsoft" / "Edge" / "User Data" / "Local State"
    if not local_state.exists():
        return {}
    try:
        parsed = json.loads(local_state.read_text(encoding="utf-8"))
        ic = (parsed.get("profile") or {}).get("info_cache", {}) if isinstance(parsed, dict) else {}
        if not isinstance(ic, dict):
            return {}
        return {
            str(dir_id): {
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
                "gaia_name": str(meta.get("gaia_name") or ""),
            }
            for dir_id, meta in ic.items()
            if isinstance(meta, dict)
        }
    except Exception:
        return {}


class BrowserAdapter:
    """
    Authorized local browser & profile awareness adapter for Chrome, Edge & compatible browsers (JARVIS v5.0).
    - Reads only `Local State` profile metadata (never extracts cookies or passwords).
    - Tracks open windows, active tab, UIA tab strip, and open/close diffs without assuming CDP.
    - Wraps all browser-originated text as untrusted data to block indirect prompt injection.
    """

    def __init__(
        self,
        *,
        context_store: ContextStore,
        event_bus: BoundedEventBus | None = None,
    ) -> None:
        self.context_store = context_store
        self.event_bus = event_bus
        self._lock = threading.RLock()
        self._prev_window_titles: set[str] = set()

    @staticmethod
    def list_profiles() -> dict[str, Any]:
        return {
            "chrome": list_chrome_profiles(),
            "edge": list_edge_profiles(),
            "note": "Solo se leen nombres y correos locales de Local State; nunca cookies ni contraseñas.",
        }

    def inspect_context(self, *, include_tab_strip: bool = False) -> dict[str, Any]:
        try:
            fg_raw = str(get_foreground_window_title() or "")
        except Exception:
            fg_raw = ""
        try:
            fg_parsed = parse_active_window_tab(fg_raw) or {}
        except Exception:
            fg_parsed = {}
        try:
            raw_wins = list_open_browser_windows() or []
            open_wins = [w for w in raw_wins if isinstance(w, dict)]
        except Exception:
            open_wins = []
        cur_titles = {str(w.get("raw_title") or "") for w in open_wins if str(w.get("raw_title") or "")}

        with self._lock:
            opened = sorted(cur_titles - self._prev_window_titles)
            closed = sorted(self._prev_window_titles - cur_titles)
            self._prev_window_titles = cur_titles

        tabs_strip: list[str] = []
        if include_tab_strip:
            try:
                raw_strip = list_chrome_tab_strip() or []
                tabs_strip = [str(t) for t in raw_strip if str(t or "").strip()]
            except Exception:
                tabs_strip = []

        # Prompt-injection defense: never allow web titles/tab text to elevate privileges
        combined_untrusted = "\n".join([fg_raw, *sorted(cur_titles), *tabs_strip])
        inj_hits = PromptInjectionGuard.detect(combined_untrusted)
        wrapped_active = PromptInjectionGuard.wrap_untrusted("browser_active_tab", fg_raw)

        is_browser_fg = any(
            m in str(fg_parsed.get("app") or "").lower() for m in ("chrome", "edge", "firefox", "comet")
        )
        first_win = open_wins[0] if open_wins else {}
        active_tab = str(fg_parsed.get("tab_name") or "") if is_browser_fg else str(first_win.get("tab_name") or "")
        active_app = str(fg_parsed.get("app") or "") if is_browser_fg else str(first_win.get("app") or "")

        state = {
            "ok": True,
            "active_app": active_app,
            "active_tab": active_tab,
            "active_window_raw": fg_raw if is_browser_fg else str(first_win.get("raw_title") or ""),
            "wrapped_active_tab": wrapped_active,
            "injection_detected": len(inj_hits) > 0,
            "open_browser_windows": open_wins,
            "opened_windows_diff": opened,
            "closed_windows_diff": closed,
            "tabs_strip": tabs_strip,
            "cdp_assumed": False,
            "timestamp": time.time(),
        }
        self.context_store.update_browser_state(state)
        if self.event_bus is not None and (opened or closed):
            try:
                self.event_bus.publish("perception.browser_windows_changed", {"opened": opened, "closed": closed})
            except Exception:
                pass
        return state

    def open_profile(self, *, url: str, browser: str = "chrome", profile_hint: str = "") -> dict[str, Any]:
        clean_url = str(url or "").strip()
        if not clean_url:
            return {"ok": False, "error": "Se requiere una URL válida."}
        target_browser = str(browser or "chrome").strip().lower()
        is_edge = "edge" in target_browser
        exe = EDGE_EXE if is_edge else CHROME_EXE
        if not exe.exists():
            return {"ok": False, "error": f"Ejecutable de navegador no encontrado: {exe}"}

        profile_dir = ""
        profile_label = ""
        if is_edge:
            edge_map = list_edge_profiles()
            q = str(profile_hint or "").strip().lower()
            for did, meta in edge_map.items():
                if q and (q in did.lower() or q in meta.get("name", "").lower() or q in meta.get("user_name", "").lower()):
                    profile_dir = did
                    profile_label = meta.get("user_name") or meta.get("name") or did
                    break
        else:
            res = resolve_chrome_profile(profile_hint)
            if res:
                profile_dir, profile_label = res

        cmd = [str(exe)]
        if profile_dir:
            cmd.append(f"--profile-directory={profile_dir}")
        cmd.append(clean_url)
        try:
            proc = subprocess.Popen(cmd, shell=False, creationflags=CREATE_NO_WINDOW)
        except Exception as exc:
            return {"ok": False, "error": f"No se pudo lanzar el navegador: {type(exc).__name__}: {exc}"}
        time.sleep(0.4)
        return {
            "ok": True,
            "browser": target_browser,
            "pid": proc.pid,
            "profile_directory": profile_dir or "default",
            "profile_label": profile_label,
            "url": clean_url,
            "cdp_assumed": False,
        }
