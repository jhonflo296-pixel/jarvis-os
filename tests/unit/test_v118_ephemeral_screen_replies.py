"""Unit tests for NOVA v118 ephemeral live replies and duplicate card suppression."""

from __future__ import annotations

import math
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools import visual_agent
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget, _is_live_reply_note
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _render_frame(
    view: ScreenGuidanceOverlayWidget,
    *,
    now: float,
    w: int = 1280,
    h: int = 720,
) -> QImage:
    view.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    try:
        view.render_annotations(painter, w, h, dpr=1.0, phase=0.4, draw_progress=1.0, now=now)
    finally:
        painter.end()
    return img


def _mean_alpha(img: QImage) -> float:
    ptr = img.constBits()
    # Format_ARGB32_Premultiplied on little-endian: B, G, R, A byte order.
    raw = memoryview(ptr).cast("B")
    total_alpha = sum(raw[3::4])
    pixels = max(1, img.width() * img.height())
    return total_alpha / float(pixels)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.fixture
def runtime_ctx(app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    shutil.copytree(Path(__file__).resolve().parents[2] / "configs", tmp_path / "configs")
    rt = build_runtime(tmp_path, offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda hwnd: [])
    try:
        yield rt
    finally:
        rt.shutdown()


def test_guidance_overlay_active_flag_lifecycle(runtime_ctx):
    rt = runtime_ctx
    assert not getattr(rt, "_guidance_overlay_active", False)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    assert rt._guidance_overlay_active is True
    overlay.close()
    assert rt._guidance_overlay_active is False


def test_is_live_reply_note_helper():
    assert _is_live_reply_note({"is_live_reply": True}) is True
    assert _is_live_reply_note({"localization_source": "skydive_live_reply"}) is True
    assert _is_live_reply_note({"note_id": "skydive_reply_123"}) is True
    assert _is_live_reply_note({"note_id": "manual_pin_1", "keep_visible": True}) is False
    assert _is_live_reply_note({"note_id": "handoff_1", "localization_source": "direct_screen_note"}) is False


def test_three_consecutive_live_replies_leave_only_one_note(runtime_ctx):
    rt = runtime_ctx
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    overlay.resize(1280, 720)
    try:
        for idx in (1, 2, 3):
            overlay.show_annotations(
                [{"shape": "note", "note_id": f"skydive_reply_{idx}", "text": f"Respuesta {idx}"}],
                ttl_seconds=6.0,
                localization_source="skydive_live_reply",
                is_live_reply=True,
                replace_live_replies=True,
                now=10.0 + idx,
            )
            assert overlay.active_annotations_count == 1
            assert overlay._annotations[0]["note_id"] == f"skydive_reply_{idx}"
            assert overlay._annotations[0]["text"] == f"Respuesta {idx}"
    finally:
        overlay.close()


def test_streaming_to_final_inplace_ttl_fade_and_ttl_expired_clears_marcas(runtime_ctx, monkeypatch: pytest.MonkeyPatch):
    rt = runtime_ctx
    clear_events: list[dict] = []
    sub_id = rt.event_bus.subscribe(
        "agent.guidance",
        lambda _t, p: clear_events.append(dict(p)) if p.get("action") == "clear" else None,
    )
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    overlay.resize(1280, 720)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=False, suppress_live_stream_card=True)
    try:
        # 1. Initial show event sets Marcas active on bar & creates streaming note on overlay.
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "show", "status": "Escuchando", "text": "", "user_initiated": True},
        )
        bar.process_pending_events(now=100.0)
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "note_id": "skydive_reply_42",
                "localization_source": "skydive_live_reply",
                "is_live_reply": True,
                "replace_live_replies": True,
                "streaming": True,
                "keep_visible": False,
                "ttl_seconds": 6.0,
                "annotations": [
                    {
                        "shape": "note",
                        "note_id": "skydive_reply_42",
                        "text": "Son las",
                        "streaming": True,
                        "keep_visible": False,
                    }
                ],
            },
        )
        overlay.process_pending_events(now=100.0)
        bar.process_pending_events(now=100.0)

        assert overlay.active_annotations_count == 1
        assert bar.active_annotations_count == 1
        assert not bar.clear_marks_btn_rect.isEmpty()
        first_note = overlay._annotations[0]
        first_rect = first_note["layout_rect"]
        assert first_note["ttl_seconds"] == pytest.approx(6.0)
        # Streaming headroom keeps note alive >= 15s while streaming.
        assert math.isfinite(first_note["expires_at"])
        assert first_note["expires_at"] >= 115.0

        # 2. Same note_id transitions keep_visible=True -> False and streaming=True -> False cleanly.
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "skydive_reply_42",
                    "text": "Son las diez",
                    "streaming": True,
                    "keep_visible": True,
                }
            ],
            ttl_seconds=6.0,
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            now=101.0,
        )
        assert overlay._annotations[0]["expires_at"] == math.inf

        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "skydive_reply_42",
                    "text": "Son las diez y media.",
                    "streaming": False,
                    "keep_visible": False,
                }
            ],
            ttl_seconds=6.0,
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            now=102.0,
        )
        assert overlay.active_annotations_count == 1
        final_note = overlay._annotations[0]
        # In-place update does not jump top-left anchor.
        assert final_note["layout_rect"].topLeft() == first_rect.topLeft()
        # Exact TTL (NOT max with streaming headroom or infinity).
        assert final_note["keep_visible"] is False
        assert final_note["streaming"] is False
        assert math.isfinite(final_note["expires_at"])
        assert final_note["expires_at"] == pytest.approx(108.0)

        # 3. Fade-out in the last 0.6s lowers rendered alpha smoothly.
        full_img = _render_frame(overlay, now=107.0)
        mid_fade_img = _render_frame(overlay, now=107.7)
        end_fade_img = _render_frame(overlay, now=107.98)
        full_alpha = _mean_alpha(full_img)
        mid_alpha = _mean_alpha(mid_fade_img)
        end_alpha = _mean_alpha(end_fade_img)
        assert full_alpha > 0.0
        assert mid_alpha < full_alpha * 0.75
        assert end_alpha < mid_alpha

        # 4. Tick past TTL removes note, hides overlay, emits ttl_expired clear, and removes Marcas chip.
        monkeypatch.setattr("jarvis.ui.guidance_overlay.time.monotonic", lambda: 108.1)
        overlay._tick()
        assert overlay.active_annotations_count == 0
        assert not overlay.isVisible()
        assert overlay.last_clear_reason == "ttl_expired"
        assert any(ev.get("reason") == "ttl_expired" and ev.get("source") == "guidance_overlay" for ev in clear_events)

        # Anti-recursion: processing its own clear event leaves state clean with zero extra clears.
        count_before = len(clear_events)
        overlay.process_pending_events(now=108.1)
        assert len(clear_events) == count_before

        bar.process_pending_events(now=108.1)
        assert bar.active_annotations_count == 0
        assert bar.clear_marks_btn_rect.isEmpty()
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bar.close()
        overlay.close()


