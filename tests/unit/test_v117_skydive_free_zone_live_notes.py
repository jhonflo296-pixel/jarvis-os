"""Unit tests for NOVA v117 Skydive-grade floating screen text annotations."""

from __future__ import annotations

import io
import shutil
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools import visual_agent
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.note_placement import (
    choose_note_rect,
    is_region_flat,
    recent_detail_map,
    region_edge_density,
)

MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}
WINDOW = {"x": 0, "y": 0, "w": 1280, "h": 720}


def _make_scene_jpeg(*, busy_left: bool = True) -> bytes:
    pixels = np.full((360, 640), 240, dtype=np.uint8)
    if busy_left:
        pixels[::4, :300] = 20
    else:
        pixels[::4, 340:] = 20
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, "JPEG")
    return buf.getvalue()


def _make_flat_jpeg(value: int = 238) -> bytes:
    pixels = np.full((360, 640), value, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, "JPEG")
    return buf.getvalue()


def _render_image(view: ScreenGuidanceOverlayWidget, w: int = 1280, h: int = 720) -> QImage:
    view.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    try:
        view.render_annotations(painter, w, h, dpr=1.0, phase=0.4, draw_progress=1.0)
    finally:
        painter.end()
    return img


def _count_diff_pixels(img_a: QImage, img_b: QImage, rect: QRectF) -> int:
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img_a.width(), int(rect.right()) + 1)
    y1 = min(img_a.height(), int(rect.bottom()) + 1)
    diff = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            if img_a.pixel(x, y) != img_b.pixel(x, y):
                diff += 1
    return diff


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def overlay_session(app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda hwnd: [])
    view = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    view.resize(1280, 720)
    try:
        yield rt, view
    finally:
        view.close()
        rt.shutdown()


def test_recent_detail_map_accepts_4s_and_rejects_10s(overlay_session, monkeypatch: pytest.MonkeyPatch):
    rt, _view = overlay_session
    service = rt.perception.vision_service
    jpeg = _make_scene_jpeg(busy_left=True)

    monkeypatch.setattr(
        service,
        "get_latest_jpeg",
        lambda: (jpeg, {"ok": True, "timestamp": time.time() - 4.0, "monitor_index": 1, "window_title": "App"}),
    )
    assert recent_detail_map(rt, 1, "App") is not None

    monkeypatch.setattr(
        service,
        "get_latest_jpeg",
        lambda: (jpeg, {"ok": True, "timestamp": time.time() - 10.0, "monitor_index": 1, "window_title": "App"}),
    )
    assert recent_detail_map(rt, 1, "App") is None


