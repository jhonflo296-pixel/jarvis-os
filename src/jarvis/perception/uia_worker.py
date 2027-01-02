"""Persistent, bounded UI Automation process. No code is evaluated from requests."""

from __future__ import annotations

import atexit
import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

_SAFE_DESKTOP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class PersistentUIAWorker:
    READ_CACHE_TTL_S = 0.75
    READ_CACHE_MAX_ENTRIES = 32
    BASE_BACKOFF_S = 0.5
    MAX_BACKOFF_S = 3.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self._sequence = 0
        self._backoff_until = 0.0
        self._consecutive_failures = 0
        self._read_cache: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}
        self._stats: dict[str, Any] = {
            "queries": 0,
            "cache_hits": 0,
            "stale_drained": 0,
            "timeouts": 0,
            "restarts": 0,
            "last_latency_ms": 0.0,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._stats)

    def invalidate_cache(self, hwnd: int | None = None) -> None:
        with self._lock:
            self._invalidate_cache_locked(hwnd)

    def _invalidate_cache_locked(self, hwnd: int | None = None) -> None:
        if hwnd is None:
            self._read_cache.clear()
            return
        target = int(hwnd)
        for key in [k for k in self._read_cache if k and k[0] == target]:
            self._read_cache.pop(key, None)

    def _record_failure_locked(self, *, timed_out: bool = False) -> None:
        if timed_out:
            self._stats["timeouts"] = int(self._stats["timeouts"]) + 1
        self._consecutive_failures += 1
        delay = min(self.MAX_BACKOFF_S, self.BASE_BACKOFF_S * (2 ** max(0, self._consecutive_failures - 1)))
        self._backoff_until = time.monotonic() + delay

    def _read_matching_response_locked(self, seq: int, timeout_s: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.05, timeout_s)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return None
            try:
                item = self._messages.get(timeout=remaining)
            except queue.Empty:
                return None
            if item.get("eof"):
                return None
            item_id = item.get("id")
            if isinstance(item_id, int) and item_id < seq:
                self._stats["stale_drained"] = int(self._stats["stale_drained"]) + 1
                continue
            return item

    @staticmethod
    def _reader(proc: subprocess.Popen[str], messages: queue.Queue) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        messages.put_nowait(item)
                except (ValueError, queue.Full):
                    continue
        finally:
            messages.put({"eof": True})

    def _close_locked(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=0.4)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.terminate()
                proc.wait(timeout=0.6)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _start_locked(self, startup_timeout: float = 4.0) -> bool:
        if os.name != "nt" or time.monotonic() < self._backoff_until:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._close_locked()
        # Windows CreateProcess caps command lines at 32767 characters. Load our fixed,
        # trusted UTF-8 worker from its installed source path rather than embedding it.
        script_path = str(Path(__file__).with_name("uia_worker.ps1").resolve()).replace("'", "''")
        loader = f"& ([scriptblock]::Create([IO.File]::ReadAllText('{script_path}', [Text.Encoding]::UTF8)))"
        encoded = base64.b64encode(loader.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.Popen(
                ["powershell", "-NoLogo", "-NonInteractive", "-NoProfile", "-EncodedCommand", encoded],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=0x08000000,
            )
            self._proc = proc
            self._messages = queue.Queue(maxsize=16)
            threading.Thread(target=self._reader, args=(proc, self._messages), daemon=True).start()
            ready = self._messages.get(timeout=startup_timeout)
            if ready.get("ready") is True:
                self._stats["restarts"] = int(self._stats["restarts"]) + 1
                self._consecutive_failures = 0
                return True
        except (OSError, queue.Empty):
            pass
        self._close_locked()
        self._record_failure_locked(timed_out=True)
        return False

    def warm(self) -> bool:
        with self._lock:
            return self._start_locked()

    def query(
        self,
        hwnd: int,
        width: int,
        height: int,
        offset_x: int,
        offset_y: int,
        limit: int,
        *,
        timeout_s: float = 0.65,
        tab_label: str | None = None,
        selection_role: str = "TabItem",
        edit: dict[str, Any] | None = None,
        control: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        if selection_role not in {"TabItem", "RadioButton", "ListItem"}:
            return None
        # Bounded wait; if another consumer is busy, fall back without waiting for its entire job.
        if not self._lock.acquire(timeout=max(0.05, timeout_s)):
            return None
        try:
            self._stats["queries"] = int(self._stats["queries"]) + 1
            is_readonly = edit is None and control is None
            cache_key = (
                int(hwnd),
                max(10, int(width)),
                max(10, int(height)),
                int(offset_x),
                int(offset_y),
                max(4, min(60, int(limit))),
                str(tab_label or "")[:64],
                selection_role,
            )
            if is_readonly:
                cached = self._read_cache.get(cache_key)
                if cached is not None and (time.monotonic() - cached[0]) <= self.READ_CACHE_TTL_S:
                    self._stats["cache_hits"] = int(self._stats["cache_hits"]) + 1
                    self._stats["last_latency_ms"] = 0.0
                    return [dict(item) for item in cached[1]]
            else:
                self._invalidate_cache_locked(int(hwnd))
            if not self._start_locked():
                return None
            proc = self._proc
            assert proc is not None and proc.stdin is not None
            self._sequence += 1
            seq = self._sequence
            req = {
                "id": seq,
                "hwnd": int(hwnd),
                "width": max(10, int(width)),
                "height": max(10, int(height)),
                "offset_x": int(offset_x),
                "offset_y": int(offset_y),
                "limit": max(4, min(60, int(limit))),
                "tab_label": str(tab_label or "")[:64],
                "selection_role": selection_role,
            }
            if edit is not None:
                # This is a typed request with no executable PowerShell supplied by callers.
                if edit.get("action") not in {"inspect", "commit", "verify"}:
                    return None
                req["edit"] = {
                    "action": str(edit["action"]),
                    "label": str(edit.get("label") or "")[:40],
                    "value": str(edit.get("value") or "")[:64],
                    "replace": bool(edit.get("replace", False)),
                    "multiline": bool(edit.get("multiline", False)),
                    "identity": str(edit.get("identity") or "")[:256],
                    "revision": str(edit.get("revision") or "")[:64],
                }
            if control is not None:
                if edit is not None or control.get("action") not in {"inspect", "commit", "verify", "check", "accept"} or control.get("role") not in {"CheckBox", "Slider", "Spinner", "ComboBox", "TableCell", "ScrollBar", "DateField", "TimeField", "ButtonStatus", "MenuStatus", "ApprovedButton", "ApprovedShortcut", "DialogFlow", "ListReorder"}:
                    return None
                if control.get("action") == "accept" and control.get("role") != "DialogFlow":
                    return None
                if control.get("action") == "check" and control.get("role") != "MenuStatus":
                    return None
                guards = control.get("form_guards") or []
                if guards and (control.get("action") != "commit" or control.get("role") != "ApprovedButton" or
                               not isinstance(guards, list) or len(guards) != 3 or
                               any(not isinstance(g, dict) or g.get("role") not in {"Edit", "ComboBox", "CheckBox"} for g in guards)):
                    return None
                req["control"] = {
                    "action": str(control["action"]), "role": str(control["role"]),
                    "label": str(control.get("label") or "")[:40], "value": str(control.get("value") or "")[:40],
                    "identity": str(control.get("identity") or "")[:256], "revision": str(control.get("revision") or "")[:64],
                    "column": str(control.get("column") or "")[:40], "key_column": str(control.get("key_column") or "")[:40],
                    "row_value": str(control.get("row_value") or "")[:40],
                    "expected": str(control.get("expected") or "")[:40], "section": str(control.get("section") or "")[:8],
                    "popup_identity": str(control.get("popup_identity") or "")[:256],
                    "option_identity": str(control.get("option_identity") or "")[:256],
                    "window_title": str(control.get("window_title") or "")[:80],
                    "preflight_option": bool(control.get("preflight_option", False)),
                    "dialog_title": str(control.get("dialog_title") or "")[:80],
                    "expected_order": str(control.get("expected_order") or "")[:64],
                    "dialog_hwnd": int(control.get("dialog_hwnd") or 0),
                    "dialog_identity": str(control.get("dialog_identity") or "")[:256],
                    "field_label": str(control.get("field_label") or "")[:40],
                    "field_value": str(control.get("field_value") or "")[:64],
                    "field_identity": str(control.get("field_identity") or "")[:256],
                    "form_guards": [{"role": str(g["role"]), "label": str(g.get("label") or "")[:40],
                                     "value": str(g.get("value") or "")[:64], "identity": str(g.get("identity") or "")[:256]}
                                    for g in guards],
                }
            t0 = time.perf_counter()
            try:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                result = self._read_matching_response_locked(seq, timeout_s)
                if (
                    result is not None
                    and result.get("id") == seq
                    and isinstance(result.get("items"), list)
                    and not result.get("error")
                ):
                    self._consecutive_failures = 0
                    self._stats["last_latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
                    items = result["items"]
                    if is_readonly:
                        if len(self._read_cache) >= self.READ_CACHE_MAX_ENTRIES:
                            oldest = min(self._read_cache, key=lambda k: self._read_cache[k][0])
                            self._read_cache.pop(oldest, None)
                        self._read_cache[cache_key] = (time.monotonic(), [dict(it) for it in items])
                    return items
            except OSError:
                pass
            self._close_locked()
            self._record_failure_locked(timed_out=True)
            return None
        finally:
            self._lock.release()

    def desktop_action(
        self,
        hwnd: int,
        desktop: dict[str, Any],
        *,
        timeout_s: float = 4.0,
    ) -> dict[str, Any] | None:
        """Executes a strictly typed, non-eval desktop UIA action on the warm worker."""
        target_hwnd = int(hwnd or 0)
        if target_hwnd <= 0 or not isinstance(desktop, dict):
            return None
        action = str(desktop.get("action") or "").strip()
        if action not in {"calc_sequence", "read_state", "invoke_control", "inspect_tree", "input_target"}:
            return None

        payload: dict[str, Any] = {"action": action}
        if action == "calc_sequence":
            raw_steps = desktop.get("steps")
            if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > 64:
                return None
            clean_steps: list[dict[str, Any]] = []
            for st in raw_steps:
                if not isinstance(st, dict):
                    return None
                aid = str(st.get("id") or "").strip()
                if not _SAFE_DESKTOP_ID_RE.fullmatch(aid):
                    return None
                raw_names = st.get("names") if isinstance(st.get("names"), list) else []
                clean_names = [
                    re.sub(r"[\r\n\x00]", "", str(nm or "")).strip()[:48]
                    for nm in raw_names[:8]
                    if str(nm or "").strip()
                ]
                clean_steps.append(
                    {
                        "id": aid,
                        "names": clean_names,
                        "optional": bool(st.get("optional", False)),
                    }
                )
            payload["steps"] = clean_steps
            payload["clear_first"] = bool(desktop.get("clear_first", True))
        elif action in {"read_state", "invoke_control"}:
            safe_aid = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(desktop.get("automation_id") or "")).strip()[:64]
            safe_name = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(desktop.get("control_name") or "")).strip()[:64]
            if action == "invoke_control" and not safe_aid and not safe_name:
                return None
            payload["automation_id"] = safe_aid
            payload["control_name"] = safe_name
            if action == "read_state":
                try:
                    max_items = int(desktop.get("max_items") or 20)
                except (TypeError, ValueError):
                    max_items = 20
                payload["max_items"] = max(1, min(40, max_items))
        elif action == "input_target":
            if "x" in desktop or "y" in desktop:
                for axis in ("x", "y"):
                    value = desktop.get(axis)
                    if type(value) is not int or not -100000 <= value <= 100000:
                        return None
                    payload[axis] = value
        elif action == "inspect_tree":
            try:
                max_controls = int(desktop.get("max_controls") or 40)
            except (TypeError, ValueError):
                max_controls = 40
            payload["max_controls"] = max(4, min(80, max_controls))

        wait_s = max(0.1, min(12.0, float(timeout_s or 4.0)))
        if not self._lock.acquire(timeout=min(wait_s, 1.5)):
            return None
        try:
            if not self._start_locked():
                return None
            proc = self._proc
            assert proc is not None and proc.stdin is not None
            self._sequence += 1
            seq = self._sequence
            req = {"id": seq, "hwnd": target_hwnd, "desktop": payload}
            if action not in {"inspect_tree", "read_state", "input_target"}:
                self._invalidate_cache_locked(target_hwnd)
            t0 = time.perf_counter()
            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                result = self._read_matching_response_locked(seq, wait_s)
                if (
                    result is not None
                    and result.get("id") == seq
                    and isinstance(result.get("items"), list)
                    and len(result["items"]) == 1
                    and isinstance(result["items"][0], dict)
                    and not result.get("error")
                ):
                    self._consecutive_failures = 0
                    self._stats["last_latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
                    return result["items"][0]
            except OSError:
                pass
            self._close_locked()
            self._record_failure_locked(timed_out=True)
            return None
        finally:
            self._lock.release()


WORKER = PersistentUIAWorker()
atexit.register(WORKER.close)
