"""End-to-end integration tests for NOVA v117 screen notes (voice -> placement -> overlay)."""

from __future__ import annotations

import io
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools import visual_agent
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.note_placement import is_region_flat, recent_detail_map
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _make_jpeg(pixels: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, "JPEG")
    return buf.getvalue()


def _make_half_busy_jpeg(*, busy_left: bool = True, flat_val: int = 240) -> bytes:
    pixels = np.full((360, 640), flat_val, dtype=np.uint8)
    if busy_left:
        pixels[::3, :310] = 15
    else:
        pixels[::3, 330:] = 15
    return _make_jpeg(pixels)


def _make_flat_jpeg(val: int = 240) -> bytes:
    return _make_jpeg(np.full((360, 640), val, dtype=np.uint8))


def _make_all_busy_jpeg() -> bytes:
    pixels = np.full((360, 640), 240, dtype=np.uint8)
    pixels[::3, :] = 12
    return _make_jpeg(pixels)


def _render_image(view: ScreenGuidanceOverlayWidget, w: int = 1280, h: int = 720) -> QImage:
    view.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    try:
        view.render_annotations(painter, w, h, dpr=1.0, phase=0.35, draw_progress=1.0)
    finally:
        painter.end()
    return img


def _attach_capture_tripwire(rt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = getattr(rt, "capture", None)
    if cap is None:
        return

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("v117 screen notes must NEVER trigger new screen capture")

    for name in ("capture_screen", "capture_stream_jpeg", "capture_full_screen"):
        if hasattr(cap, name):
            monkeypatch.setattr(cap, name, _forbid)


def _opaque_pixel_count(img: QImage, rect: QRectF, *, min_alpha: int = 20) -> int:
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img.width(), int(rect.right()) + 1)
    y1 = min(img.height(), int(rect.bottom()) + 1)
    hits = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            if img.pixelColor(x, y).alpha() >= min_alpha:
                hits += 1
    return hits


@pytest.fixture
def e2e_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v117_e2e"), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    _attach_capture_tripwire(rt, monkeypatch)
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda hwnd: [])

    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Editor"},
    )
    overlay.resize(1280, 720)
    overlay._monitor_index = 1
    overlay._monitor_bounds = dict(MONITOR)
    overlay._source_window_title = "Editor"
    overlay._dpi_scale = 1.0

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        yield rt, bridge, overlay
    finally:
        bridge.stop()
        overlay.close()
        QApplication.processEvents()
        rt.shutdown()


