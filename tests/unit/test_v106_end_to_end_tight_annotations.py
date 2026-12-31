from __future__ import annotations

import io
import json
import shutil
import sqlite3
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, UserRequest
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    ScreenGuidanceOverlayWidget,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "permissions_state.json").write_text(
        json.dumps(
            {
                "resources": {
                    "screen": True,
                    "microphone": True,
                    "keyboard_mouse": True,
                    "camera": False,
                    "files_workspace": True,
                }
            }
        ),
        encoding="utf-8",
    )
    return root


def _make_sample_jpeg(size: tuple[int, int] = (640, 360), rgb: tuple[int, int, int] = (24, 32, 46)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int | None = None,
    height: int | None = None,
    *,
    dpr: float | None = None,
    phase: float = 0.0,
) -> QPixmap:
    w = max(40, int(width if width is not None else overlay.width()))
    h = max(40, int(height if height is not None else overlay.height()))
    pm = QPixmap(w, h)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    overlay.render_annotations(painter, float(w), float(h), dpr=dpr, phase=phase, draw_progress=1.0)
    painter.end()
    return pm


def _ink_bounding_box_in_region(
    pm: QPixmap,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> tuple[int, int, int, int] | None:
    img = pm.toImage()
    min_x, min_y = img.width(), img.height()
    max_x, max_y = -1, -1
    for y in range(max(0, y0), min(img.height(), y1)):
        for x in range(max(0, x0), min(img.width(), x1)):
            if img.pixelColor(x, y).alpha() >= 120:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x or max_y < min_y:
        return None
    return (min_x, min_y, max_x, max_y)


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _patch_input_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    spies: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "wheel": [], "move": [], "drag": []}
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda *a, **kw: spies["click"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *a, **kw: spies["type"].append((a, kw)) or 0)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *a, **kw: spies["hotkey"].append((a, kw)) or True)
    monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *a, **kw: spies["wheel"].append((a, kw)) or {"ok": True})
    monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *a, **kw: spies["move"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "perform_drag_drop", lambda *a, **kw: spies["drag"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)
    return spies


def _patch_window_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 9101,
    title: str = "Panel de Trabajo",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 40, "y": 40, "w": 1400, "h": 900}),
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: dpi_scale)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: dict(monitor_rect or {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}),
    )