def test_is_region_flat_and_bare_to_pill_auto_fallback(overlay_session, monkeypatch: pytest.MonkeyPatch):
    rt, view = overlay_session
    service = rt.perception.vision_service
    viewport = QRectF(0, 0, 1280, 720)
    jpeg = _make_scene_jpeg(busy_left=True)
    monkeypatch.setattr(
        service,
        "get_latest_jpeg",
        lambda: (jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}),
    )
    detail = recent_detail_map(rt, 1, "App")
    assert detail is not None

    flat_rect = QRectF(800, 180, 260, 60)
    busy_rect = QRectF(60, 180, 260, 60)
    assert is_region_flat(detail, flat_rect, viewport=viewport) is True
    assert is_region_flat(detail, busy_rect, viewport=viewport) is False
    assert is_region_flat(None, flat_rect, viewport=viewport) is False
    assert (region_edge_density(detail, busy_rect, viewport=viewport) or 0.0) > 10.0

    # 1) Bare request on flat right margin -> stays borderless bare text (transparent padding pixels)
    view.show_annotations(
        [{"shape": "note", "note_id": "flat_bare", "text": "Margen limpio", "surface": "bare", "anchor_side": "right"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        source_window_title="App",
        dpi_scale=1.0,
    )
    img_bare = _render_image(view)
    r_bare = view.last_note_rect
    assert view.last_note_surface == "bare"
    assert img_bare.pixelColor(int(r_bare.left() + 3), int(r_bare.center().y())).alpha() == 0

    # 2) Bare request forced over busy left region -> auto-upgrades to opaque pill!
    view.show_annotations(
        [{"shape": "note", "note_id": "busy_bare", "text": "Sobre UI", "surface": "bare", "anchor_side": "left"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        source_window_title="App",
        dpi_scale=1.0,
    )
    # Place over busy left area by feeding all-busy scene
    busy_all = np.full((360, 640), 240, dtype=np.uint8)
    busy_all[::3, :] = 10
    buf = io.BytesIO()
    Image.fromarray(busy_all).save(buf, "JPEG")
    monkeypatch.setattr(
        service,
        "get_latest_jpeg",
        lambda: (buf.getvalue(), {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}),
    )
    view.show_annotations(
        [{"shape": "note", "note_id": "busy_upgrade", "text": "Sobre panel", "surface": "bare"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        source_window_title="App",
        dpi_scale=1.0,
    )
    img_upg = _render_image(view)
    r_upg = view.last_note_rect
    assert view.last_note_surface == "pill"
    assert img_upg.pixelColor(int(r_upg.left() + 8), int(r_upg.center().y())).alpha() > 220


def test_anchor_side_preference_in_choose_note_rect():
    viewport = QRectF(0, 0, 1280, 720)
    avail = QRectF(14, 14, 1252, 692)
    r_left = choose_note_rect(viewport, avail, (220, 44), obstacles=[], occupied=[], anchor_side="left")
    r_right = choose_note_rect(viewport, avail, (220, 44), obstacles=[], occupied=[], anchor_side="right")
    r_center = choose_note_rect(viewport, avail, (220, 44), obstacles=[], occupied=[], anchor_side="center")
    assert r_left is not None and r_left.left() < 200
    assert r_right is not None and r_right.right() > 1080
    assert r_center is not None and abs(r_center.center().x() - 640.0) < 90.0


def test_no_eyebrow_headers_on_plain_notes_and_cyan_title_optional(overlay_session):
    _rt, view = overlay_session
    view.show_annotations(
        [
            {"shape": "note", "note_id": "n1", "text": "Nota simple uno", "placement": "clear_space"},
            {"shape": "note", "note_id": "n2", "text": "Nota simple dos", "placement": "clear_space"},
        ],
        monitor_index=1,
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    _render_image(view)
    r_plain = view.last_note_rect
    # Single-line plain notes have compact stadium height (no +18px "Paso 1" eyebrow bar)
    assert r_plain.height() <= 46.0
    assert view.last_note_surface == "pill"
    # Verify cyan title renders when explicitly requested
    view.show_annotations(
        [{"shape": "note", "note_id": "card1", "title": "Resumen", "text": "1 Primera linea", "placement": "clear_space"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    img_titled = _render_image(view)
    r_titled = view.last_note_rect
    assert r_titled.height() > r_plain.height() + 14.0
    cyan_hits = 0
    for y in range(int(r_titled.top()), int(r_titled.top() + 34)):
        for x in range(int(r_titled.left()), int(r_titled.right())):
            c = img_titled.pixelColor(x, y)
            if c.blue() > 200 and c.green() > 150 and c.red() < 120:
                cyan_hits += 1
    assert cyan_hits > 10

    # Explicit multi-step walkthroughs keep their step headers/badges
    view.show_walkthrough(
        [{"step_number": 1, "label": "Abre menú", "x": 300, "y": 240}],
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    _render_image(view)
    assert len(view.last_walkthrough_rects) == 1
    assert view.last_walkthrough_rects[0]["step_number"] == 1


def test_note_id_inplace_streaming_ring_external_dot_and_no_jump(overlay_session, monkeypatch: pytest.MonkeyPatch):
    rt, view = overlay_session
    service = rt.perception.vision_service
    detail_calls = []
    flat_jpeg = _make_flat_jpeg(240)

    def read_jpeg():
        detail_calls.append(True)
        return flat_jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}

    monkeypatch.setattr(service, "get_latest_jpeg", read_jpeg)

    # 1) Pre-stream hollow ring ○ (empty text + streaming=True)
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "note_id": "reply_1",
            "streaming": True,
            "keep_visible": True,
            "anchor_side": "left",
            "monitor_index": 1,
            "monitor_bounds": MONITOR,
            "source_window_title": "App",
            "annotations": [{"shape": "note", "note_id": "reply_1", "text": "", "streaming": True}],
        },
    )
    view.process_pending_events(now=1.0)
    img_ring = _render_image(view)
    r_ring = view.last_note_rect
    assert view.last_note_surface == "ring"
    assert view.last_note_display_text == "○"
    assert len(detail_calls) == 1
    # Center of hollow ring is transparent while ring stroke has dark alpha
    assert img_ring.pixelColor(int(r_ring.left() + 8), int(r_ring.center().y())).alpha() == 0

    # 2) Stream first tokens -> grows rightward from locked top-left, external ● dot outside right edge!
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "note_id": "reply_1",
            "streaming": True,
            "annotations": [{"shape": "note", "note_id": "reply_1", "text": "Hola", "streaming": True}],
        },
    )
    view.process_pending_events(now=1.2)
    img_s1 = _render_image(view)
    r_s1 = view.last_note_rect
    assert r_s1.left() == pytest.approx(r_ring.left(), abs=0.5)
    assert r_s1.top() == pytest.approx(r_ring.top(), abs=0.5)
    assert len(detail_calls) == 1  # No re-placement / no new detail map call!
    assert view.last_note_surface == "pill"
    # External dot sits outside right edge of stadium pill
    ext_zone = QRectF(r_s1.right() + 2, r_s1.top(), 24, r_s1.height())
    assert _count_diff_pixels(img_s1, QImage(img_s1.size(), QImage.Format.Format_ARGB32_Premultiplied), ext_zone) > 0
    dot_hits = 0
    for y in range(int(r_s1.top()), int(r_s1.bottom())):
        for x in range(int(r_s1.right() + 2), int(r_s1.right() + 24)):
            if img_s1.pixelColor(x, y).alpha() > 200 and img_s1.pixelColor(x, y).lightness() < 40:
                dot_hits += 1
    assert dot_hits >= 12

    # 3) Stream longer text -> keeps locked top-left anchor, expands right cleanly
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "note_id": "reply_1",
            "streaming": True,
            "annotations": [{"shape": "note", "note_id": "reply_1", "text": "Hola, ya veo tu pantalla perfectamente", "streaming": True}],
        },
    )
    view.process_pending_events(now=1.4)
    _render_image(view)
    r_s2 = view.last_note_rect
    assert r_s2.left() == pytest.approx(r_ring.left(), abs=0.5)
    assert r_s2.top() == pytest.approx(r_ring.top(), abs=0.5)
    assert r_s2.width() > r_s1.width()
    assert len(detail_calls) == 1

    # 4) Finalize streaming=False -> external ● hides with ZERO width or position jump!
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "note_id": "reply_1",
            "streaming": False,
            "annotations": [{"shape": "note", "note_id": "reply_1", "text": "Hola, ya veo tu pantalla perfectamente", "streaming": False}],
        },
    )
    view.process_pending_events(now=1.6)
    img_done = _render_image(view)
    r_done = view.last_note_rect
    assert r_done == r_s2
    assert "●" not in view.last_note_display_text
    done_ext_hits = 0
    for y in range(int(r_done.top()), int(r_done.bottom())):
        for x in range(int(r_done.right() + 2), int(r_done.right() + 24)):
            if img_done.pixelColor(x, y).alpha() > 0:
                done_ext_hits += 1
    assert done_ext_hits == 0


def test_local_luminance_resampling_after_free_zone_choice(overlay_session, monkeypatch: pytest.MonkeyPatch):
    rt, view = overlay_session
    seen_rects: list[QRectF | None] = []

    def rect_probe(rect):
        seen_rects.append(rect)
        if rect is None:
            return 240.0
        # Dark right half, bright left half
        return 25.0 if rect.center().x() > 640.0 else 235.0

    view.set_backdrop_luminance_probe(rect_probe)
    # Busy left -> note placed on right (dark backdrop -> white pill #FFFFFF!)
    jpeg_busy_left = _make_scene_jpeg(busy_left=True)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (jpeg_busy_left, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}),
    )
    view.show_annotations(
        [{"shape": "note", "note_id": "lum_test", "text": "Contraste local", "placement": "clear_space"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        source_window_title="App",
        dpi_scale=1.0,
    )
    img = _render_image(view)
    pos = view.last_note_rect
    assert pos.left() > 640.0
    assert any(r is not None and r == pos for r in seen_rects)
    # Because chosen rect is on dark right half, pill MUST be crisp pure white!
    assert img.pixelColor(int(pos.left() + 8), int(pos.center().y())).lightness() > 235


def test_dual_panel_top_left_anchor_lock_and_push_down(overlay_session):
    _rt, view = overlay_session
    view.upsert_floating_panel("en", "Hello", x=200, y=140, stack_order=0, streaming=True, monitor_bounds=MONITOR, dpi_scale=1.0)
    view.upsert_floating_panel("zh", "你好", x=200, y=140, stack_order=1, streaming=True, monitor_bounds=MONITOR, dpi_scale=1.0)
    _render_image(view)
    en_1 = view.last_panel_rects["en"]
    zh_1 = view.last_panel_rects["zh"]
    assert en_1.left() == pytest.approx(200.0, abs=0.5)
    assert en_1.top() == pytest.approx(140.0, abs=0.5)
    assert zh_1.left() == pytest.approx(en_1.left(), abs=0.5)
    assert zh_1.top() == pytest.approx(en_1.bottom() + view.PANEL_STACK_GAP_PX, abs=0.5)

    # Expand EN into multiple lines -> top-left stays pixel-locked, ZH pushes down cleanly with zero overlap!
    view.upsert_floating_panel(
        "en",
        "Line one of the live English transcript\nLine two continues smoothly\nLine three keeps going\nLine four expands downward",
        streaming=True,
    )
    _render_image(view)
    en_2 = view.last_panel_rects["en"]
    zh_2 = view.last_panel_rects["zh"]
    assert en_2.left() == pytest.approx(en_1.left(), abs=0.5)
    assert en_2.top() == pytest.approx(en_1.top(), abs=0.5)
    assert en_2.height() > en_1.height() + 30.0
    assert zh_2.left() == pytest.approx(en_2.left(), abs=0.5)
    assert zh_2.top() > zh_1.top() + 30.0
    assert zh_2.top() == pytest.approx(en_2.bottom() + view.PANEL_STACK_GAP_PX, abs=0.5)
    assert not en_2.intersects(zh_2)


def test_font_cap_64_and_vivid_custom_restyle_no_border(overlay_session):
    _rt, view = overlay_session
    assert view.PANEL_FONT_MAX == 64

    view.upsert_floating_panel(
        "sheet1",
        "Ventas completadas\nPablo · 28.235,78 €",
        x=120,
        y=120,
        bg_color="#36A3F7",
        text_color="#FDE047",
        font_size=90,  # clamps to 64
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    snap = view.floating_panels_snapshot()["sheet1"]
    assert snap["font_size"] == 64
    assert snap["bg_color"].lower() == "#36a3f7"
    assert snap["text_color"].lower() == "#fde047"

    img = _render_image(view)
    pr = view.last_panel_rects["sheet1"]
    sample = img.pixelColor(int(pr.left() + 10), int(pr.top() + 18))
    assert sample.blue() > 210 and sample.red() < 90
    # Zero forced dark border at left-most filled pixel
    assert sample.alpha() >= 245

    # Also works on auto_note via agent.guidance note_restyle
    view.show_annotations(
        [{"shape": "note", "note_id": "auto1", "text": "Hola grande", "placement": "clear_space"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    _render_image(view)
    r_before = view.last_note_rect
    view.restyle_annotations("auto1", bg_color="#36A3F7", text_color="#FDE047", font_size=48)
    img_auto = _render_image(view)
    r_after = view.last_note_rect
    assert r_after.height() > r_before.height() * 1.5
    c_auto = img_auto.pixelColor(int(r_after.left() + 12), int(r_after.center().y()))
    assert c_auto.blue() > 210 and c_auto.red() < 90


def test_fused_per_line_hugging_bubbles_geometry_and_pixels(overlay_session):
    _rt, view = overlay_session
    # Short line 1, much wider line 2 -> fused per-line bubbles step cleanly inward on line 1!
    view.upsert_floating_panel(
        "fused",
        "Hi\nMuch wider line",
        x=120,
        y=160,
        bg_color="#0A0A0C",
        text_color="#FFFFFF",
        font_size=14,
        surface="bubbles",
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    img = _render_image(view)
    pr = view.last_panel_rects["fused"]
    assert view._named_panels["fused"]["rendered_surface"] == "bubbles"
    # Near top-right (next to short "Hi" line), exterior MUST be transparent!
    assert img.pixelColor(int(pr.right() - 10), int(pr.top() + 12)).alpha() == 0
    # Near bottom-right (inside wide second line), bubble MUST be opaque near-black!
    bot_right_col = img.pixelColor(int(pr.right() - 14), int(pr.bottom() - 14))
    assert bot_right_col.alpha() > 220 and bot_right_col.lightness() < 30
    # Flat left rail holds both lines
    assert img.pixelColor(int(pr.left() + 8), int(pr.top() + 16)).alpha() > 220
    assert img.pixelColor(int(pr.left() + 8), int(pr.bottom() - 16)).alpha() > 220


def test_unified_restyle_resize_move_clear_targets_auto_notes_and_panels(overlay_session):
    rt, view = overlay_session
    view.show_annotations(
        [{"shape": "note", "note_id": "reply_live", "text": "Respuesta en pantalla", "placement": "clear_space"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    view.upsert_floating_panel("p1", "Panel uno", x=80, y=80, font_size=14, monitor_bounds=MONITOR, dpi_scale=1.0)
    _render_image(view)

    # panel_style with way_larger (+14) and vivid red hits BOTH panel AND auto_note!
    rt.event_bus.publish(
        "agent.floating_widget",
        {"action": "panel_style", "target": "all", "text_color": "rojo", "size_delta": "way_larger"},
    )
    view.process_pending_events(now=2.0)
    assert view.floating_panels_snapshot()["p1"]["font_size"] == 28
    assert view.floating_panels_snapshot()["p1"]["text_color"] == QColor("#f43f5e").name()
    ann = view._annotations[0]
    assert ann["font_size"] == 27  # 13 default + 14 way_larger
    assert ann["text_color"] == QColor("#f43f5e").name()

    # note_restyle via agent.guidance targets reply_live directly
    rt.event_bus.publish(
        "agent.guidance",
        {"action": "note_restyle", "note_id": "reply_live", "font_size": 52, "bg_color": "#0A0A0C"},
    )
    view.process_pending_events(now=2.2)
    assert view._annotations[0]["font_size"] == 52

    # panel_clear clears BOTH panels AND active auto_note notes!
    rt.event_bus.publish("agent.floating_widget", {"action": "panel_clear"})
    view.process_pending_events(now=2.5)
    assert view.floating_panels_snapshot() == {}
    assert view.active_annotations_count == 0
    assert not view.isVisible()


def test_panel_auto_place_and_cursor_timer_pill_fallback(overlay_session, monkeypatch: pytest.MonkeyPatch):
    rt, view = overlay_session
    jpeg = _make_scene_jpeg(busy_left=True)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}),
    )
    view._monitor_index = 1
    view._source_window_title = "App"
    view._monitor_bounds = MONITOR
    view._dpi_scale = 1.0
    view.upsert_floating_panel("auto_p", "Zona libre", auto_place=True, monitor_bounds=MONITOR, dpi_scale=1.0)
    _render_image(view)
    pr = view.last_panel_rects["auto_p"]
    # Busy left half -> auto-placed on quiet right half!
    assert pr.left() > 640.0

    # Cursor timer with force_pill renders solid borderless opaque pill
    view.start_cursor_timer(x=240, y=140, monitor_bounds=MONITOR, dpi_scale=1.0, now=1.0)
    view._cursor_timer["force_pill"] = True
    img_t = _render_image(view)
    tr = view.last_timer_rect
    assert img_t.pixelColor(int(tr.left() + 5), int(tr.center().y())).alpha() > 220
    assert img_t.pixelColor(int(tr.left() + 5), int(tr.center().y())).lightness() < 30


def test_omitted_monitor_index_preserves_or_defaults_to_primary_for_flat_detection(
    overlay_session,
    monkeypatch: pytest.MonkeyPatch,
):
    rt, view = overlay_session
    flat_jpeg = _make_flat_jpeg(238)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (flat_jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "App"}),
    )

    # 1) When monitor_index is omitted on initial auto_note, default to primary (1) so detail map loads.
    assert view._monitor_index is None
    view.show_annotations(
        [{"shape": "note", "note_id": "voice_1", "text": "Plano limpio", "surface": "bare"}],
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    assert view._monitor_index == 1
    _render_image(view)
    assert view.last_note_surface == "bare"

    # 2) When an existing monitor_index (2) is set, omitting monitor_index preserves 2 instead of clobbering to None.
    view._monitor_index = 2
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (flat_jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 2, "window_title": "App"}),
    )
    view.show_annotations(
        [{"shape": "note", "note_id": "voice_2", "text": "Monitor dos", "surface": "bare"}],
        monitor_bounds=MONITOR,
        dpi_scale=1.0,
    )
    assert view._monitor_index == 2
    _render_image(view)
    assert view.last_note_surface == "bare"
