from __future__ import annotations

import os
import subprocess
import sys
import types
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from jarvis.core.contracts import RiskLevel
from jarvis.tools import desktop_workspace as dw
from jarvis.tools.registry import InMemoryToolRegistry


class _FakeRegistryKey:
    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    def __enter__(self) -> _FakeRegistryKey:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_fake_wc(
    *,
    sent_combos: list[str] | None = None,
    send_result: bool = True,
    clipboard_seq: list[tuple[bool, str | None]] | None = None,
    focus_result: dict[str, Any] | None = None,
    focus_calls: list[str] | None = None,
    hwnd: int = 1234,
    vk_map: dict[str, int] | None = None,
) -> types.SimpleNamespace:
    combos = sent_combos if sent_combos is not None else []
    seq = list(clipboard_seq) if clipboard_seq is not None else [(True, "")]
    fcalls = focus_calls if focus_calls is not None else []

    def _send(combo: str) -> bool:
        combos.append(combo)
        return send_result

    def _read_clip() -> tuple[bool, str | None]:
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def _focus(query: str) -> dict[str, Any]:
        fcalls.append(query)
        if focus_result is not None:
            return focus_result
        return {"ok": True, "found": True, "query": query, "hwnd": hwnd, "window": "Notas - Bloc de notas"}

    return types.SimpleNamespace(
        send_vk_combo=_send,
        _clipboard_read_text=_read_clip,
        focus_window_by_query=_focus,
        get_foreground_hwnd=lambda: hwnd,
        VK_MAP=vk_map if vk_map is not None else {"ctrl": 0x11, "win": 0x5B, "f4": 0x73},
    )


@contextmanager
def _fake_winreg(keys: dict[str, dict[str, Any]]):
    mod = types.ModuleType("winreg")
    mod.HKEY_CURRENT_USER = 1  # type: ignore[attr-defined]

    def _open_key(_hive: Any, path: str) -> _FakeRegistryKey:
        if path not in keys:
            raise FileNotFoundError(path)
        return _FakeRegistryKey(keys[path])

    def _query_value(key: _FakeRegistryKey, name: str) -> tuple[Any, int]:
        if name not in key._values:
            raise FileNotFoundError(name)
        return key._values[name], 0

    mod.OpenKey = _open_key  # type: ignore[attr-defined]
    mod.QueryValueEx = _query_value  # type: ignore[attr-defined]
    prev = sys.modules.get("winreg")
    sys.modules["winreg"] = mod
    try:
        yield mod
    finally:
        if prev is None:
            sys.modules.pop("winreg", None)
        else:
            sys.modules["winreg"] = prev


def test_lazy_import_does_not_load_windows_control() -> None:
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
    code = (
        "import sys; "
        "from jarvis.tools.registry import InMemoryToolRegistry; "
        "from jarvis.tools.desktop_workspace import register_desktop_workspace_tools; "
        "reg = InMemoryToolRegistry(); "
        "register_desktop_workspace_tools(reg); "
        "assert 'jarvis.tools.windows_control' not in sys.modules, 'windows_control eagerly imported!'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_register_specs_and_risk_levels() -> None:
    reg = InMemoryToolRegistry()
    dw.register_desktop_workspace_tools(reg)

    vd = reg.get("manage_virtual_desktop")
    ce = reg.get("clipboard_edit_action")
    assert vd is not None and ce is not None
    assert vd.spec.risk_level is RiskLevel.R1
    assert ce.spec.risk_level is RiskLevel.R1
    assert vd.verifier is not None
    assert ce.verifier is not None


@pytest.mark.parametrize(
    ("action", "expected_combo"),
    [
        ("next", "ctrl+win+right"),
        ("previous", "ctrl+win+left"),
        ("new", "ctrl+win+d"),
        ("close", "ctrl+win+f4"),
        ("task_view", "win+tab"),
    ],
)
def test_manage_virtual_desktop_all_actions(
    monkeypatch: pytest.MonkeyPatch, action: str, expected_combo: str
) -> None:
    sent: list[str] = []
    wc = _make_fake_wc(sent_combos=sent)
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc)

    reg = InMemoryToolRegistry()
    dw.register_desktop_workspace_tools(reg)
    tool = reg.get("manage_virtual_desktop")
    assert tool is not None and tool.verifier is not None

    out = tool.handler({"action": action})
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["dispatched"] is True
    assert out["combo"] == expected_combo
    assert out["desktop_index_available"] is False
    assert out["desktop_name_available"] is False
    assert "Windows" in out["note"]
    assert sent == [expected_combo]

    vr = tool.verifier({"action": action}, out)
    assert vr.verified is True
    assert vr.evidence["combo"] == expected_combo