def test_e2e_free_zone_reply_hollow_ring_inplace_stream_dot_hide_and_no_eyebrow(
    e2e_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay = e2e_env
    # Busy right half -> free-zone places hollow ring cleanly on quiet left side so text expands rightward
    flat_jpeg = _make_half_busy_jpeg(busy_left=False)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (
            flat_jpeg,
            {
                "ok": True,
                "timestamp": time.time(),
                "monitor_index": 1,
                "window_title": "Editor",
            },
        ),
    )

    import jarvis.ui.guidance_overlay as overlay_mod

    detail_map_calls = 0
    orig_detail_map = overlay_mod.recent_detail_map

    def _spy_detail_map(*args: Any, **kwargs: Any) -> Any:
        nonlocal detail_map_calls
        detail_map_calls += 1
        return orig_detail_map(*args, **kwargs)

    monkeypatch.setattr(overlay_mod, "recent_detail_map", _spy_detail_map)

    # 1) Pre-stream hollow ring `○` via real LiveVoiceBridge -> EventBus -> Overlay
    assert (
        bridge._publish_free_zone_screen_reply(
            "",
            streaming=True,
            allow_empty=True,
            keep_visible=True,
            live_stream=True,
        )
        is True
    )
    overlay.process_pending_events(now=1.0)
    img_ring = _render_image(overlay)
    r_ring = QRectF(overlay.last_note_rect)
    assert overlay.last_note_surface == "ring"
    assert overlay.last_note_display_text == "○"
    assert detail_map_calls == 1
    # Hollow center has alpha 0
    assert img_ring.pixelColor(int(r_ring.left() + 8), int(r_ring.center().y())).alpha() == 0

    # 2) Stream chunks via `_publish_skydive_bar_text(..., live_stream=True)` -> reuses note_id in place
    assert bridge._publish_skydive_bar_text("Veo tu", streaming=True, live_stream=True) is True
    overlay.process_pending_events(now=1.15)
    img_s1 = _render_image(overlay)
    r_s1 = QRectF(overlay.last_note_rect)
    assert r_s1.left() == pytest.approx(r_ring.left(), abs=0.5)
    assert r_s1.top() == pytest.approx(r_ring.top(), abs=0.5)
    assert detail_map_calls == 1  # Zero re-placement / zero extra detail map lookups
    assert overlay.last_note_surface == "pill"
    # No "Paso 1" eyebrow bar -> compact stadium pill height
    assert r_s1.height() <= 46.0
    assert "Paso" not in overlay.last_note_display_text
    # External solid `●` dot sits outside right edge while streaming=True
    ext_dot_rect = QRectF(r_s1.right() + 2, r_s1.top(), 24, r_s1.height())
    assert _opaque_pixel_count(img_s1, ext_dot_rect, min_alpha=180) >= 12

    # 3) Longer streaming chunk expands rightward from locked top-left
    assert (
        bridge._publish_skydive_bar_text("Veo tu editor abierto ahora mismo", streaming=True, live_stream=True)
        is True
    )
    overlay.process_pending_events(now=1.30)
    _render_image(overlay)
    r_s2 = QRectF(overlay.last_note_rect)
    assert r_s2.left() == pytest.approx(r_ring.left(), abs=0.5)
    assert r_s2.top() == pytest.approx(r_ring.top(), abs=0.5)
    assert r_s2.width() > r_s1.width()
    assert detail_map_calls == 1

    # 4) Finalize streaming=False -> external `●` hides with ZERO width/position jump
    assert (
        bridge._publish_skydive_bar_text("Veo tu editor abierto ahora mismo", streaming=False, live_stream=True)
        is True
    )
    overlay.process_pending_events(now=1.50)
    img_done = _render_image(overlay)
    r_done = QRectF(overlay.last_note_rect)
    assert r_done == r_s2
    assert "●" not in overlay.last_note_display_text
    ext_after = QRectF(r_done.right() + 2, r_done.top(), 24, r_done.height())
    assert _opaque_pixel_count(img_done, ext_after, min_alpha=1) == 0


def test_e2e_free_zone_avoids_obstacles_and_resamples_local_luminance(
    e2e_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay = e2e_env

    # Busy left half + UI control obstacle on top-right -> forces placement into quiet lower/mid-right
    jpeg_busy_left = _make_half_busy_jpeg(busy_left=True)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (
            jpeg_busy_left,
            {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "Editor"},
        ),
    )
    control_obstacle = {"x": 900, "y": 14, "w": 360, "h": 166}
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda _hwnd: [control_obstacle])

    # Local luminance probe: dark on right half (25), bright on left half (235)
    probed_rects: list[QRectF | None] = []

    def _local_probe(rect: QRectF | None = None) -> float:
        probed_rects.append(rect)
        if rect is None:
            return 235.0
        return 22.0 if rect.center().x() > 640.0 else 235.0

    overlay.set_backdrop_luminance_probe(_local_probe)

    assert (
        bridge._publish_free_zone_screen_reply(
            "Nota en zona oscura",
            streaming=False,
            live_stream=True,
        )
        is True
    )
    overlay.process_pending_events(now=1.0)
    img_dark = _render_image(overlay)
    r_dark = QRectF(overlay.last_note_rect)
    obs_qrect = QRectF(
        control_obstacle["x"],
        control_obstacle["y"],
        control_obstacle["w"],
        control_obstacle["h"],
    )
    assert r_dark.left() > 640.0
    assert not r_dark.intersects(obs_qrect)
    assert any(r is not None and r == r_dark for r in probed_rects)
    # Dark local backdrop -> crisp white pill (#FFFFFF)
    assert img_dark.pixelColor(int(r_dark.left() + 8), int(r_dark.center().y())).lightness() > 235

    # Now clear and flip busy side to right -> note placed on bright left half -> dark ink pill!
    assert bridge._publish_free_zone_screen_reply(clear=True) is True
    overlay.process_pending_events(now=1.2)
    jpeg_busy_right = _make_half_busy_jpeg(busy_left=False)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (
            jpeg_busy_right,
            {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "Editor"},
        ),
    )
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda _hwnd: [])

    assert (
        bridge._publish_free_zone_screen_reply(
            "Nota en zona clara",
            streaming=False,
            live_stream=True,
        )
        is True
    )
    overlay.process_pending_events(now=1.4)
    img_light = _render_image(overlay)
    r_light = QRectF(overlay.last_note_rect)
    assert r_light.right() < 640.0
    # Light local backdrop -> dark near-black pill
    assert img_light.pixelColor(int(r_light.left() + 8), int(r_light.center().y())).lightness() < 35


