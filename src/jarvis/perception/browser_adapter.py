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
    local_state = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "User Data" / "Local State"
    if not local_state.exists():
        return {}
    try:
        ic = json.loads(local_state.read_text(encoding="utf-8")).get("profile", {}).get("info_cache", {})
        return {
            dir_id: {
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
                "gaia_name": str(meta.get("gaia_name") or ""),
            }
            for dir_id, meta in ic.items()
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
        fg_raw = get_foreground_window_title()
        fg_parsed = parse_active_window_tab(fg_raw)
        open_wins = list_open_browser_windows()
        cur_titles = {w["raw_title"] for w in open_wins}

        with self._lock:
            opened = sorted(cur_titles - self._prev_window_titles)
            closed = sorted(self._prev_window_titles - cur_titles)
            self._prev_window_titles = cur_titles

        tabs_strip = list_chrome_tab_strip() if include_tab_strip else []

        # Prompt-injection defense: never allow web titles/tab text to elevate privileges
        combined_untrusted = "\n".join([fg_raw, *sorted(cur_titles), *tabs_strip])
        inj_hits = PromptInjectionGuard.detect(combined_untrusted)
        wrapped_active = PromptInjectionGuard.wrap_untrusted("browser_active_tab", fg_raw)

        is_browser_fg = any(
            m in (fg_parsed.get("app") or "").lower() for m in ("chrome", "edge", "firefox", "comet")
        )
        active_tab = fg_parsed.get("tab_name") if is_browser_fg else (open_wins[0]["tab_name"] if open_wins else "")
        active_app = fg_parsed.get("app") if is_browser_fg else (open_wins[0]["app"] if open_wins else "")

        state = {
            "ok": True,
            "active_app": active_app,
            "active_tab": active_tab,
            "active_window_raw": fg_raw if is_browser_fg else (open_wins[0]["raw_title"] if open_wins else ""),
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
            self.event_bus.publish("perception.browser_windows_changed", {"opened": opened, "closed": closed})
        return state

    def open_profile(self, *, url: str, browser: str = "chrome", profile_hint: str = "") -> dict[str, Any]:
        target_browser = (browser or "chrome").strip().lower()
        exe = EDGE_EXE if "edge" in target_browser else CHROME_EXE
        if not exe.exists():
            return {"ok": False, "error": f"Ejecutable de navegador no encontrado: {exe}"}

        profile_dir = ""
        profile_label = ""
        if target_browser == "edge":
            edge_map = list_edge_profiles()
            q = (profile_hint or "").strip().lower()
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
        cmd.append(url)
        proc = subprocess.Popen(cmd, shell=False, creationflags=CREATE_NO_WINDOW)
        time.sleep(0.4)
        return {
            "ok": True,
            "browser": target_browser,
            "pid": proc.pid,
            "profile_directory": profile_dir or "default",
            "profile_label": profile_label,
            "url": url,
            "cdp_assumed": False,
        }