def test_manage_virtual_desktop_close_notes_missing_f4_vk_map(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    wc = _make_fake_wc(sent_combos=sent, send_result=False, vk_map={"ctrl": 0x11, "win": 0x5B})
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc)

    out = dw.manage_virtual_desktop("close")
    assert out["ok"] is False
    assert out["dispatched"] is False
    assert sent == ["ctrl+win+f4"]
    assert "f4" in out["error"].lower()


def test_manage_virtual_desktop_dry_run_skips_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dw.os, "name", "nt")

    def _boom() -> Any:
        raise AssertionError("windows_control must not be imported during dry_run")

    monkeypatch.setattr(dw, "_lazy_windows_control", _boom)

    out = dw.manage_virtual_desktop("task-view", dry_run=True)
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["action"] == "task_view"
    assert out["combo"] == "win+tab"
    assert out["dispatched"] is False
    assert out["dry_run"] is True


def test_manage_virtual_desktop_invalid_action_rejected() -> None:
    out = dw.manage_virtual_desktop("teleport")
    assert out["ok"] is False
    assert out["verified"] is False
    assert "no válida" in out["error"].lower()


def test_manage_virtual_desktop_non_windows_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dw.os, "name", "posix")

    info = dw.manage_virtual_desktop("info")
    assert info["ok"] is True
    assert info["supported"] is False
    assert info["monitor_count"] is None
    assert info["desktop_name_available"] is False

    nxt = dw.manage_virtual_desktop("next")
    assert nxt["ok"] is False
    assert nxt["supported"] is False
    assert nxt["dispatched"] is False


def test_manage_virtual_desktop_info_reads_monitors_and_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    id1 = uuid.UUID("11111111-1111-1111-1111-111111111111")
    id2 = uuid.UUID("22222222-2222-2222-2222-222222222222")
    raw_ids = id1.bytes_le + id2.bytes_le
    raw_cur = id2.bytes_le
    cur_guid = f"{{{str(id2).upper()}}}"

    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(
        dw,
        "_query_monitor_info",
        lambda: {"monitor_count": 2, "virtual_screen": {"left": 0, "top": 0, "width": 3840, "height": 1080}},
    )
    keys = {
        dw._VD_REGISTRY_PATH: {
            "VirtualDesktopIDs": raw_ids,
            "CurrentVirtualDesktop": raw_cur,
        },
        rf"{dw._VD_REGISTRY_PATH}\Desktops\{cur_guid}": {"Name": "Trabajo"},
    }
    with _fake_winreg(keys):
        out = dw.manage_virtual_desktop("info")

    assert out["ok"] is True
    assert out["verified"] is True
    assert out["monitor_count"] == 2
    assert out["virtual_screen"]["width"] == 3840
    assert out["virtual_desktop_count"] == 2
    assert out["current_desktop_index"] == 2
    assert out["current_desktop_name"] == "Trabajo"
    assert out["desktop_index_available"] is True
    assert out["desktop_name_available"] is True


def test_manage_virtual_desktop_info_handles_missing_registry_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(
        dw,
        "_query_monitor_info",
        lambda: {"monitor_count": 1, "virtual_screen": {"left": 0, "top": 0, "width": 1920, "height": 1080}},
    )
    with _fake_winreg({}):
        out = dw.manage_virtual_desktop("info")

    assert out["ok"] is True
    assert out["monitor_count"] == 1
    assert out["virtual_desktop_count"] is None
    assert out["current_desktop_index"] is None
    assert out["current_desktop_name"] is None
    assert out["desktop_index_available"] is False
    assert out["desktop_name_available"] is False
    assert out["registry_source_ok"] is False


@pytest.mark.parametrize(
    ("action", "expected_combo"),
    [
        ("select_all", "ctrl+a"),
        ("copy", "ctrl+c"),
        ("cut", "ctrl+x"),
        ("paste", "ctrl+v"),
        ("undo", "ctrl+z"),
        ("redo", "ctrl+y"),
    ],
)
def test_clipboard_edit_actions_send_exact_combos_without_enter(
    monkeypatch: pytest.MonkeyPatch, action: str, expected_combo: str
) -> None:
    sent: list[str] = []
    wc = _make_fake_wc(
        sent_combos=sent,
        clipboard_seq=[(True, "old"), (True, "new")],
    )
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc)
    monkeypatch.setattr(dw, "_get_foreground_window_info", lambda _wc=None: (1234, "doc.txt - Notepad"))

    out = dw.clipboard_edit_action(action, settle_ms=0)
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["combo"] == expected_combo
    assert out["auto_submit"] is False
    assert out["foreground_window_title"] == "doc.txt - Notepad"
    assert sent == [expected_combo]
    assert all("enter" not in c and "return" not in c for c in sent)