def test_e2e_multi_note_non_overlap_and_dual_panel_anchor_lock_push_down(e2e_env) -> None:
    rt, _bridge, overlay = e2e_env

    # 1) Multi-note non-overlap via agent.guidance
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "monitor_index": 1,
            "monitor_bounds": MONITOR,
            "dpi_scale": 1.0,
            "annotations": [
                {"shape": "note", "note_id": "n_a", "text": "Primera nota libre", "placement": "clear_space"},
                {"shape": "note", "note_id": "n_b", "text": "Segunda nota libre", "placement": "clear_space"},
                {"shape": "note", "note_id": "n_c", "text": "Tercera nota libre", "placement": "clear_space"},
            ],
        },
    )
    overlay.process_pending_events(now=1.0)
    _render_image(overlay)
    note_rects = [QRectF(a["layout_rect"]) for a in overlay._annotations if a.get("layout_rect") is not None]
    assert len(note_rects) == 3
    for i in range(len(note_rects)):
        for j in range(i + 1, len(note_rects)):
            assert not note_rects[i].intersects(note_rects[j])

    # 2) Dual-panel top-left anchor lock + dynamic push-down via agent.floating_widget
    rt.event_bus.publish(
        "agent.floating_widget",
        {
            "action": "panel_upsert",
            "panel_id": "en",
            "text": "Welcome live",
            "x": 180,
            "y": 140,
            "stack_order": 0,
            "streaming": True,
            "monitor_bounds": MONITOR,
            "dpi_scale": 1.0,
        },
    )
    rt.event_bus.publish(
        "agent.floating_widget",
        {
            "action": "panel_upsert",
            "panel_id": "zh",
            "text": "欢迎实时演示",
            "x": 180,
            "y": 140,
            "stack_order": 1,
            "streaming": True,
            "monitor_bounds": MONITOR,
            "dpi_scale": 1.0,
        },
    )
    overlay.process_pending_events(now=1.2)
    _render_image(overlay)
    en_1 = QRectF(overlay.last_panel_rects["en"])
    zh_1 = QRectF(overlay.last_panel_rects["zh"])
    assert en_1.left() == pytest.approx(180.0, abs=0.5)
    assert en_1.top() == pytest.approx(140.0, abs=0.5)
    assert zh_1.left() == pytest.approx(en_1.left(), abs=0.5)
    assert zh_1.top() == pytest.approx(en_1.bottom() + overlay.PANEL_STACK_GAP_PX, abs=0.5)
    assert not en_1.intersects(zh_1)

    # Expand top panel across 4 lines -> top-left stays locked, bottom panel pushes down cleanly
    rt.event_bus.publish(
        "agent.floating_widget",
        {
            "action": "panel_upsert",
            "panel_id": "en",
            "text": "Line 1 of transcript\nLine 2 grows down\nLine 3 keeps flowing\nLine 4 pushes bottom panel",
            "streaming": True,
        },
    )
    overlay.process_pending_events(now=1.4)
    _render_image(overlay)
    en_2 = QRectF(overlay.last_panel_rects["en"])
    zh_2 = QRectF(overlay.last_panel_rects["zh"])
    assert en_2.left() == pytest.approx(en_1.left(), abs=0.5)
    assert en_2.top() == pytest.approx(en_1.top(), abs=0.5)
    assert en_2.height() > en_1.height() + 30.0
    assert zh_2.top() == pytest.approx(en_2.bottom() + overlay.PANEL_STACK_GAP_PX, abs=0.5)
    assert not en_2.intersects(zh_2)