def test_manual_pinned_notes_survive_live_reply_replacement_and_ttl_expiry(runtime_ctx):
    rt = runtime_ctx
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 240.0, window_probe=lambda _: {})
    overlay.resize(1280, 720)
    try:
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "manual_pin_1",
                    "text": "Recordatorio fijo",
                    "keep_visible": True,
                }
            ],
            now=50.0,
        )
        overlay.show_annotations(
            [{"shape": "note", "note_id": "skydive_reply_1", "text": "Primera"}],
            ttl_seconds=5.5,
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            now=51.0,
        )
        overlay.show_annotations(
            [{"shape": "note", "note_id": "skydive_reply_2", "text": "Segunda"}],
            ttl_seconds=5.5,
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            now=52.0,
        )
        ids = [a["note_id"] for a in overlay._annotations]
        assert ids == ["manual_pin_1", "skydive_reply_2"]

        # Clearing live reply notes (new query) preserves manual pin.
        removed = overlay.clear_live_reply_notes(reason="new_query")
        assert removed == 1
        assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_1"]

        # Add another live reply and let its TTL expire.
        overlay.show_annotations(
            [{"shape": "note", "note_id": "skydive_reply_3", "text": "Tercera"}],
            ttl_seconds=5.5,
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            now=53.0,
        )
        assert overlay.active_annotations_count == 2
        overlay.prune_expired(now=60.0)
        assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_1"]
        assert overlay._annotations[0]["expires_at"] == math.inf
    finally:
        overlay.close()


