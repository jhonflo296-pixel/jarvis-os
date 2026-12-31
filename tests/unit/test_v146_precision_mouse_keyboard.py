"""Unit tests for v146 precision OS-wide mouse, drag, multi-monitor clamping, and keyboard control."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jarvis.tools import windows_control as wc
from jarvis.tools.registry import InMemoryToolRegistry


class _FakeUser32:
    def __init__(self, *, drift: tuple[int, int] = (0, 0)) -> None:
        self.x = 100
        self.y = 100
        self.drift = drift
        self.set_calls: list[tuple[int, int]] = []
        self.send_inputs: list[int] = []
        self._resnapped = False

    def GetCursorPos(self, pt_ptr: Any) -> int:
        pt = pt_ptr._obj
        pt.x = self.x
        pt.y = self.y
        return 1

    def SetCursorPos(self, x: int, y: int) -> int:
        self.set_calls.append((int(x), int(y)))
        if self.drift != (0, 0) and (int(x), int(y)) == (400, 300) and not self._resnapped:
            self.x = int(x) + self.drift[0]
            self.y = int(y) + self.drift[1]
            self._resnapped = True
        else:
            self.x = int(x)
            self.y = int(y)
        return 1

    def SendInput(self, count: int, inp_ptr: Any, _size: int) -> int:
        inp = inp_ptr._obj
        flags = int(inp.union.mi.dwFlags)
        self.send_inputs.append(flags)
        return int(count)


def _patch_fake_win32(monkeypatch: Any, fake: _FakeUser32) -> None:
    fake_ctypes = type(
        "C",
        (),
        {
            "windll": type("W", (), {"user32": fake})(),
            "byref": wc.ctypes.byref,
            "sizeof": wc.ctypes.sizeof,
        },
    )()
    monkeypatch.setattr(wc, "ctypes", fake_ctypes)
    monkeypatch.setattr(wc, "_ensure_dpi_awareness", lambda: None)
    monkeypatch.setattr(wc, "get_virtual_screen_bounds", lambda: {"left": 0, "top": 0, "width": 1920, "height": 1080})
    monkeypatch.setattr(wc.time, "sleep", lambda _s: None)


def test_clamp_to_virtual_screen_supports_negative_multimonitor_coords(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        wc,
        "get_virtual_screen_bounds",
        lambda: {"left": -1920, "top": 0, "width": 3840, "height": 1080},
    )
    assert wc.clamp_to_virtual_screen(-2500, -50) == (-1920, 0)
    assert wc.clamp_to_virtual_screen(-640, 500) == (-640, 500)
    assert wc.clamp_to_virtual_screen(5000, 2000) == (1919, 1079)


def test_smooth_move_cursor_respects_speed_preset_and_resnaps_drift(monkeypatch: Any) -> None:
    fake = _FakeUser32(drift=(5, -4))
    _patch_fake_win32(monkeypatch, fake)
    prev = wc.get_mouse_speed_preset()
    try:
        wc.set_mouse_speed_preset("fast")
        ax, ay = wc.smooth_move_cursor(400, 300)
        assert (ax, ay) == (400, 300)
        # Fast preset uses 4 steps + 1 precision re-snap = 5 SetCursorPos calls
        assert len(fake.set_calls) == 5
        assert fake.set_calls[-1] == (400, 300)
    finally:
        wc.set_mouse_speed_preset(prev)


def test_perform_precision_drag_dispatches_down_move_and_guaranteed_up(monkeypatch: Any) -> None:
    fake = _FakeUser32()
    _patch_fake_win32(monkeypatch, fake)
    monkeypatch.setattr(wc, "verify_foreground_hwnd", lambda _h: True)

    res = wc.perform_precision_drag(200, 200, 600, 400, steps=6, duration_s=0.02, expected_hwnd=1234)
    assert res["ok"] is True
    assert res["released"] is True
    assert res["start_xy"] == [200, 200]
    assert res["end_xy"] == [600, 400]
    assert fake.send_inputs[0] == wc.MOUSEEVENTF_LEFTDOWN
    assert fake.send_inputs[-1] == wc.MOUSEEVENTF_LEFTUP
    assert any(f & wc.MOUSEEVENTF_ABSOLUTE for f in fake.send_inputs[1:-1])


def test_perform_precision_drag_releases_button_on_focus_loss(monkeypatch: Any) -> None:
    fake = _FakeUser32()
    _patch_fake_win32(monkeypatch, fake)
    checks = iter([True, True, False])
    monkeypatch.setattr(wc, "verify_foreground_hwnd", lambda _h: next(checks, False))

    res = wc.perform_precision_drag(100, 100, 500, 500, steps=6, expected_hwnd=1234)
    assert res["ok"] is False
    assert res["error"] == "focus_lost"
    assert res["released"] is True
    assert fake.send_inputs[-1] == wc.MOUSEEVENTF_LEFTUP


def test_keyboard_mouse_action_supports_drag_middle_click_hover_and_window_hint(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    fake = _FakeUser32()
    _patch_fake_win32(monkeypatch, fake)
    focused: list[str] = []
    monkeypatch.setattr(
        wc,
        "focus_window_by_query",
        lambda q: focused.append(q) or {"ok": True, "hwnd": 777},
    )
    monkeypatch.setattr(wc, "verify_foreground_hwnd", lambda _h: True)

    reg = InMemoryToolRegistry()
    wc.register_advanced_windows_tools(reg, workspace_root=tmp_path)
    handler = reg.get("keyboard_mouse_action").handler

    out_hover = handler({"action": "hover", "x": 220, "y": 180, "window_hint": "Notepad"})
    assert out_hover["action"] == "hover"
    assert out_hover["actual_xy"] == [220, 180]
    assert fake.send_inputs == []

    out_mid = handler({"action": "middle_click", "x": 300, "y": 250, "window_hint": "Notepad"})
    assert focused == ["Notepad", "Notepad"]
    assert out_mid["action"] == "middle_click"
    assert wc.MOUSEEVENTF_MIDDLEDOWN in fake.send_inputs
    assert wc.MOUSEEVENTF_MIDDLEUP in fake.send_inputs

    out_drag = handler({"action": "drag", "x": 120, "y": 120, "to_x": 420, "to_y": 320, "window_hint": "Excel"})
    assert out_drag["ok"] is True
    assert out_drag["target_xy"] == [420, 320]
    assert out_drag["details"]["released"] is True

    with pytest.raises(ValueError):
        handler({"action": "drag", "x": 10, "y": 10})