def test_e2e_unified_voice_restyle_resize_64pt_and_clear_on_both_auto_note_and_panels(
    e2e_env,
) -> None:
    rt, bridge, overlay = e2e_env

    # Activate BOTH an auto_note (via LiveVoiceBridge) AND a named floating panel
    assert (
        bridge._publish_free_zone_screen_reply(
            "Nota en vivo",
            streaming=False,
            live_stream=True,
        )
        is True
    )
    rt.event_bus.publish(
        "agent.floating_widget",
        {
            "action": "panel_upsert",
            "panel_id": "p_en",
            "text": "Live panel",
            "x": 120,
            "y": 120,
            "font_size": 14,
            "monitor_bounds": MONITOR,
            "dpi_scale": 1.0,
        },
    )
    overlay.process_pending_events(now=1.0)
    _render_image(overlay)
    assert overlay.active_annotations_count == 1
    assert "p_en" in overlay.floating_panels_snapshot()

    # 1) "ponlo en rojo" -> vivid red text on BOTH auto_note and _named_panels
    res_red = bridge.submit_text_command("ponlo en rojo")
    assert res_red["ok"] is True
    overlay.process_pending_events(now=1.2)
    expected_red = QColor("#f43f5e").name()
    assert overlay.floating_panels_snapshot()["p_en"]["text_color"] == expected_red
    assert overlay._annotations[0]["text_color"] == expected_red

    # 2) "fondo azul texto amarillo" -> blue bg + yellow text on BOTH, verified in rendered pixels
    res_by = bridge.submit_text_command("fondo azul texto amarillo")
    assert res_by["ok"] is True
    overlay.process_pending_events(now=1.4)
    img_by = _render_image(overlay)
    p_rect = overlay.last_panel_rects["p_en"]
    n_rect = overlay.last_note_rect
    p_col = img_by.pixelColor(int(p_rect.left() + 8), int(p_rect.center().y()))
    n_col = img_by.pixelColor(int(n_rect.left() + 8), int(n_rect.center().y()))
    assert p_col.blue() > p_col.red() + 80
    assert n_col.blue() > n_col.red() + 80

    # 3) Big resize "hazlo enorme" / "make it way bigger" up to 64pt cap on BOTH
    for phrase in ("hazlo enorme", "make it way bigger", "hazlo enorme", "make it way bigger"):
        res_big = bridge.submit_text_command(phrase)
        assert res_big["ok"] is True
        overlay.process_pending_events(now=1.6)
    assert overlay.floating_panels_snapshot()["p_en"]["font_size"] == 64
    assert overlay._annotations[0]["font_size"] == 64

    # 4) Clear phrases clear BOTH auto_note and _named_panels and hide overlay
    for idx, phrase in enumerate(("quítalo", "get rid of that", "borra las anotaciones")):
        if idx > 0:
            assert (
                bridge._publish_free_zone_screen_reply(
                    f"Nota {idx}",
                    streaming=False,
                    live_stream=True,
                )
                is True
            )
            rt.event_bus.publish(
                "agent.floating_widget",
                {
                    "action": "panel_upsert",
                    "panel_id": f"p_{idx}",
                    "text": f"Panel {idx}",
                    "x": 120,
                    "y": 120,
                    "monitor_bounds": MONITOR,
                    "dpi_scale": 1.0,
                },
            )
            overlay.process_pending_events(now=2.0 + idx)
            assert overlay.active_annotations_count == 1
            assert len(overlay.floating_panels_snapshot()) == 1

        res_clr = bridge.submit_text_command(phrase)
        assert res_clr["ok"] is True
        overlay.process_pending_events(now=2.5 + idx)
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.active_annotations_count == 0
        assert overlay.isVisible() is False