def _patch_mock_capture(
    rt: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    jpeg_bytes: bytes | None = None,
    width: int = 1920,
    height: int = 1080,
    monitor_left: int = 0,
    monitor_top: int = 0,
    window_title: str = "Panel de Trabajo",
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    payload = jpeg_bytes if jpeg_bytes is not None else _make_sample_jpeg((640, 360))

    def _fake_capture(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": True,
            "blocked": False,
            "width": width,
            "height": height,
            "monitor_left": monitor_left,
            "monitor_top": monitor_top,
            "jpeg_bytes": payload,
            "screen_changed": True,
            "window_title": window_title,
        }

    monkeypatch.setattr(rt.capture, "capture_screen", _fake_capture)
    monkeypatch.setattr(rt.capture, "_any_visible_excluded_window", lambda: None, raising=False)
    return calls


class _MockScreen:
    def __init__(self, geo: QRect, dpr: float, virtual_geo: QRect | None = None) -> None:
        self._geo = geo
        self._dpr = dpr
        self._vgeo = virtual_geo or geo

    def geometry(self) -> QRect:
        return self._geo

    def availableGeometry(self) -> QRect:  # noqa: N802 - Qt API
        return self._geo

    def virtualGeometry(self) -> QRect:  # noqa: N802 - Qt API
        return self._vgeo

    def devicePixelRatio(self) -> float:  # noqa: N802 - Qt API
        return self._dpr


def _assert_zero_persisted_screenshots(repo_root: Path) -> None:
    db_path = repo_root / "data" / "jarvis.db"
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT state_json FROM missions").fetchall()
        finally:
            conn.close()
        for (state_json,) in rows:
            assert "screenshot_b64" not in state_json
            assert "jpeg_bytes" not in state_json
            assert "/9j/" not in state_json
    assert list(repo_root.rglob("*.jpg")) == []
    assert list(repo_root.rglob("*.jpeg")) == []
    assert list(repo_root.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 1. Small Icon (18x18), Short Text Label (94x20) Next to Neighbor (16px away),
#    and Screen-Edge Targets (x=4, y=4 & bottom-right) — Full Isolated E2E
# ---------------------------------------------------------------------------


def test_v106_e2e_small_icon_short_text_neighbor_and_screen_edge_tight_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=9101,
        title="Consola de Operaciones",
        rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
        monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        dpi_scale=1.0,
    )

    # Controls include:
    # - Small icon 18x18 ("Campana")
    # - Short text label 94x20 ("Panel Norte") enclosed by a wide 480x80 Group container,
    #   with a neighboring button 16px away on right (x=610), left (x=484), top (y=374), bottom (y=426)
    # - Top-left screen-edge target right near (4, 4): rect (0, 0, 16, 16) -> center (8, 8) and (4, 4)
    # - Bottom-right screen-edge target: center (1916, 1076)
    uia_controls = [
        {"name": "Campana", "role": "Button", "rect": {"x": 391, "y": 291, "w": 18, "h": 18}},
        {"name": "Panel Norte", "role": "Group", "rect": {"x": 420, "y": 360, "w": 480, "h": 80}},
        {"name": "Panel Norte", "role": "Text", "rect": {"x": 500, "y": 390, "w": 94, "h": 20}},
        {"name": "Vecino Derecho", "role": "Button", "rect": {"x": 610, "y": 390, "w": 84, "h": 20}},
        {"name": "Inicio Esquina", "role": "Button", "rect": {"x": 0, "y": 0, "w": 8, "h": 8}},
        {"name": "Reloj Esquina", "role": "Button", "rect": {"x": 1906, "y": 1066, "w": 14, "h": 14}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    repo = _isolated_repo(tmp_path, "v106_e2e_tight_shapes")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    capture_calls = _patch_mock_capture(rt, monkeypatch)
    overlay = ScreenGuidanceOverlayWidget(rt)
    try:
        # A) Small icon target (18x18) -> tight fine outline without huge minimum radius
        task_icon = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el icono Campana?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        assert task_icon.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True
        assert overlay.active_annotations_count == 1
        ann_icon = overlay._annotations[0]
        assert ann_icon["width"] == pytest.approx(18.0, abs=0.5)
        assert ann_icon["height"] == pytest.approx(18.0, abs=0.5)
        cx, cy, rx, ry, sw = overlay._compute_oval_geometry(ann_icon, view_w=1920.0, view_h=1080.0)
        assert cx == pytest.approx(400.0, abs=0.6)
        assert cy == pytest.approx(300.0, abs=0.6)
        assert rx == pytest.approx(ry, abs=0.3)
        assert 22.0 <= rx * 2.0 <= 32.0
        assert 22.0 <= ry * 2.0 <= 32.0
        assert 2.0 <= sw <= 2.4

        pm_icon = _render_overlay(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        ink_icon = _ink_bounding_box_in_region(pm_icon, 360, 260, 417, 340)
        assert ink_icon is not None
        assert (ink_icon[2] - ink_icon[0]) <= 34
        assert (ink_icon[3] - ink_icon[1]) <= 34
        assert pm_icon.toImage().pixelColor(400, 300).alpha() == 0

        # B) Short text label (94x20) inside enclosing 480x80 Group, next to neighbor 16px away ->
        #    selects tight 94x20 inner Text & hugs tightly without overlapping neighbor!
        task_text = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el texto Panel Norte?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.0)
        assert task_text.status == TaskStatus.SUCCEEDED
        assert overlay.active_annotations_count == 1
        ann_txt = overlay._annotations[0]
        assert ann_txt["width"] == pytest.approx(94.0, abs=0.5)
        assert ann_txt["height"] == pytest.approx(20.0, abs=0.5)
        tx, ty, trx, try_, tsw = overlay._compute_oval_geometry(ann_txt, view_w=1920.0, view_h=1080.0)
        assert tx == pytest.approx(547.0, abs=0.6)
        assert ty == pytest.approx(400.0, abs=0.6)
        assert trx > try_ * 3.0
        assert 102.0 <= trx * 2.0 <= 112.0
        assert 25.0 <= try_ * 2.0 <= 30.0
        assert 2.0 <= tsw <= 2.4

        # Target spans x=[500..594], y=[390..410]; neighbors 16px away sit at x=610, x=484, y=374, y=426
        assert (tx + trx * 1.02 + tsw * 0.5) < 610.0
        assert (tx - trx * 1.02 - tsw * 0.5) > 484.0
        assert (ty - try_ * 1.02 - tsw * 0.5) > 374.0
        assert (ty + try_ * 1.02 + tsw * 0.5) < 426.0

        pm_txt = _render_overlay(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        img_txt = pm_txt.toImage()
        assert img_txt.pixelColor(547, 400).alpha() == 0  # text center clean
        assert img_txt.pixelColor(484, 400).alpha() == 0  # left neighbor 16px away untouched
        assert img_txt.pixelColor(547, 374).alpha() == 0  # top neighbor 16px away untouched
        assert img_txt.pixelColor(547, 426).alpha() == 0  # bottom neighbor 16px away untouched

        # C) Screen-edge top-left (x=4, y=4) -> cleanly clamped inside viewport without drifting off-target
        task_tl = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Inicio Esquina?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.0)
        assert task_tl.status == TaskStatus.SUCCEEDED
        tl_cx, tl_cy, tl_rx, tl_ry, tl_sw = overlay._compute_oval_geometry(
            overlay._annotations[0], view_w=1920.0, view_h=1080.0
        )
        pad_tl = tl_sw * 0.5 + 1.5
        assert tl_cx - tl_rx >= pad_tl - 0.1
        assert tl_cy - tl_ry >= pad_tl - 0.1
        assert tl_cx + tl_rx < 24.0
        assert tl_cy + tl_ry < 24.0
        clip = QRectF(pad_tl, pad_tl, 1920.0 - 2.0 * pad_tl, 1080.0 - 2.0 * pad_tl)
        path_tl = overlay._build_hand_drawn_loop_path(
            QPointF(tl_cx, tl_cy), tl_rx, ry=tl_ry, progress=1.0, seed=7, clip_rect=clip
        )
        assert path_tl.boundingRect().left() >= 0.0
        assert path_tl.boundingRect().top() >= 0.0

        # D) Screen-edge bottom-right -> cleanly inside viewport bounds
        task_br = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Reloj Esquina?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=4.0)
        assert task_br.status == TaskStatus.SUCCEEDED
        br_cx, br_cy, br_rx, br_ry, br_sw = overlay._compute_oval_geometry(
            overlay._annotations[0], view_w=1920.0, view_h=1080.0
        )
        pad_br = br_sw * 0.5 + 1.5
        assert br_cx + br_rx <= 1920.0 - pad_br + 0.1
        assert br_cy + br_ry <= 1080.0 - pad_br + 0.1
        assert br_cx - br_rx > 1890.0
        assert br_cy - br_ry > 1050.0
        pm_br = _render_overlay(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        assert _ink_bounding_box_in_region(pm_br, 1885, 1045, 1920, 1080) is not None

        assert capture_calls == []
        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_persisted_screenshots(repo)
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. DPI Scales (100%, 125%, 150%, 200%) & Multi-Monitor (-1920..0 & +1920..3840)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
def test_v106_e2e_dpi_scales_and_multimonitor_accurate_tight_logical_geometry(
    dpi_scale: float,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])
    _patch_input_spies(monkeypatch)

    phys_w = int(round(1920 * dpi_scale))
    phys_h = int(round(1080 * dpi_scale))
    mon_primary = {"left": 0, "top": 0, "width": phys_w, "height": phys_h, "is_primary": True}
    _patch_window_context(
        monkeypatch,
        hwnd=9201,
        title=f"Escala {int(dpi_scale * 100)}%",
        rect={"x": 0, "y": 0, "w": phys_w, "h": phys_h},
        monitor_rect=mon_primary,
        dpi_scale=dpi_scale,
    )

    # Logical 94x20 target centered at logical (640, 320) -> physical scaled by dpi_scale
    pw = int(round(94 * dpi_scale))
    ph = int(round(20 * dpi_scale))
    px = int(round(640 * dpi_scale - pw / 2.0))
    py = int(round(320 * dpi_scale - ph / 2.0))
    uia_controls = [
        {"name": "Filtro Rápido", "role": "Button", "rect": {"x": px, "y": py, "w": pw, "h": ph}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    repo = _isolated_repo(tmp_path, f"v106_e2e_dpi_{int(dpi_scale * 100)}")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    _patch_mock_capture(rt, monkeypatch, width=phys_w, height=phys_h)
    overlay = ScreenGuidanceOverlayWidget(rt)
    try:
        task = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Filtro Rápido?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        assert task.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True
        assert overlay.geometry() == QRect(0, 0, 1920, 1080)

        exp_rx, exp_ry = overlay._compute_circle_radii(94.0, 20.0, pulse=0.0)
        cx, cy, rx, ry, sw = overlay._compute_oval_geometry(overlay._annotations[0])
        assert cx == pytest.approx(640.0, abs=1.0)
        assert cy == pytest.approx(320.0, abs=1.0)
        assert rx == pytest.approx(exp_rx, abs=1.0)
        assert ry == pytest.approx(exp_ry, abs=1.0)
        assert 2.0 <= sw <= 2.4
    finally:
        overlay.close()
        rt.shutdown()


def test_v106_e2e_multimonitor_negative_left_and_positive_right_tight_geometry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])
    _patch_input_spies(monkeypatch)

    repo = _isolated_repo(tmp_path, "v106_e2e_multimonitor")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    _patch_mock_capture(rt, monkeypatch)
    overlay = ScreenGuidanceOverlayWidget(rt)
    try:
        exp_rx, exp_ry = overlay._compute_circle_radii(94.0, 20.0, pulse=0.0)

        # A) Secondary monitor LEFT (-1920..0) at 150% DPI -> logical 1280x720
        left_mon = {"left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False}
        _patch_window_context(
            monkeypatch,
            hwnd=9210,
            title="Monitor Izquierdo",
            rect={"x": -1860, "y": 40, "w": 1600, "h": 900},
            monitor_rect=left_mon,
            dpi_scale=1.5,
        )
        # Logical center (420, 240), size 94x20 -> physical (-1920 + 630, 360), size 141x30
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda *_a, **_kw: [
                {"name": "Facturación", "role": "Text", "rect": {"x": -1920 + 630 - 70, "y": 360 - 15, "w": 141, "h": 30}}
            ],
        )
        t_left = rt.orchestrator.run_mission(
            UserRequest(text="Señálame el texto Facturación", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        assert t_left.status == TaskStatus.SUCCEEDED
        assert overlay.geometry() == QRect(-1280, 0, 1280, 720)
        lcx, lcy, lrx, lry, _ = overlay._compute_oval_geometry(overlay._annotations[0])
        assert lcx == pytest.approx(420.0, abs=1.0)
        assert lcy == pytest.approx(240.0, abs=1.0)
        assert lrx == pytest.approx(exp_rx, abs=1.0)
        assert lry == pytest.approx(exp_ry, abs=1.0)

        # B) Secondary monitor RIGHT (+1920..3840) at 125% DPI -> logical 1536x864
        s_primary = _MockScreen(QRect(0, 0, 1920, 1080), 1.0, QRect(0, 0, 3456, 1080))
        s_right = _MockScreen(QRect(1920, 0, 1536, 864), 1.25, QRect(0, 0, 3456, 1080))
        right_mon = {"left": 1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False}
        _patch_window_context(
            monkeypatch,
            hwnd=9211,
            title="Monitor Derecho",
            rect={"x": 1980, "y": 40, "w": 1600, "h": 900},
            monitor_rect=right_mon,
            dpi_scale=1.25,
        )
        # Logical center (500, 300), size 94x20 -> physical (1920 + 625, 375), size 118x25
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda *_a, **_kw: [
                {"name": "Configuración", "role": "Button", "rect": {"x": 1920 + 625 - 59, "y": 375 - 12, "w": 118, "h": 25}}
            ],
        )
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s_primary, s_right]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s_primary))
            t_right = rt.orchestrator.run_mission(
                UserRequest(text="¿Dónde está el botón Configuración?", source="gui", mode=OperatingMode.COPILOT)
            )
            overlay.process_pending_events(now=2.0)
            assert t_right.status == TaskStatus.SUCCEEDED
            assert overlay.geometry() == QRect(1920, 0, 1536, 864)
            rcx, rcy, rrx, rry, _ = overlay._compute_oval_geometry(overlay._annotations[0])
            assert rcx == pytest.approx(500.0, abs=1.0)
            assert rcy == pytest.approx(300.0, abs=1.0)
            assert rrx == pytest.approx(exp_rx, abs=1.0)
            assert rry == pytest.approx(exp_ry, abs=1.0)
    finally:
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Unreliable / Oversized Container & Missing VLM Size -> 0 Marks Drawn,
#    Honest Spanish Clarification, Task Pill NEVER Claims Success
# ---------------------------------------------------------------------------