def test_clipboard_edit_copy_and_cut_detect_delta_and_redact_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_value = "SUPER_SECRET_TOKEN_XYZ"
    wc_copy = _make_fake_wc(clipboard_seq=[(True, "before"), (True, secret_value)])
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc_copy)
    monkeypatch.setattr(dw, "_get_foreground_window_info", lambda _wc=None: (55, "Editor"))

    out_copy = dw.clipboard_edit_action("copy", settle_ms=0)
    assert out_copy["ok"] is True
    assert out_copy["clipboard_check_available"] is True
    assert out_copy["clipboard_changed"] is True
    assert out_copy["clipboard_before_len"] == len("before")
    assert out_copy["clipboard_after_len"] == len(secret_value)
    assert out_copy["clipboard_has_text"] is True
    assert secret_value not in repr(out_copy)

    reg = InMemoryToolRegistry()
    dw.register_desktop_workspace_tools(reg)
    ce = reg.get("clipboard_edit_action")
    assert ce is not None and ce.verifier is not None
    vr = ce.verifier({"action": "copy"}, out_copy)
    assert vr.verified is True
    assert vr.evidence["clipboard_changed"] is True
    assert vr.evidence["auto_submit"] is False

    wc_unchanged = _make_fake_wc(clipboard_seq=[(True, "same"), (True, "same")])
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc_unchanged)
    out_cut = dw.clipboard_edit_action("cut", settle_ms=0)
    assert out_cut["ok"] is True
    assert out_cut["clipboard_check_available"] is True
    assert out_cut["clipboard_changed"] is False
    assert "no cambió" in out_cut["note"].lower()


def test_clipboard_edit_window_hint_focuses_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    fcalls: list[str] = []
    wc_fail = _make_fake_wc(
        sent_combos=sent,
        focus_calls=fcalls,
        focus_result={"ok": False, "found": False, "query": "missing"},
    )
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc_fail)

    out_fail = dw.clipboard_edit_action("cut", window_hint="missing", settle_ms=0)
    assert out_fail["ok"] is False
    assert out_fail["dispatched"] is False
    assert fcalls == ["missing"]
    assert sent == []

    wc_ok = _make_fake_wc(sent_combos=sent, focus_calls=fcalls)
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc_ok)
    monkeypatch.setattr(dw, "_get_foreground_window_info", lambda _wc=None: (1234, "Notas - Bloc de notas"))

    out_ok = dw.clipboard_edit_action("paste", window_hint="notepad", settle_ms=0)
    assert out_ok["ok"] is True
    assert fcalls == ["missing", "notepad"]
    assert sent == ["ctrl+v"]
    assert out_ok["foreground_window_title"] == "Notas - Bloc de notas"


def test_clipboard_edit_save_check_detects_unsaved_without_keystrokes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    wc = _make_fake_wc(sent_combos=sent)
    monkeypatch.setattr(dw.os, "name", "nt")
    monkeypatch.setattr(dw, "_lazy_windows_control", lambda: wc)

    monkeypatch.setattr(dw, "_get_foreground_window_info", lambda _wc=None: (10, "*notas.txt - Bloc de notas"))
    dirty = dw.clipboard_edit_action("save_check")
    assert dirty["ok"] is True
    assert dirty["verified"] is True
    assert dirty["dispatched"] is False
    assert dirty["auto_submit"] is False
    assert dirty["has_unsaved_indicator"] is True
    assert "leading_asterisk" in dirty["unsaved_reasons"]
    assert sent == []

    monkeypatch.setattr(dw, "_get_foreground_window_info", lambda _wc=None: (10, "notas.txt - Bloc de notas"))
    clean = dw.clipboard_edit_action("save_check")
    assert clean["ok"] is True
    assert clean["has_unsaved_indicator"] is False
    assert clean["unsaved_reasons"] == []
    assert sent == []


def test_clipboard_edit_dry_run_invalid_and_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = dw.clipboard_edit_action("delete_everything")
    assert bad["ok"] is False
    assert bad["auto_submit"] is False

    def _boom() -> Any:
        raise AssertionError("windows_control must not be imported during dry_run")

    monkeypatch.setattr(dw, "_lazy_windows_control", _boom)
    dry = dw.clipboard_edit_action("copy", window_hint="notepad", dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["dispatched"] is False
    assert dry["combo"] == "ctrl+c"
    assert dry["auto_submit"] is False
    assert dry["will_check_clipboard"] is True

    monkeypatch.setattr(dw.os, "name", "posix")
    non_win = dw.clipboard_edit_action("paste")
    assert non_win["ok"] is False
    assert non_win["supported"] is False
    assert non_win["auto_submit"] is False
