from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class PersistentPermissionManager:
    """
    Configurable persistent & temporary permission store saved on disk (`data/permissions_state.json`).
    Covers:
    - Resource toggles: screen, microphone, files, keyboard_mouse, shell_commands, browser, trading_paper
    - Per-tool & per-application grants (permanent or TTL-expiring)
    - Allowed applications list configurable from UI
    - Strict boundary: NEVER auto-permits irreversible/financial/R3 operations (delete_file, terminate_process,
      send_external_message, real_money_trade) without dedicated single-use explicit confirmation.
    """

    IRREVERSIBLE_OR_FINANCIAL_TOOLS = frozenset({
        "delete_file",
        "terminate_process",
        "send_external_message",
        "place_real_trade_order",
        "configure_autostart",
        "local_approved_action",
        "local_approved_form",
        "local_approved_dialog",
    })

    def __init__(self, state_path: Path, *, default_apps: list[str] | None = None) -> None:
        self.state_path = state_path
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._state: dict[str, Any] = {
            "resources": {
                "screen": True,
                "microphone": True,
                "files": True,
                "keyboard_mouse": True,
                "shell_commands": False,
                "browser": True,
                "trading_paper": True,
                "android": True,
            },
            "allowed_applications": list(default_apps or ["notepad.exe", "calc.exe", "explorer.exe", "chrome.exe", "msedge.exe", "code"]),
            "allow_all_applications": False,
            "tool_grants": {},  # tool_name -> {"scope": "permanent"|"temporary", "expires_at": iso|None, "granted_at": iso}
            "app_grants": {},   # app_name -> {"scope": ..., "expires_at": ...}
        }
        self._load()

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("resources"), dict):
                    self._state["resources"].update(raw["resources"])
                if isinstance(raw.get("allowed_applications"), list):
                    self._state["allowed_applications"] = list(raw["allowed_applications"])
                if "allow_all_applications" in raw:
                    self._state["allow_all_applications"] = bool(raw["allow_all_applications"])
                if isinstance(raw.get("tool_grants"), dict):
                    self._state["tool_grants"] = dict(raw["tool_grants"])
                if isinstance(raw.get("app_grants"), dict):
                    self._state["app_grants"] = dict(raw["app_grants"])
        except Exception:
            pass

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._prune_expired()
            return json.loads(json.dumps(self._state))

    def _prune_expired(self) -> None:
        now = datetime.now(timezone.utc)
        changed = False
        for section in ("tool_grants", "app_grants"):
            grants = self._state.get(section, {})
            for key in list(grants.keys()):
                exp = grants[key].get("expires_at")
                if exp:
                    try:
                        if now > datetime.fromisoformat(exp):
                            del grants[key]
                            changed = True
                    except Exception:
                        del grants[key]
                        changed = True
        if changed:
            self._save()

    def set_resource_permission(self, resource: str, enabled: bool) -> dict[str, bool]:
        with self._lock:
            self._state.setdefault("resources", {})[resource] = bool(enabled)
            self._save()
            return dict(self._state["resources"])

    def is_resource_enabled(self, resource: str) -> bool:
        with self._lock:
            return bool(self._state.get("resources", {}).get(resource, False))

    def allow_application(self, app_name: str) -> list[str]:
        clean = app_name.strip().lower()
        with self._lock:
            apps = [a.lower() for a in self._state.get("allowed_applications", [])]
            if clean and clean not in apps:
                apps.append(clean)
            self._state["allowed_applications"] = apps
            self._save()
            return list(apps)

    def remove_application(self, app_name: str) -> list[str]:
        clean = app_name.strip().lower()
        with self._lock:
            apps = [a.lower() for a in self._state.get("allowed_applications", []) if a.lower() != clean]
            self._state["allowed_applications"] = apps
            self._state.get("app_grants", {}).pop(clean, None)
            self._save()
            return list(apps)

    def set_allow_all_applications(self, enabled: bool) -> bool:
        with self._lock:
            self._state["allow_all_applications"] = bool(enabled)
            self._save()
            return bool(self._state["allow_all_applications"])

    def is_application_allowed(self, app_name: str) -> bool:
        clean = Path(app_name).name.lower()
        raw = app_name.strip().lower()
        with self._lock:
            if bool(self._state.get("allow_all_applications", False)):
                return True
            apps = {a.lower() for a in self._state.get("allowed_applications", [])}
            return clean in apps or raw in apps or self.has_app_grant(raw) or self.has_app_grant(clean)

    def grant_tool_permission(self, tool_name: str, *, ttl_minutes: int | None = None) -> dict[str, Any]:
        if tool_name in self.IRREVERSIBLE_OR_FINANCIAL_TOOLS:
            raise ValueError(
                f"'{tool_name}' es irreversible o financiera y exige confirmación específica por operación, no permiso persistente ciego."
            )
        now = datetime.now(timezone.utc)
        entry = {
            "scope": "temporary" if ttl_minutes and ttl_minutes > 0 else "permanent",
            "granted_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat() if ttl_minutes and ttl_minutes > 0 else None,
        }
        with self._lock:
            self._state.setdefault("tool_grants", {})[tool_name] = entry
            self._save()
            return entry

    def revoke_tool_permission(self, tool_name: str) -> bool:
        with self._lock:
            removed = self._state.get("tool_grants", {}).pop(tool_name, None) is not None
            if removed:
                self._save()
            return removed

    def has_tool_grant(self, tool_name: str) -> bool:
        if tool_name in self.IRREVERSIBLE_OR_FINANCIAL_TOOLS:
            return False
        with self._lock:
            self._prune_expired()
            return tool_name in self._state.get("tool_grants", {})

    def grant_app_permission(self, app_name: str, *, ttl_minutes: int | None = None) -> dict[str, Any]:
        clean = app_name.strip().lower()
        now = datetime.now(timezone.utc)
        entry = {
            "scope": "temporary" if ttl_minutes and ttl_minutes > 0 else "permanent",
            "granted_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=ttl_minutes)).isoformat() if ttl_minutes and ttl_minutes > 0 else None,
        }
        with self._lock:
            self.allow_application(clean)
            self._state.setdefault("app_grants", {})[clean] = entry
            self._save()
            return entry

    def revoke_app_permission(self, app_name: str) -> bool:
        clean = app_name.strip().lower()
        with self._lock:
            removed = self._state.get("app_grants", {}).pop(clean, None) is not None
            if removed:
                self._save()
            return removed

    def has_app_grant(self, app_name: str) -> bool:
        clean = app_name.strip().lower()
        with self._lock:
            self._prune_expired()
            return clean in self._state.get("app_grants", {})

    def revoke_all(self) -> None:
        with self._lock:
            self._state["tool_grants"] = {}
            self._state["app_grants"] = {}
            self._save()
