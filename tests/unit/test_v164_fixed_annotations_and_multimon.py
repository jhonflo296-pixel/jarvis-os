"""Tests for v164: delta-reanchoring, copy/duplicate annotations, and 3+ monitor index tracking."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtWidgets import QApplication

import jarvis.perception.window_tracker as wt_mod
from jarvis.core.state import BoundedEventBus
from jarvis.perception.context_store import ContextStore
from jarvis.perception.window_tracker import WindowTracker
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _ensure_qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_overlay() -> ScreenGuidanceOverlayWidget:
    _ensure_qapp()
    rt = SimpleNamespace(event_bus=BoundedEventBus())
    overlay = ScreenGuidanceOverlayWidget(rt)
    overlay.resize(1280, 720)
    return overlay


def test_delta_reanchor_translates_annotations_and_clamps_to_monitor_bounds() -> None:
    overlay = _make_overlay()
    try:
        mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "n_pin",
                    "text": "Nota fijada",
                    "x": -1600,
                    "y": 200,
                    "target_x": -1500,
                    "target_y": 260,
                    "avoid_rect": {"x": -1700, "y": 180, "w": 120, "h": 40},
                    "anchor_rect": {"x": -1620, "y": 190, "w": 100, "h": 30},
                    "keep_visible": True,
                },
                {
                    "shape": "arrow",
                    "note_id": "a_pin",
                    "x": -1400,
                    "y": 300,
                    "target_x": -1250,
                    "target_y": 380,
                    "keep_visible": True,
                },
            ],
            anchor_hwnd=501,
            anchor_title="Editor",
            anchor_rect={"x": -1800, "y": 100, "w": 1000, "h": 700},
            monitor_index=2,
            monitor_bounds=mb,
            dpi_scale=1.5,
            now=10.0,
        )
        note = overlay._annotations[0]
        arrow = overlay._annotations[1]
        note["layout_rect"] = QRectF(200.0, 120.0, 180.0, 50.0)
        note["locked_left"] = 200.0
        note["locked_top"] = 120.0
        note["locked_center_x"] = 290.0
        note["_anim_from_rect"] = QRectF(180.0, 110.0, 180.0, 50.0)

        # Move same foreground window by (+90, +45) physical => (+60, +30) logical at 1.5x DPI
        probe = {
            "foreground_hwnd": 501,
            "foreground_title": "Editor",
            "anchor_exists": True,
            "anchor_minimized": False,
            "anchor_rect": {"x": -1710, "y": 145, "w": 1000, "h": 700},
        }
        res = overlay.check_anchor_validity(probe_override=probe)
        assert res is None
        assert overlay.has_active_annotations is True
        assert overlay._anchor_rect == {"x": -1710, "y": 145, "w": 1000, "h": 700}

        assert note["x"] == pytest.approx(-1510.0)
        assert note["y"] == pytest.approx(245.0)
        assert note["target_x"] == pytest.approx(-1410.0)
        assert note["target_y"] == pytest.approx(305.0)
        assert note["avoid_rect"] == {"x": -1610, "y": 225, "w": 120, "h": 40}
        assert note["anchor_rect"] == {"x": -1530, "y": 235, "w": 100, "h": 30}
        assert note["layout_rect"].left() == pytest.approx(260.0)
        assert note["layout_rect"].top() == pytest.approx(150.0)
        assert note["locked_left"] == pytest.approx(260.0)
        assert note["locked_top"] == pytest.approx(150.0)
        assert note["locked_center_x"] == pytest.approx(350.0)
        assert note["_anim_from_rect"].left() == pytest.approx(240.0)
        assert note["_anim_from_rect"].top() == pytest.approx(140.0)

        assert arrow["x"] == pytest.approx(-1310.0)
        assert arrow["y"] == pytest.approx(345.0)
        assert arrow["target_x"] == pytest.approx(-1160.0)
        assert arrow["target_y"] == pytest.approx(425.0)

        # Large shift toward edge clamps safely inside monitor_bounds (still overlapping window)
        probe["anchor_rect"] = {"x": -100, "y": 900, "w": 1000, "h": 700}
        assert overlay.check_anchor_validity(probe_override=probe) is None
        assert note["x"] == pytest.approx(0.0)
        assert note["y"] == pytest.approx(1000.0)
        assert arrow["x"] == pytest.approx(0.0)
        assert arrow["y"] == pytest.approx(1080.0)

        # Pure resize within bounds keeps annotations alive and updates anchor_rect
        probe["anchor_rect"] = {"x": -100, "y": 900, "w": 1150, "h": 720}
        assert overlay.check_anchor_validity(probe_override=probe) is None
        assert overlay._anchor_rect == {"x": -100, "y": 900, "w": 1150, "h": 720}
        assert overlay.has_active_annotations is True

        # Moving completely off-screen clears with window_moved
        probe["anchor_rect"] = {"x": 500, "y": 200, "w": 800, "h": 600}
        assert overlay.check_anchor_validity(probe_override=probe) == "window_moved"
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_moved"
    finally:
        overlay.close()


def test_check_anchor_validity_still_clears_on_close_minimize_and_focus_change() -> None:
    overlay = _make_overlay()
    try:
        def _arm() -> None:
            overlay.show_annotations(
                [{"shape": "note", "note_id": "n1", "text": "Hola", "x": 100, "y": 100}],
                anchor_hwnd=777,
                anchor_title="Notepad",
                anchor_rect={"x": 50, "y": 50, "w": 800, "h": 600},
                monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
                dpi_scale=1.0,
                now=1.0,
            )

        _arm()
        assert overlay.check_anchor_validity(
            probe_override={
                "foreground_hwnd": 777,
                "foreground_title": "Notepad",
                "anchor_exists": False,
                "anchor_minimized": False,
                "anchor_rect": {"x": 50, "y": 50, "w": 800, "h": 600},
            }
        ) == "window_closed"

        _arm()
        assert overlay.check_anchor_validity(
            probe_override={
                "foreground_hwnd": 777,
                "foreground_title": "Notepad",
                "anchor_exists": True,
                "anchor_minimized": True,
                "anchor_rect": {"x": 50, "y": 50, "w": 800, "h": 600},
            }
        ) == "window_closed"

        _arm()
        assert overlay.check_anchor_validity(
            probe_override={
                "foreground_hwnd": 888,
                "foreground_title": "Calculator",
                "anchor_exists": True,
                "anchor_minimized": False,
                "anchor_rect": {"x": 50, "y": 50, "w": 800, "h": 600},
            }
        ) == "window_changed"
    finally:
        overlay.close()


def test_copy_annotation_and_event_bus_actions() -> None:
    overlay = _make_overlay()
    try:
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "sticky_1",
                    "text": "Recordatorio",
                    "x": 120,
                    "y": 140,
                    "avoid_rect": {"x": 100, "y": 120, "w": 80, "h": 30},
                    "keep_visible": True,
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=5.0,
        )
        src = overlay._annotations[0]
        src["layout_rect"] = QRectF(120.0, 140.0, 150.0, 44.0)
        src["locked_left"] = 120.0
        src["locked_top"] = 140.0
        src["locked_center_x"] = 195.0

        # Duplicate by note_id
        copy_id_1 = overlay.copy_annotation("sticky_1", dx=24.0, dy=24.0, now=6.0)
        assert copy_id_1 is not None and copy_id_1 != "sticky_1"
        assert len(overlay._annotations) == 2
        dup1 = overlay._annotations[1]
        assert dup1["note_id"] == copy_id_1
        assert dup1["text"] == "Recordatorio"
        assert dup1["x"] == pytest.approx(144.0)
        assert dup1["y"] == pytest.approx(164.0)
        assert dup1["layout_rect"].left() == pytest.approx(144.0)
        assert dup1["layout_rect"].top() == pytest.approx(164.0)
        assert dup1["avoid_rect"] is not src["avoid_rect"]
        assert dup1["layout_rect"] is not src["layout_rect"]
        assert dup1["step_number"] != src["step_number"]

        # Repeated copy generates another distinct note_id
        copy_id_2 = overlay.copy_annotation(src["step_number"], dx=2000.0, dy=2000.0, now=7.0)
        assert copy_id_2 is not None and copy_id_2 not in ("sticky_1", copy_id_1)
        dup2 = overlay._annotations[2]
        assert dup2["x"] == pytest.approx(1280.0)
        assert dup2["y"] == pytest.approx(720.0)
        assert dup2["layout_rect"].right() <= 1280.0 + 1e-6
        assert dup2["layout_rect"].bottom() <= 720.0 + 1e-6

        # Unknown / invalid returns None
        assert overlay.copy_annotation("does_not_exist") is None
        assert overlay.copy_annotation("sticky_1", dx=float("nan")) is None

        # Event bus "copy" and "duplicate" actions
        bus = overlay.runtime.event_bus
        bus.publish("agent.guidance", {"action": "copy", "note_id": "sticky_1", "dx": 10, "dy": 15})
        bus.publish("agent.guidance", {"action": "duplicate", "step_number": src["step_number"]})
        assert overlay.process_pending_events(now=8.0) is True
        assert len(overlay._annotations) == 5
        ids = [a["note_id"] for a in overlay._annotations]
        assert len(ids) == len(set(ids))
        assert overlay._annotations[3]["x"] == pytest.approx(130.0)
        assert overlay._annotations[3]["y"] == pytest.approx(155.0)
        assert overlay._annotations[4]["x"] == pytest.approx(144.0)
        assert overlay._annotations[4]["y"] == pytest.approx(164.0)
    finally:
        overlay.close()


def test_window_tracker_resolves_three_plus_monitors(monkeypatch: pytest.MonkeyPatch) -> None:
    monitors = [
        # (hmon, left, top, right, bottom, is_primary)
        (1001, -1920, 0, 0, 1080, False),
        (1002, 0, 0, 1920, 1080, True),
        (1003, 1920, 0, 3840, 1080, False),
    ]
    windows = {
        11: (1001, "Left App", (-1600, 100, -600, 800)),
        22: (1002, "Primary App", (100, 100, 1000, 800)),
        33: (1003, "Right App", (2100, 100, 3100, 800)),
    }
    mon_by_handle = {m[0]: m for m in monitors}

    class _FakeUser32:
        def IsWindowVisible(self, hwnd: int) -> bool:
            return hwnd in windows

        def GetWindowTextLengthW(self, hwnd: int) -> int:
            return len(windows[hwnd][1]) if hwnd in windows else 0

        def GetWindowTextW(self, hwnd: int, buf: Any, _n: int) -> int:
            t = windows[hwnd][1]
            buf.value = t
            return len(t)

        def GetClassNameW(self, _hwnd: int, buf: Any, _n: int) -> int:
            buf.value = "FakeClass"
            return 9

        def GetWindowThreadProcessId(self, _hwnd: int, pid_ptr: Any) -> int:
            pid_ptr._obj.value = 0
            return 1

        def GetWindowRect(self, hwnd: int, rc_ptr: Any) -> int:
            left, top, right, bottom = windows[hwnd][2]
            rc_ptr._obj.left, rc_ptr._obj.top, rc_ptr._obj.right, rc_ptr._obj.bottom = left, top, right, bottom
            return 1

        def IsIconic(self, _hwnd: int) -> bool:
            return False

        def IsZoomed(self, _hwnd: int) -> bool:
            return False

        def MonitorFromWindow(self, hwnd: int, _flags: int) -> int:
            return windows[hwnd][0]

        def GetMonitorInfoW(self, hmon: int, mi_ptr: Any) -> int:
            _hm, left, top, right, bottom, is_prim = mon_by_handle[hmon]
            mi = mi_ptr._obj
            mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = left, top, right, bottom
            mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = left, top, right, bottom
            mi.dwFlags = 1 if is_prim else 0
            return 1

        def EnumDisplayMonitors(self, _hdc: Any, _lprc: Any, cb: Any, _data: int) -> bool:
            for hm, left, top, right, bottom, _is_prim in monitors:
                rc = wintypes.RECT(left, top, right, bottom)
                if not cb(hm, 0, ctypes.pointer(rc), 0):
                    break
            return True

    monkeypatch.setattr(wt_mod.os, "name", "nt")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=_FakeUser32()))
    tracker = WindowTracker(context_store=ContextStore())

    info1 = tracker.inspect_hwnd(11)
    info2 = tracker.inspect_hwnd(22)
    info3 = tracker.inspect_hwnd(33)
    assert info1 is not None and info1["monitor_index"] == 1
    assert info2 is not None and info2["monitor_index"] == 2
    assert info3 is not None and info3["monitor_index"] == 3

    # Rect-match fallback works even if hmon handle doesn't match (e.g. 64-bit truncation)
    class _FakeMI:
        dwFlags = 0
        rcMonitor = wintypes.RECT(1920, 0, 3840, 1080)

    assert tracker._resolve_monitor_index(_FakeUser32(), 999999, _FakeMI()) == 3

    # Graceful fallback when EnumDisplayMonitors is absent
    assert tracker._resolve_monitor_index(SimpleNamespace(), 1003, _FakeMI()) == 2
    primary_mi = SimpleNamespace(dwFlags=1, rcMonitor=wintypes.RECT(0, 0, 1920, 1080))
    assert tracker._resolve_monitor_index(SimpleNamespace(), 1002, primary_mi) == 1