def test_e2e_bare_borderless_upgrades_to_opaque_pill_when_edge_density_spikes(
    e2e_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay = e2e_env
    viewport = QRectF(0, 0, 1280, 720)

    # 1) Flat scene -> is_region_flat is True -> bare stays borderless (transparent padding)
    flat_jpeg = _make_flat_jpeg(238)
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (flat_jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "Editor"}),
    )
    assert (
        bridge._publish_free_zone_screen_reply(
            "Texto sin fondo",
            streaming=False,
            live_stream=True,
        )
        is True
    )
    note_id = bridge._active_screen_reply_note_id
    assert note_id is not None
    assert bridge.handle_screen_widget_command({"action": "note_restyle", "note_id": note_id, "surface": "bare"})[
        "ok"
    ]
    overlay.process_pending_events(now=1.0)
    img_bare = _render_image(overlay)
    r_bare = QRectF(overlay.last_note_rect)
    detail_flat = recent_detail_map(rt, 1, "Editor")
    assert is_region_flat(detail_flat, r_bare, viewport=viewport) is True
    assert overlay.last_note_surface == "bare"
    assert img_bare.pixelColor(int(r_bare.left() + 3), int(r_bare.center().y())).alpha() == 0

    # 2) Edge density spikes across the screen -> is_region_flat is False -> auto-upgrades to opaque pill
    busy_jpeg = _make_all_busy_jpeg()
    monkeypatch.setattr(
        rt.perception.vision_service,
        "get_latest_jpeg",
        lambda: (busy_jpeg, {"ok": True, "timestamp": time.time(), "monitor_index": 1, "window_title": "Editor"}),
    )
    detail_busy = recent_detail_map(rt, 1, "Editor")
    assert is_region_flat(detail_busy, r_bare, viewport=viewport) is False

    # Re-render with updated busy scene (re-show bare note) -> auto-upgrades to opaque pill!
    overlay.show_annotations(
        [{"shape": "note", "note_id": "busy_bare_e2e", "text": "Texto protegido", "surface": "bare"}],
        monitor_index=1,
        monitor_bounds=MONITOR,
        source_window_title="Editor",
        dpi_scale=1.0,
    )
    img_upg = _render_image(overlay)
    r_upg = QRectF(overlay.last_note_rect)
    assert overlay.last_note_surface == "pill"
    assert img_upg.pixelColor(int(r_upg.left() + 8), int(r_upg.center().y())).alpha() > 220


def test_e2e_hover_to_peek_and_stop_pause_dismiss_persistence(e2e_env) -> None:
    rt, bridge, overlay = e2e_env

    assert (
        bridge._publish_free_zone_screen_reply(
            "Hover para ver debajo",
            streaming=False,
            live_stream=True,
        )
        is True
    )
    overlay.process_pending_events(now=1.0)
    img_visible = _render_image(overlay)
    r_note = QRectF(overlay.last_note_rect)
    assert _opaque_pixel_count(img_visible, r_note, min_alpha=180) > 100

    # 1) Hover over note -> v159 Skydive persistence: overlay stays visible and steady under mouse pointer
    overlay.update_cursor_interaction(r_note.center().x(), r_note.center().y(), left_down=False, now=1.1)
    assert overlay._annotations[0]["reveal_underneath"] is False
    img_hover = _render_image(overlay)
    assert _opaque_pixel_count(img_hover, r_note, min_alpha=180) > 100

    # Move pointer away -> note remains rock-steady
    away_x = 10.0 if r_note.left() > 40.0 else 1270.0
    overlay.update_cursor_interaction(away_x, 10.0, left_down=False, now=1.2)
    assert overlay._annotations[0]["reveal_underneath"] is False
    img_back = _render_image(overlay)
    assert _opaque_pixel_count(img_back, r_note, min_alpha=180) > 100

    # 2) Dismiss / Pause / STOP persistence -> zero emission, zero wake, zero frame capture
    guidance_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))

    # Clear active note, then Dismiss -> late replies must NOT emit or wake overlay
    overlay.clear_guidance(reason="test_pre_dismiss")
    assert overlay.isVisible() is False
    bridge.on_bar_dismissed(stopped=False)
    overlay.process_pending_events(now=1.5)
    guidance_events.clear()
    assert bridge._publish_free_zone_screen_reply("No despertar", streaming=True) is False
    assert bridge._publish_skydive_bar_text("No despertar", streaming=False, live_stream=True) is False
    overlay.process_pending_events(now=1.6)
    assert guidance_events == []
    assert overlay.isVisible() is False

    # Restore then Pause
    bridge.on_bar_shown()
    bridge.pause_session(source="ui")
    overlay.process_pending_events(now=1.8)
    guidance_events.clear()
    assert bridge._publish_free_zone_screen_reply("En pausa", streaming=True) is False
    assert bridge._publish_skydive_bar_text("En pausa", streaming=False, live_stream=True) is False
    overlay.process_pending_events(now=1.9)
    assert guidance_events == []
    assert overlay.isVisible() is False

    # Resume then STOP
    bridge.resume_session(source="ui")
    bridge.stop_session(reason="e2e_stop", source="ui")
    overlay.process_pending_events(now=2.1)
    guidance_events.clear()
    assert bridge._publish_free_zone_screen_reply("Detenido", streaming=True) is False
    assert bridge._publish_skydive_bar_text("Detenido", streaming=False, live_stream=True) is False
    overlay.process_pending_events(now=2.2)
    assert guidance_events == []
    assert overlay.isVisible() is False