def test_skydive_bar_suppresses_card_and_closes_open_card_preserving_history(runtime_ctx):
    rt = runtime_ctx
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=False, suppress_live_stream_card=True)
    try:
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "show", "status": "Escuchando", "text": "", "user_initiated": True},
        )
        bar.process_pending_events(now=1.0)

        # Open a card explicitly first (e.g., error card).
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Tarjeta previa", "show_card": True, "streaming": False},
        )
        bar.process_pending_events(now=2.0)
        assert bar.reply_card_visible is True

        # 1. suppress_card=True closes previously open card and records history.
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta suprimida", "show_card": True, "suppress_card": True, "streaming": False},
        )
        bar.process_pending_events(now=3.0)
        assert bar.reply_card_visible is False
        assert bar.last_reply_text == "Respuesta suprimida"
        assert "Respuesta suprimida" in bar.reply_history

        # Re-open card to test mirrored_to_overlay=True.
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Tarjeta previa 2", "show_card": True, "streaming": False},
        )
        bar.process_pending_events(now=4.0)
        assert bar.reply_card_visible is True

        # 2. mirrored_to_overlay=True closes card and preserves history.
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "En pantalla", "mirrored_to_overlay": True, "live_stream": True, "streaming": True},
        )
        bar.process_pending_events(now=5.0)
        assert bar.reply_card_visible is False
        assert bar.live_state == "writing"
        assert bar.last_reply_text == "En pantalla"

        # 3. suppress_live_stream_card=True suppresses live_stream even without explicit flag.
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Streaming en vivo", "live_stream": True, "streaming": False},
        )
        bar.process_pending_events(now=6.0)
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"
        assert bar.last_reply_text == "Streaming en vivo"
    finally:
        bar.close()


def test_desktop_typed_fallback_publishes_ephemeral_overlay_note_and_suppresses_card(runtime_ctx):
    from jarvis.ui.desktop import JarvisMainWindow

    rt = runtime_ctx
    guidance_events: list[dict] = []
    bar_events: list[dict] = []
    sub_g = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
    sub_b = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
    win = JarvisMainWindow(rt)
    try:
        assert win.skydive_bar.suppress_live_stream_card is True
        task = SimpleNamespace(
            task_id="t_v118",
            source="skydive_bar",
            user_text="¿Ya quedó lista mi tarea?",
            response_text="Tu tarea quedó lista en modo silencioso.",
            status=SimpleNamespace(value="succeeded"),
            plan=None,
            steps=[],
            evidence=[],
        )
        rt.live_voice = None
        win._apply_chat_task_result(task)

        assert len(guidance_events) == 1
        g = guidance_events[0]
        assert g["action"] == "show"
        assert g["localization_source"] == "skydive_live_reply"
        assert g["is_live_reply"] is True
        assert g["keep_visible"] is False
        assert g["replace_live_replies"] is True
        assert str(g["note_id"]).startswith("skydive_reply_typed_")
        assert 5.5 <= g["ttl_seconds"] <= 12.0
        assert g["annotations"][0]["shape"] == "note"
        assert g["annotations"][0]["text"] == "Tu tarea quedó lista en modo silencioso."

        assert len(bar_events) == 1
        b = bar_events[0]
        assert b["action"] == "text"
        assert b["show_card"] is False
        assert b["suppress_card"] is True

        # Submitting a new query via skydive_bar clears live reply notes but preserves manual pinned notes.
        win.guidance_overlay.show_annotations(
            [{"shape": "note", "note_id": "manual_pin_keep", "text": "Fijo", "keep_visible": True}],
            now=200.0,
        )
        win.guidance_overlay.show_annotations(
            [{"shape": "note", "note_id": "skydive_reply_prev", "text": "Anterior"}],
            localization_source="skydive_live_reply",
            is_live_reply=True,
            replace_live_replies=True,
            ttl_seconds=6.0,
            now=201.0,
        )
        assert [a["note_id"] for a in win.guidance_overlay._annotations] == ["manual_pin_keep", "skydive_reply_prev"]
        submitted: list[str] = []
        rt.live_voice = SimpleNamespace(submit_text_command=lambda txt: (submitted.append(txt), {"ok": True})[1])
        win._submit_skydive_bar_text("¿Qué hora es?")
        assert submitted == ["¿Qué hora es?"]
        assert [a["note_id"] for a in win.guidance_overlay._annotations] == ["manual_pin_keep"]
    finally:
        rt.event_bus.unsubscribe(sub_g)
        rt.event_bus.unsubscribe(sub_b)
        win.close_cleanly()