def test_v106_e2e_unreliable_oversized_or_missing_size_draws_zero_marks_and_asks_clarification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9301, title="Dashboard Completo", dpi_scale=1.0)

    repo = _isolated_repo(tmp_path, "v106_e2e_clarification")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    _patch_mock_capture(rt, monkeypatch, jpeg_bytes=_make_sample_jpeg((1920, 1080)))
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        overlay = win.guidance_overlay
        bar = win.skydive_bar

        # First draw a valid mark so we also prove unreliable fallback CLEARS prior marks
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda *_a, **_kw: [{"name": "Guardar", "role": "Button", "rect": {"x": 200, "y": 140, "w": 84, "h": 24}}],
        )
        rt.orchestrator.run_mission(UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT))
        overlay.process_pending_events(now=1.0)
        bar.process_pending_events(now=1.0)
        assert overlay.has_active_annotations is True

        # Case A: Oversized container (560x120 Pane) with NO inner leaf & empty OCR -> 0 marks, clarification, truthful pill
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda *_a, **_kw: [{"name": "Bloque Resumen", "role": "Pane", "rect": {"x": 100, "y": 200, "w": 560, "h": 120}}],
        )
        monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

        t_over = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el panel Bloque Resumen?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.0)
        bar.process_pending_events(now=2.0)

        assert overlay.has_active_annotations is False
        assert overlay.active_annotations_count == 0
        assert "no dibujé ninguna marca" in t_over.response_text.lower()
        assert "?" in t_over.response_text
        assert bar.task_pill_state == "uncertain"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Pide aclaración"
        assert not any(tok in bar.task_pill_text.lower() for tok in ("completado", "listo", "✓"))

        # Case B: Cloud VLM returns missing w_norm/h_norm -> 0 marks drawn (NO default giant circle!), clarification, truthful pill
        rt.config.offline_only = False
        rt.router.offline_only = False
        rt.screen_consent.grant()
        monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-v106-key" if k == "GEMINI_API_KEY" else "")
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            vis_mod._VISION_HTTP,
            "post",
            lambda *_a, **_kw: SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "outputs": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "found": True,
                                    "confidence": 0.94,
                                    "annotations": [
                                        {"kind": "circle", "x_norm": 420, "y_norm": 310, "label": "Icono sin tamaño"}
                                    ],
                                }
                            ),
                        }
                    ]
                },
            ),
        )

        t_vlm_missing = rt.orchestrator.run_mission(
            UserRequest(text="Señálame el icono sin tamaño", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.0)
        bar.process_pending_events(now=3.0)

        assert overlay.has_active_annotations is False
        assert overlay.active_annotations_count == 0
        assert "no dibujé ninguna marca" in t_vlm_missing.response_text.lower()
        assert "?" in t_vlm_missing.response_text
        assert bar.task_pill_state == "uncertain"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Pide aclaración"
        assert not any(tok in bar.task_pill_text.lower() for tok in ("completado", "listo", "✓"))

        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_persisted_screenshots(repo)
    finally:
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Preserves arrow/label/box, Clear Marks, Window-Change Auto-Clear,
#    Pause/STOP (0 capture after STOP), RAM-Only Screenshots, & <50ms Warm UIA Latency
# ---------------------------------------------------------------------------


def test_v106_e2e_preserves_shapes_clear_window_autoclear_pause_stop_privacy_and_latency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=9401,
        title="Documento.txt - Editor",
        rect={"x": 40, "y": 40, "w": 1280, "h": 820},
        monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        dpi_scale=1.0,
    )
    uia_controls = [
        {"name": "Guardar", "role": "Button", "rect": {"x": 210, "y": 110, "w": 86, "h": 24}},
        {"name": "Enviar", "role": "Button", "rect": {"x": 760, "y": 640, "w": 92, "h": 26}},
        {"name": "Archivo", "role": "MenuItem", "rect": {"x": 52, "y": 44, "w": 64, "h": 20}},
        {"name": "Buscar", "role": "Edit", "rect": {"x": 420, "y": 110, "w": 180, "h": 26}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    repo = _isolated_repo(tmp_path, "v106_e2e_preserved_contracts")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    capture_calls = _patch_mock_capture(rt, monkeypatch)

    probe_state: dict[str, Any] = {
        "foreground_hwnd": 9401,
        "foreground_title": "Documento.txt - Editor",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 40, "y": 40, "w": 1280, "h": 820},
    }
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        overlay = win.guidance_overlay
        bar = win.skydive_bar
        overlay._window_probe = lambda _hwnd: dict(probe_state)

        # Click-through preserved
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, idx: int) -> int:  # noqa: N802
                assert idx == GWL_EXSTYLE
                return 0

            def SetWindowLongPtrW(self, _hwnd: int, _idx: int, style: int) -> int:  # noqa: N802
                return style

        ex = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0x4444)
        assert ex is not None and (ex & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE

        # 1) Arrow, Label, and Box shapes preserved E2E
        t_arrow = rt.orchestrator.run_mission(
            UserRequest(text="Señálame con una flecha el botón Enviar", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        assert t_arrow.status == TaskStatus.SUCCEEDED
        assert overlay._annotations[0]["kind"] == "arrow"
        _render_overlay(overlay, 1920, 1080, dpr=1.0)

        t_label = rt.orchestrator.run_mission(
            UserRequest(text="Pon una etiqueta en el menú Archivo", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.0)
        assert t_label.status == TaskStatus.SUCCEEDED
        assert overlay._annotations[0]["kind"] == "label"
        _render_overlay(overlay, 1920, 1080, dpr=1.0)

        t_box = rt.orchestrator.run_mission(
            UserRequest(text="Marca con un recuadro el campo Buscar", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.0)
        bar.process_pending_events(now=3.0)
        assert t_box.status == TaskStatus.SUCCEEDED
        assert overlay._annotations[0]["kind"] == "box"
        _render_overlay(overlay, 1920, 1080, dpr=1.0)

        # 2) Clear marks via bar `✕ Marcas` chip AND via user text command
        assert bar.has_active_annotations is True
        assert bar.clear_marks_btn_rect.isEmpty() is False
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        overlay.process_pending_events(now=4.0)
        assert overlay.has_active_annotations is False

        # Re-draw and clear via text command
        rt.orchestrator.run_mission(UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT))
        overlay.process_pending_events(now=5.0)
        assert overlay.has_active_annotations is True
        rt.orchestrator.run_mission(UserRequest(text="Quita las marcas", source="gui", mode=OperatingMode.COPILOT))
        overlay.process_pending_events(now=6.0)
        assert overlay.has_active_annotations is False

        # 3) Window-change auto-clear
        rt.orchestrator.run_mission(UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT))
        overlay.process_pending_events(now=7.0)
        assert overlay.has_active_annotations is True
        probe_state["foreground_hwnd"] = 9999
        probe_state["foreground_title"] = "Otra Ventana"
        assert overlay.check_anchor_validity() == "window_changed"
        assert overlay.has_active_annotations is False

        # Restore anchor window for latency benchmark
        probe_state["foreground_hwnd"] = 9401
        probe_state["foreground_title"] = "Documento.txt - Editor"

        # 4) Fast < 50 ms warm UIA request-to-mark E2E latency
        latencies_ms: list[float] = []
        for idx in range(15):
            t0 = time.perf_counter()
            t_fast = rt.orchestrator.run_mission(
                UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
            )
            overlay.process_pending_events(now=10.0 + idx * 0.1)
            _render_overlay(overlay, 1920, 1080, dpr=1.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert t_fast.status == TaskStatus.SUCCEEDED
            assert overlay.has_active_annotations is True
            latencies_ms.append(elapsed_ms)

        p50 = statistics.median(latencies_ms)
        p95 = sorted(latencies_ms)[int(0.95 * (len(latencies_ms) - 1))]
        assert p50 < 50.0, f"Warm UIA request-to-mark p50={p50:.2f}ms >= 50ms"
        assert p95 < 50.0, f"Warm UIA request-to-mark p95={p95:.2f}ms >= 50ms"

        # 5) Pause auto-clears marks and blocks new guidance with 0 capture
        vis_mod.trigger_visual_pause()
        rt.event_bus.publish("agent.paused", {"paused": True, "reason": "user_pause"})
        overlay.process_pending_events(now=20.0)
        assert overlay.has_active_annotations is False
        guide_fn = rt.registry.get("guide_on_screen").handler
        res_paused = guide_fn({"action": "show", "goal": "¿Dónde está Guardar?"})
        assert res_paused["ok"] is False and res_paused["blocked"] is True and res_paused["capture_performed"] is False
        vis_mod.clear_visual_pause()
        rt.event_bus.publish("agent.paused", {"paused": False, "reason": "user_resume"})

        # 6) STOP auto-clears marks, revokes screen, and guarantees 0 capture after STOP
        rt.orchestrator.run_mission(UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT))
        overlay.process_pending_events(now=21.0)
        assert overlay.has_active_annotations is True

        captures_before_stop = len(capture_calls)
        vis_mod.trigger_visual_safety_stop()
        rt.orchestrator.stop_all()
        rt.screen_consent.revoke()
        rt.capture.screen_enabled = False
        rt.event_bus.publish("agent.safety_stop", {"source": "e2e_stop"})
        overlay.process_pending_events(now=22.0)
        assert overlay.has_active_annotations is False

        # Force empty UIA so any unguarded path would attempt screen capture
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        res_stopped = guide_fn({"action": "show", "goal": "¿Dónde está Guardar?"})
        assert res_stopped["ok"] is False and res_stopped["blocked"] is True
        assert res_stopped["marks_drawn"] == 0 and res_stopped["capture_performed"] is False
        assert len(capture_calls) == captures_before_stop

        # 7) Zero clicks/mutations & RAM-only screenshots (0 persisted in SQLite or disk)
        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_persisted_screenshots(repo)
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        win.close()
        rt.shutdown()
