"""End-to-end integration tests for NOVA v118: no bar card duplication, max 1 live reply, auto-expiry, and pinned note coexistence."""

from __future__ import annotations

import math
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.tools import visual_agent
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge, compute_live_reply_ttl_seconds

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _attach_capture_tripwire(rt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = getattr(rt, "capture", None)
    if cap is None:
        return

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("v118 screen replies must NEVER trigger new screen capture")

    for name in ("capture_screen", "capture_stream_jpeg", "capture_full_screen"):
        if hasattr(cap, name):
            monkeypatch.setattr(cap, name, _forbid)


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
        view.render_annotations(painter, w, h, dpr=1.0, phase=0.35, draw_progress=1.0, now=now)
    finally:
        painter.end()
    return img


def _mean_alpha(img: QImage) -> float:
    raw = memoryview(img.constBits()).cast("B")
    total_alpha = sum(raw[3::4])
    pixels = max(1, img.width() * img.height())
    return total_alpha / float(pixels)


@pytest.fixture
def e2e_v118_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v118_e2e"), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    _attach_capture_tripwire(rt, monkeypatch)
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda _hwnd: [])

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

    bar = SkydiveFloatingBarWidget(rt, minimal_dock=False, suppress_live_stream_card=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")

    rt.event_bus.publish(
        "agent.skydive_bar",
        {"action": "show", "status": "Escuchando", "text": "", "user_initiated": True},
    )
    bar.process_pending_events(now=100.0)
    try:
        yield rt, bridge, overlay, bar
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        QApplication.processEvents()
        rt.shutdown()


def test_e2e_v118_three_queries_no_bar_dup_auto_expire_fade_and_chip_clear(
    e2e_v118_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar = e2e_v118_env
    assert rt._guidance_overlay_active is True

    clear_events: list[dict[str, Any]] = []
    sub_id = rt.event_bus.subscribe(
        "agent.guidance",
        lambda _t, p: clear_events.append(dict(p)) if p.get("action") == "clear" else None,
    )
    try:
        # ── Query 1 (`skydive_reply_1`, streaming -> final) ──────────────────
        bridge.submit_text_command("¿Qué hora es?")
        overlay.process_pending_events(now=100.0)
        bar.process_pending_events(now=100.0)

        assert bridge._publish_skydive_bar_text("Son las diez", streaming=True, live_stream=True) is True
        overlay.process_pending_events(now=100.5)
        bar.process_pending_events(now=100.5)

        assert overlay.active_annotations_count == 1
        assert overlay._annotations[0]["note_id"] == "skydive_reply_1"
        assert bar.reply_card_visible is False
        assert bar.active_annotations_count == 1
        assert not bar.clear_marks_btn_rect.isEmpty()

        q1_final = "Son las diez y media."
        assert bridge._publish_skydive_bar_text(q1_final, streaming=False, live_stream=True) is True
        overlay.process_pending_events(now=101.0)
        bar.process_pending_events(now=101.0)

        assert overlay.active_annotations_count == 1
        assert overlay._annotations[0]["note_id"] == "skydive_reply_1"
        assert overlay._annotations[0]["text"] == q1_final
        assert bar.reply_card_visible is False
        assert bar.last_reply_text == q1_final
        assert q1_final in bar.reply_history

        # ── Query 2 (`skydive_reply_2`): Note 1 disappears, ONLY Note 2 active ──
        bridge.submit_text_command("¿Y el clima?")
        overlay.process_pending_events(now=102.0)
        bar.process_pending_events(now=102.0)
        assert overlay.active_annotations_count == 0

        q2_final = "Despejado y veinte grados."
        assert bridge._publish_skydive_bar_text(q2_final, streaming=False, live_stream=True) is True
        overlay.process_pending_events(now=102.5)
        bar.process_pending_events(now=102.5)

        assert overlay.active_annotations_count == 1
        assert [a["note_id"] for a in overlay._annotations] == ["skydive_reply_2"]
        assert overlay._annotations[0]["text"] == q2_final
        assert bar.reply_card_visible is False
        assert q2_final in bar.reply_history

        # ── Query 3 (`skydive_reply_3`): Note 2 disappears, ONLY Note 3 active ──
        bridge.submit_text_command("Dame un resumen breve.")
        overlay.process_pending_events(now=103.0)
        bar.process_pending_events(now=103.0)
        assert overlay.active_annotations_count == 0

        q3_final = "Todo listo en tu editor sin errores pendientes."
        expected_ttl = compute_live_reply_ttl_seconds(q3_final)
        t_final = 104.0
        assert bridge._publish_skydive_bar_text(q3_final, streaming=False, live_stream=True) is True
        overlay.process_pending_events(now=t_final)
        bar.process_pending_events(now=t_final)

        assert overlay.active_annotations_count == 1
        note3 = overlay._annotations[0]
        assert note3["note_id"] == "skydive_reply_3"
        assert note3["text"] == q3_final
        assert note3["keep_visible"] is False
        assert note3["ttl_seconds"] == pytest.approx(expected_ttl)
        assert note3["expires_at"] == pytest.approx(t_final + expected_ttl)
        assert bar.reply_card_visible is False
        assert q3_final in bar.reply_history
        assert bar.active_annotations_count == 1
        assert not bar.clear_marks_btn_rect.isEmpty()

        # ── Auto-expiry + fade-out in last 0.6s + chip clear (`ttl_expired`) ──
        expires_at = t_final + expected_ttl
        full_alpha = _mean_alpha(_render_frame(overlay, now=expires_at - 1.0))
        mid_fade_alpha = _mean_alpha(_render_frame(overlay, now=expires_at - 0.3))
        end_fade_alpha = _mean_alpha(_render_frame(overlay, now=expires_at - 0.03))
        assert full_alpha > 0.0
        assert mid_fade_alpha < full_alpha * 0.75
        assert end_fade_alpha < mid_fade_alpha

        clear_events.clear()
        monkeypatch.setattr("jarvis.ui.guidance_overlay.time.monotonic", lambda: expires_at + 0.1)
        overlay._tick()

        assert overlay.active_annotations_count == 0
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "ttl_expired"
        assert any(ev.get("reason") == "ttl_expired" for ev in clear_events)

        overlay.process_pending_events(now=expires_at + 0.1)
        bar.process_pending_events(now=expires_at + 0.1)
        assert bar.active_annotations_count == 0
        assert bar.clear_marks_btn_rect.isEmpty()
    finally:
        rt.event_bus.unsubscribe(sub_id)


def test_e2e_v118_manual_pinned_note_coexists_across_queries_and_ttl_expiry(
    e2e_v118_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar = e2e_v118_env

    # Place an explicit manual/pinned note (keep_visible=True, non-skydive_reply_).
    rt.event_bus.publish(
        "agent.guidance",
        {
            "action": "show",
            "monitor_index": 1,
            "monitor_bounds": MONITOR,
            "dpi_scale": 1.0,
            "keep_visible": True,
            "annotations": [
                {
                    "shape": "note",
                    "note_id": "manual_pin_e2e",
                    "text": "Recordatorio fijado por el usuario",
                    "keep_visible": True,
                }
            ],
        },
    )
    overlay.process_pending_events(now=200.0)
    bar.process_pending_events(now=200.0)
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e"]
    assert overlay._annotations[0]["expires_at"] == math.inf

    # Query 1 -> manual pin stays, skydive_reply_1 added, no duplicate bar card.
    bridge.submit_text_command("Primera consulta")
    overlay.process_pending_events(now=201.0)
    bar.process_pending_events(now=201.0)
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e"]

    assert bridge._publish_skydive_bar_text("Respuesta uno.", streaming=False, live_stream=True) is True
    overlay.process_pending_events(now=201.5)
    bar.process_pending_events(now=201.5)
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e", "skydive_reply_1"]
    assert bar.reply_card_visible is False

    # Query 2 -> skydive_reply_1 replaced by skydive_reply_2; manual pin untouched.
    bridge.submit_text_command("Segunda consulta")
    overlay.process_pending_events(now=202.0)
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e"]

    q2_text = "Respuesta dos."
    t_q2 = 202.5
    assert bridge._publish_skydive_bar_text(q2_text, streaming=False, live_stream=True) is True
    overlay.process_pending_events(now=t_q2)
    bar.process_pending_events(now=t_q2)
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e", "skydive_reply_2"]
    assert bar.reply_card_visible is False

    # After TTL elapses, skydive_reply_2 expires automatically while manual_pin_e2e survives!
    ttl_q2 = compute_live_reply_ttl_seconds(q2_text)
    monkeypatch.setattr("jarvis.ui.guidance_overlay.time.monotonic", lambda: t_q2 + ttl_q2 + 1.0)
    overlay._tick()
    assert [a["note_id"] for a in overlay._annotations] == ["manual_pin_e2e"]
    assert overlay._annotations[0]["expires_at"] == math.inf
    assert overlay.isVisible() is True
