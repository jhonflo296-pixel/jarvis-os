from __future__ import annotations

import asyncio
import json
import shutil
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _luminance(color: QColor) -> float:
    return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()


def _median_surface_luminance(img: QImage, x0: int, y0: int, x1: int, y1: int) -> float:
    vals: list[float] = []
    for y in range(max(0, y0), min(img.height(), y1), 2):
        for x in range(max(0, x0), min(img.width(), x1), 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                vals.append(_luminance(c))
    assert vals, "Expected opaque painted surface pixels in sampled region"
    vals.sort()
    return vals[len(vals) // 2]


def _count_diff_pixels(img_a: QImage, img_b: QImage, rect: QRectF) -> int:
    assert img_a.size() == img_b.size()
    diff = 0
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img_a.width(), int(rect.right()) + 1)
    y1 = min(img_a.height(), int(rect.bottom()) + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            if img_a.pixelColor(x, y) != img_b.pixelColor(x, y):
                diff += 1
    return diff


def _render_bar(bar: SkydiveFloatingBarWidget, *, size: tuple[int, int] | None = None) -> QPixmap:
    w, h = size if size is not None else (max(40, bar.width()), max(40, bar.height()))
    pm = QPixmap(w, h)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    bar.render_bar(p, float(w), float(h), phase=0.5)
    p.end()
    return pm


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int = 1920,
    height: int = 1080,
    *,
    dpr: float = 1.0,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(p, float(width), float(height), dpr=dpr, phase=0.4, draw_progress=1.0)
    p.end()
    return pm


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    turn_complete: bool = False,
) -> Any:
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=None,
    )


class _ScriptedLiveSession:
    def __init__(self, messages: list[Any], *, on_yield: Any = None) -> None:
        self._messages = list(messages)
        self._on_yield = on_yield
        self._delivered = False

    async def receive(self) -> Any:
        if self._delivered:
            return
        self._delivered = True
        for idx, msg in enumerate(self._messages):
            yield msg
            if callable(self._on_yield):
                self._on_yield(idx, msg)


def _patch_fake_visual_env(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    window_title: str,
    hwnd: int = 4242,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"clicks": [], "combos": [], "types": []}
    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda **_kw: True)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _h: True)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: window_title)
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda combo: calls["combos"].append(combo) or True)
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: calls["types"].append(txt) or len(txt))
    monkeypatch.setattr(
        vis_mod,
        "perform_click_at",
        lambda x, y, **kw: calls["clicks"].append((x, y, kw)) or (x, y),
    )
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": b"synthetic-ram-only-frame",
            "screen_changed": True,
            "window_title": window_title,
        },
    )
    return calls


# ---------------------------------------------------------------------------
# Test 1: Skydive Spanish reply pill + solid ● streaming dot + adaptive contrast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_e2e_skydive_spanish_reply_pill_cursor_dot_contrast_and_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiveVoiceBridge streaming 'Sí, entiendo español.' -> SkydiveFloatingBarWidget renders an
    ultra-clean adaptive pill (#0A0A0C on bright / #FFFFFF on dark) with solid ● cursor dot while
    streaming=True and removes ● cleanly on streaming=False, preserving v107/v109/v110 & STOP+close."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_e2e_spanish_pill"), offline=True)
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)

    lum_state = {"value": 240.0}
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    bridge.running = True
    try:
        assert bar.auto_show_reply_card is False  # v107 invariant preserved
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # Static non-live text MUST NOT auto-open reply card (v107 invariant)
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Nota interna", "streaming": False})
        bar.process_pending_events(now=1.05)
        assert bar.reply_card_visible is False

        # LiveVoiceBridge streams "Sí, entiendo español." -> EventBus -> SkydiveFloatingBarWidget
        snapshots: list[dict[str, Any]] = []
        stream_pm_holder: dict[str, QPixmap] = {}

        def _capture_after_msg(idx: int, _msg: Any) -> None:
            t0 = time.perf_counter()
            bar.process_pending_events(now=2.0 + 0.1 * idx)
            delivery_ms = (time.perf_counter() - t0) * 1000.0
            snapshots.append(
                {
                    "idx": idx,
                    "visible": bar.reply_card_visible,
                    "streaming": bar.streaming_reply_active,
                    "dot": bar.streaming_cursor_dot_visible,
                    "eyebrow": bar.response_card_eyebrow_visible,
                    "text": bar.reply_text,
                    "display": bar.live_stream_pill_text_with_cursor(),
                    "theme": bar.adaptive_card_theme,
                    "delivery_ms": delivery_ms,
                }
            )
            if idx == 1:
                stream_pm_holder["dark_stream"] = _render_bar(bar)

        sess = _ScriptedLiveSession(
            [
                _mk_server_msg(out_text="Sí, "),
                _mk_server_msg(out_text="entiendo español."),
                _mk_server_msg(turn_complete=True),
            ],
            on_yield=_capture_after_msg,
        )
        await bridge._receive_loop(sess, asyncio.Lock())

        assert len(snapshots) == 3
        # While streaming=True: solid ● cursor dot visible, zero eyebrow noise, #0A0A0C dark pill on bright screen
        assert snapshots[0]["visible"] is True
        assert snapshots[0]["streaming"] is True
        assert snapshots[0]["dot"] is True
        assert snapshots[0]["eyebrow"] is False
        assert snapshots[0]["display"] == "Sí, ●"

        assert snapshots[1]["visible"] is True
        assert snapshots[1]["streaming"] is True
        assert snapshots[1]["dot"] is True
        assert snapshots[1]["eyebrow"] is False
        assert snapshots[1]["theme"] == "dark"
        assert snapshots[1]["display"] == "Sí, entiendo español. ●"

        # After turn_complete (streaming=False): ● vanishes cleanly, pill stays ultra-clean
        assert snapshots[2]["visible"] is True
        assert snapshots[2]["streaming"] is False
        assert snapshots[2]["dot"] is False
        assert snapshots[2]["eyebrow"] is False
        assert snapshots[2]["display"] == "Sí, entiendo español."
        assert "●" not in snapshots[2]["display"]
        assert max(s["delivery_ms"] for s in snapshots) < 50.0

        # Verify pixel contrast (#0A0A0C near-black on bright screen), transparent 8px gap, and ● pixel removal
        pm_stream = stream_pm_holder["dark_stream"]
        img_stream = pm_stream.toImage()
        card = bar._card_rect
        assert card.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        gap_y = int(bar._pill_rect.bottom() + 4.0)
        for sx in (int(card.left() + 30), int(card.center().x()), int(card.right() - 30)):
            assert img_stream.pixelColor(sx, gap_y).alpha() == 0
        dark_lum = _median_surface_luminance(
            img_stream,
            int(card.left() + 12),
            int(card.top() + 8),
            int(card.right() - 32),
            int(card.bottom() - 8),
        )
        assert dark_lum < 25.0

        pm_final = _render_bar(bar, size=(pm_stream.width(), pm_stream.height()))
        assert _count_diff_pixels(img_stream, pm_final.toImage(), card) > 8

        # Dark backdrop -> solid #FFFFFF pure white pill with dark ● cursor dot while streaming
        lum_state["value"] = 14.0
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Sí, entiendo español.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=3.0)
        assert bar._resolve_adaptive_card_theme(refresh=True) == "light"
        assert bar.adaptive_card_theme == "light"
        assert bar.streaming_cursor_dot_visible is True
        pm_light = _render_bar(bar)
        light_lum = _median_surface_luminance(
            pm_light.toImage(),
            int(bar._card_rect.left() + 12),
            int(bar._card_rect.top() + 8),
            int(bar._card_rect.right() - 32),
            int(bar._card_rect.bottom() - 8),
        )
        assert light_lum > 240.0

        # STOP+close persistence invariant preserved (v107): click STOP, then close
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        assert bridge.voice_control_state == "stopped"
        assert bar.live_state == "stopped"
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._close_btn_rect.center()))
        assert bar._user_dismissed is True
        assert bar.isVisible() is False
        assert bridge.voice_control_state == "stopped"
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Texto tardío", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=4.0)
        assert bar.isVisible() is False
        assert bar.reply_card_visible is False
    finally:
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 2: Amazon CAPTCHA handoff E2E (NEVER clicks, note below, paused pill + STOP, resume on "listo")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_e2e_amazon_captcha_handoff_overlay_pill_and_explicit_listo_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """operate_screen_and_web hitting 'I am human' CAPTCHA pauses with captcha_required (0 clicks),
    emits a contextual ScreenGuidanceOverlayWidget note cleanly BELOW the CAPTCHA box (zero overlap
    with checkbox/button & zero false window_moved clear), keeps SkydiveTaskStatusPillWidget truthfully
    paused with clickable inline STOP button, and resumes ONLY after explicit user 'listo'."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_e2e_captcha"), offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")

    win_title = "Amazon — Verify you are human - Google Chrome"
    calls = _patch_fake_visual_env(monkeypatch, rt, window_title=win_title, hwnd=4242)
    probe_state = {
        "foreground_hwnd": 4242,
        "foreground_title": win_title,
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1040},  # Full Chrome window rect
    }
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 242.0)
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _hwnd: dict(probe_state),
        backdrop_luminance_probe=lambda: 242.0,
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        captcha_box = {"x": 760, "y": 410, "w": 320, "h": 92}
        captcha_qrect = QRectF(760.0, 410.0, 320.0, 92.0)
        res = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "mode": "act",
                "goal": "Buscar regalo de Navidad en Amazon",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "click",
                        "x_norm": 480,
                        "y_norm": 422,
                        "element_label": "I am human",
                        "thought": "Amazon pide verificar que eres humano.",
                        "avoid_rect": captcha_box,
                    }
                ],
            },
        )

        # 1) Guard pauses with captcha_required and NEVER clicks CAPTCHA
        assert res["status"] == "awaiting_user_input"
        assert res["blocker_type"] == "captcha_required"
        assert res["can_resume"] is True
        assert calls["clicks"] == []
        assert bridge._pending_user_handoff is not None

        # 2) ScreenGuidanceOverlayWidget consumes real agent.guidance event cleanly
        assert overlay.process_pending_events(now=1.2) is True
        assert overlay.has_active_annotations is True
        # Full Chrome window rect MUST NOT trigger false window_moved clear!
        assert overlay.check_anchor_validity() is None
        assert overlay.has_active_annotations is True

        pm_ov = _render_overlay(overlay, 1920, 1080, dpr=1.0)
        note_rect = overlay.last_note_rect
        assert not note_rect.isEmpty()
        assert note_rect.top() == pytest.approx(captcha_qrect.bottom() + 14.0, abs=0.5)
        assert not note_rect.intersects(captcha_qrect)
        assert overlay.last_note_kind == "handoff"
        assert overlay.last_note_streaming is False
        assert overlay.note_adaptive_theme == "dark"
        # Clean pill surface (#0A0A0C) on bright Amazon page, zero eyebrow/duplicate line 1
        ann0 = overlay._annotations[0]
        assert ann0["label"].lower() == ann0["text"].lower()
        note_lum = _median_surface_luminance(
            pm_ov.toImage(),
            int(note_rect.left() + 10),
            int(note_rect.top() + 8),
            int(note_rect.right() - 10),
            int(note_rect.bottom() - 8),
        )
        assert note_lum < 25.0

        # 3) SkydiveTaskStatusPillWidget truthfully paused with clickable inline STOP button
        bar.process_pending_events(now=1.2)
        pill = bar.task_pill
        assert pill.isVisible() is True
        assert pill.pill_state == "paused"
        assert pill.pill_text == "Esperando verificación"
        assert pill.pill_verified is False
        assert pill.stop_button_visible is True
        assert not pill.stop_btn_rect.isEmpty()
        assert bool(pill.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is False

        # 4) Ambient speech does NOT resume; explicit "listo" resumes & clears overlay note
        assert bridge._classify_pending_handoff_response("un momento que cargo la casilla") is None
        assert bridge._pending_user_handoff is not None
        assert overlay.has_active_annotations is True

        resume_res = bridge.submit_text_command("listo", source="voice_local_fallback")
        assert resume_res["ok"] is True
        assert resume_res["decision"] == "resume"
        assert resume_res["blocker_type"] == "captcha_required"
        assert resume_res["resume_note"]
        assert bridge._pending_user_handoff is None
        assert calls["clicks"] == []

        overlay.process_pending_events(now=1.5)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "handoff_resumed"

        # Zero screenshots saved on disk
        assert list(tmp_path.rglob("*.png")) + list(tmp_path.rglob("*.jpg")) == []
    finally:
        bridge.stop()
        overlay.close()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 3: Recycle Bin / "vaciar el basurero" confirmation E2E (cancelar vs confirmar)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_e2e_empty_trash_confirmation_overlay_cancelar_and_confirmar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Irreversible 'vaciar el basurero' / Empty Trash dialog triggers confirmation_required ->
    contextual white/dark confirmation note renders cleanly BELOW dialog without covering Cancel or
    Empty Trash buttons -> 'cancelar' aborts cleanly without clicking; 'confirmar' authorizes resume."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_e2e_trash"), offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")

    win_title = "Vaciar el basurero - Papelera de reciclaje"
    calls = _patch_fake_visual_env(monkeypatch, rt, window_title=win_title, hwnd=5151)
    probe_state = {
        "foreground_hwnd": 5151,
        "foreground_title": win_title,
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 640, "y": 380, "w": 500, "h": 240},
    }
    lum_state = {"value": 16.0}  # Dark desktop -> crisp white (#FFFFFF) confirmation pill
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _hwnd: dict(probe_state),
        backdrop_luminance_probe=lambda: lum_state["value"],
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        dialog_box = {"x": 680, "y": 420, "w": 420, "h": 160}
        dialog_qrect = QRectF(680.0, 420.0, 420.0, 160.0)
        cancel_btn = QRectF(860.0, 535.0, 95.0, 32.0)
        empty_btn = QRectF(970.0, 535.0, 115.0, 32.0)

        async def _trigger_trash() -> dict[str, Any]:
            return await bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {
                    "action": "run",
                    "mode": "act",
                    "goal": "Abre el basurero y tira todo lo que está ahí",
                    "dry_run": False,
                    "override_steps": [
                        {
                            "status": "continue",
                            "action": "click",
                            "x_norm": 530,
                            "y_norm": 510,
                            "element_label": "Empty Trash",
                            "thought": "Pulsar Empty Trash para vaciar el basurero.",
                            "avoid_rect": dialog_box,
                        }
                    ],
                },
            )

        res1 = await _trigger_trash()
        assert res1["status"] == "awaiting_user_input"
        assert res1["blocker_type"] == "confirmation_required"
        assert calls["clicks"] == []

        # Contextual note cleanly BELOW dialog on dark backdrop (#FFFFFF white pill), 0 overlap with buttons
        overlay.process_pending_events(now=1.2)
        assert overlay.has_active_annotations is True
        assert overlay.check_anchor_validity() is None
        pm_white = _render_overlay(overlay, 1920, 1080, dpr=1.0)
        nr1 = overlay.last_note_rect
        assert nr1.top() == pytest.approx(dialog_qrect.bottom() + 14.0, abs=0.5)
        assert not nr1.intersects(dialog_qrect)
        assert not nr1.intersects(cancel_btn)
        assert not nr1.intersects(empty_btn)
        assert overlay.last_note_kind == "confirm"
        assert overlay.note_adaptive_theme == "light"
        assert _median_surface_luminance(
            pm_white.toImage(),
            int(nr1.left() + 10),
            int(nr1.top() + 8),
            int(nr1.right() - 10),
            int(nr1.bottom() - 8),
        ) > 240.0

        # Task pill truthfully paused ("Confirmar acción") with clickable STOP button
        bar.process_pending_events(now=1.2)
        assert bar.task_pill.pill_state == "paused"
        assert bar.task_pill.pill_text == "Confirmar acción"
        assert bar.task_pill.stop_button_visible is True

        # Non-confirm phrases ("listo", "ok") NEVER confirm a destructive action!
        assert bridge._classify_pending_handoff_response("listo") is None
        assert bridge._classify_pending_handoff_response("ok") is None
        assert bridge._pending_user_handoff is not None

        # 1) "cancelar" aborts cleanly without clicking confirm, clears note, cancels pill, keeps listening
        cancel_res = bridge.submit_text_command("cancelar", source="voice_local_fallback")
        assert cancel_res["ok"] is True
        assert cancel_res["decision"] == "cancel"
        assert cancel_res["cancelled"] is True
        assert bridge._pending_user_handoff is None
        assert bridge.voice_control_state == "listening"
        assert calls["clicks"] == []

        overlay.process_pending_events(now=1.5)
        bar.process_pending_events(now=1.5)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "handoff_cancelled"
        assert bar.task_pill.pill_state == "cancelled"
        assert bar.task_pill.stop_button_visible is False

        # 2) Bright backdrop -> #0A0A0C dark confirmation pill; explicit "confirmar" authorizes resume cleanly
        lum_state["value"] = 238.0
        res2 = await _trigger_trash()
        assert res2["status"] == "awaiting_user_input"
        assert res2["blocker_type"] == "confirmation_required"
        overlay.process_pending_events(now=2.0)
        pm_dark = _render_overlay(overlay, 1920, 1080, dpr=1.0)
        nr2 = overlay.last_note_rect
        assert not nr2.intersects(dialog_qrect)
        assert overlay.note_adaptive_theme == "dark"
        assert _median_surface_luminance(
            pm_dark.toImage(),
            int(nr2.left() + 10),
            int(nr2.top() + 8),
            int(nr2.right() - 10),
            int(nr2.bottom() - 8),
        ) < 25.0

        confirm_res = bridge.handle_local_fallback_transcript("confirmar", silence_ms=650.0, now=10.0)
        assert confirm_res["ok"] is True
        assert confirm_res["dispatched"] is True
        assert confirm_res["handoff_decision"] == "resume"
        assert confirm_res["confirmed_by_user"] is True
        assert confirm_res["resume_note"]
        assert bridge._pending_user_handoff is None
        overlay.process_pending_events(now=2.3)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "handoff_resumed"
    finally:
        bridge.stop()
        overlay.close()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 4: "Para la canción" vs global "Para"/"Stop" + inline pill STOP click E2E
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_e2e_media_pause_vs_global_stop_and_inline_pill_stop_click(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'Para la canción' triggers mocked VK_MEDIA_PLAY_PAUSE (0xB3) without stopping NOVA or clearing
    overlays; standalone 'Para'/'Stop' and clicking the inline STOP button inside SkydiveTaskStatusPillWidget
    both immediately stop NOVA, revoke Screen AI, clear pending handoffs, and clear ScreenGuidanceOverlayWidget."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_e2e_media_stop"), offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")

    dispatched_vks: list[int] = []
    monkeypatch.setattr(wc_mod, "_dispatch_media_vk", lambda vk: dispatched_vks.append(int(vk)) or True)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: {"ok": True})

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # Arm an active screen note to prove "Para la canción" does NOT trip global STOP or clear overlays
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "note",
                    "placement": "clear_space",
                    "text": "Starbucks está abierto",
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=1.0,
        )
        assert overlay.has_active_annotations is True

        # 1) Streamed STT chunks "Para" + " la canción" -> VK_MEDIA_PLAY_PAUSE (0xB3), NOVA keeps listening!
        t0 = time.perf_counter()
        sess_media = _ScriptedLiveSession(
            [
                _mk_server_msg(in_text="Para"),
                _mk_server_msg(in_text=" la canción", turn_complete=True),
            ]
        )
        await bridge._receive_loop(sess_media, asyncio.Lock())
        media_ms = (time.perf_counter() - t0) * 1000.0
        assert dispatched_vks == [0xB3]
        assert media_ms < 100.0
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is True
        overlay.process_pending_events(now=1.2)
        bar.process_pending_events(now=1.2)
        assert overlay.has_active_annotations is True
        assert bar.live_state != "stopped"

        # Direct submit_text_command("Para la canción") is also < 20 ms without stopping NOVA
        t1 = time.perf_counter()
        res_m = bridge.submit_text_command("Para la canción", source="skydive_composer")
        direct_media_ms = (time.perf_counter() - t1) * 1000.0
        assert res_m["ok"] is True and res_m["media_action"] == "play_pause"
        assert direct_media_ms < 20.0
        assert dispatched_vks == [0xB3, 0xB3]
        assert bridge.voice_control_state == "listening"

        # 2) Standalone "Para" and "Stop" IMMEDIATELY stop NOVA & clear overlays!
        for stop_word in ("Para", "Stop"):
            rt.screen_consent.grant()
            rt.capture.screen_enabled = True
            bridge.resume_session(reactivate_screen=False, source="ui")
            bar.process_pending_events(now=2.0)
            overlay.show_guidance(
                [{"shape": "note", "kind": "handoff", "text": "Verifica CAPTCHA"}],
                monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
                dpi_scale=1.0,
                now=2.0,
            )
            assert overlay.has_active_annotations is True
            sess_stop = _ScriptedLiveSession([_mk_server_msg(in_text=stop_word, turn_complete=True)])
            await bridge._receive_loop(sess_stop, asyncio.Lock())
            overlay.process_pending_events(now=2.2)
            bar.process_pending_events(now=2.2)
            assert bridge.voice_control_state == "stopped", stop_word
            assert bar.live_state == "stopped", stop_word
            assert rt.screen_consent.is_active() is False, stop_word
            assert overlay.has_active_annotations is False, stop_word

        # 3) Clicking the inline STOP button inside SkydiveTaskStatusPillWidget stops NOVA & clears overlays!
        rt.screen_consent.grant()
        rt.capture.screen_enabled = True
        bridge.resume_session(reactivate_screen=False, source="ui")
        bridge._pending_user_handoff = {
            "blocker_type": "captcha_required",
            "goal": "Amazon",
            "prompt": "Marca la casilla",
            "task_id": "t_amazon",
            "created_ts": time.monotonic(),
        }
        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "t_amazon",
                "kind": "task",
                "label": "Regalo de Navidad",
                "status": "running",
            },
        )
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": {"x": 440, "y": 220, "w": 360, "h": 110},
                    "text": "Amazon pide verificar que eres humano",
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=3.0,
        )
        bar.process_pending_events(now=3.0)
        pill = bar.task_pill
        assert pill.isVisible() is True
        assert pill.stop_button_visible is True
        assert not pill.stop_btn_rect.isEmpty()
        assert overlay.has_active_annotations is True

        pill.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, pill.stop_btn_rect.center()))
        overlay.process_pending_events(now=3.2)
        bar.process_pending_events(now=3.2)

        assert bridge.voice_control_state == "stopped"
        assert bridge._pending_user_handoff is None
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "safety_stop"
        assert pill.pill_state == "cancelled"
        assert pill.stop_button_visible is False
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
    finally:
        vis_mod.clear_visual_safety_stop()
        bridge.stop()
        overlay.close()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 5: control_chrome_tabs E2E + offscreen paint latency (< 1.5 ms) + budgets
# ---------------------------------------------------------------------------


def test_v111_e2e_chrome_tabs_window_guard_paint_latency_and_live_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """control_chrome_tabs targeted close by tab_hint='Maps', new_window, close_window refusing NOVA
    own window, plus offscreen paint latency benchmark (< 1.5 ms median) and strict Live budgets."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_e2e_tabs_bench"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 238.0)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 238.0)
    try:
        combos: list[str] = []
        popens: list[list[str]] = []
        closed_hwnds: list[int] = []
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda **_kw: True)
        monkeypatch.setattr(vis_mod.subprocess, "Popen", lambda cmd, **_kw: popens.append(list(cmd)))
        monkeypatch.setattr(vis_mod, "_close_window_hwnd", lambda hwnd: closed_hwnds.append(int(hwnd)) or True)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Google Chrome")
        monkeypatch.setattr(vis_mod, "list_open_browser_windows", lambda: [])
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"synthetic-ram-only",
                "screen_changed": True,
                "window_title": "Google Chrome",
            },
        )

        # 1) Targeted close by tab_hint="Maps" focuses tab #2 then closes ONLY it
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["YouTube", "Google Maps", "Amazon"])
        res_maps, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_1",
            step_id="s1",
            correlation_id="c1",
            tool_name="control_chrome_tabs",
            arguments={"action": "close", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_maps.ok is True and res_maps.verified is True
        assert res_maps.output["closed"] is True
        assert res_maps.output["matched_tab"] == "Google Maps"
        assert combos == ["ctrl+2", "ctrl+w"]

        # Missing tab_hint="Maps" refuses to close wrong tab
        combos.clear()
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["YouTube", "Amazon"])
        res_miss, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_2",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={"action": "close", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_miss.ok is False and res_miss.verified is False
        assert res_miss.output["closed"] is False
        assert combos == []

        # 2) new_window launches cleanly with valid HTTPS URL & rejects unsafe javascript: URL
        fake_chrome = tmp_path / "chrome.exe"
        fake_chrome.write_text("", encoding="utf-8")
        monkeypatch.setattr(vis_mod, "CHROME_EXE", fake_chrome)

        res_bad_url, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_3",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={"action": "new_window", "url": "javascript:alert(1)", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_bad_url.ok is False
        assert popens == []

        res_nw, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_4",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={"action": "new_window", "url": "https://maps.google.com", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nw.ok is True and res_nw.verified is True
        assert popens == [[str(fake_chrome), "--new-window", "https://maps.google.com"]]

        # 3) close_window strictly refuses NOVA/JARVIS/Skydive own window, closes non-NOVA browser cleanly
        monkeypatch.setattr(
            vis_mod,
            "_enum_visible_windows",
            lambda: [
                {"hwnd": 1001, "title": "NOVA Agent — Skydive"},
                {"hwnd": 2002, "title": "Google Maps - Google Chrome"},
            ],
        )
        for own_hint in ("NOVA", "JARVIS", "Skydive"):
            res_own, _, _ = rt.executor.execute_step(
                task_id="e2e_tabs_5",
                step_id="s1",
                correlation_id="c5",
                tool_name="control_chrome_tabs",
                arguments={"action": "close_window", "tab_hint": own_hint, "dry_run": False},
                mode=OperatingMode.OPERATOR,
            )
            assert res_own.ok is False and res_own.output.get("blocked") is True
            assert res_own.output.get("closed") is False
        assert closed_hwnds == []

        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "NOVA — Skydive")
        res_fg_own, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_6",
            step_id="s1",
            correlation_id="c6",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_window", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_fg_own.ok is False and res_fg_own.output.get("blocked") is True
        assert closed_hwnds == []

        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Google Maps - Google Chrome")
        res_cw_ok, _, _ = rt.executor.execute_step(
            task_id="e2e_tabs_7",
            step_id="s1",
            correlation_id="c7",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_window", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_cw_ok.ok is True and res_cw_ok.verified is True
        assert res_cw_ok.output["closed"] is True and res_cw_ok.output["hwnd"] == 2002
        assert closed_hwnds == [2002]

        # 4) Offscreen paint latency benchmark (< 1.5 ms median for both contextual note & Skydive bar+pill)
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": {"x": 440, "y": 220, "w": 400, "h": 140},
                    "text": "Amazon pide verificar que eres humano (CAPTCHA)\nMarca la casilla y di 'listo'",
                    "streaming": True,
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=1.0,
        )
        pm_ov = QPixmap(1280, 720)
        pm_ov.fill(QColor(0, 0, 0, 0))
        for _ in range(3):
            p_w = QPainter(pm_ov)
            overlay.render_annotations(p_w, 1280.0, 720.0, dpr=1.0, phase=0.2, draw_progress=1.0)
            p_w.end()

        ov_samples_ms: list[float] = []
        for i in range(30):
            p = QPainter(pm_ov)
            t0 = time.perf_counter()
            overlay.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.1 * i, draw_progress=1.0)
            ov_samples_ms.append((time.perf_counter() - t0) * 1000.0)
            p.end()
        assert statistics.median(ov_samples_ms) < 1.5, f"Overlay paint p50={statistics.median(ov_samples_ms):.3f} ms"

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Sí, entiendo español.", "streaming": True, "live_stream": True},
        )
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t_bench", "kind": "task", "label": "Café cercano", "status": "running"},
        )
        bar.process_pending_events(now=1.1)
        pm_bar = QPixmap(max(40, bar.width()), max(40, bar.height()))
        pm_bar.fill(QColor(0, 0, 0, 0))
        pm_pill = QPixmap(max(40, bar.task_pill.width()), max(20, bar.task_pill.height()))
        pm_pill.fill(QColor(0, 0, 0, 0))
        for _ in range(5):
            p1 = QPainter(pm_bar)
            bar.render_bar(p1, float(bar.width()), float(bar.height()), phase=0.3)
            p1.end()
            p2 = QPainter(pm_pill)
            bar.task_pill.render_pill(p2, float(bar.task_pill.width()), float(bar.task_pill.height()), phase=0.3)
            p2.end()

        bar_samples_ms: list[float] = []
        pill_samples_ms: list[float] = []
        for i in range(30):
            p1 = QPainter(pm_bar)
            t0 = time.perf_counter()
            bar.render_bar(p1, float(bar.width()), float(bar.height()), phase=0.1 * i)
            bar_samples_ms.append((time.perf_counter() - t0) * 1000.0)
            p1.end()

            p2 = QPainter(pm_pill)
            t1 = time.perf_counter()
            bar.task_pill.render_pill(p2, float(bar.task_pill.width()), float(bar.task_pill.height()), phase=0.1 * i)
            pill_samples_ms.append((time.perf_counter() - t1) * 1000.0)
            p2.end()
        assert statistics.median(bar_samples_ms) < 1.5, f"Bar paint p50={statistics.median(bar_samples_ms):.3f} ms"
        assert statistics.median(pill_samples_ms) < 1.5, f"Task pill paint p50={statistics.median(pill_samples_ms):.3f} ms"

        # 5) Strict Live instruction & tool budgets + 0 screenshots on disk
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_tools = json.dumps(
            [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
            ensure_ascii=False,
        )
        assert len(raw_tools.encode("utf-8")) < 3940
        assert list(tmp_path.rglob("*.png")) + list(tmp_path.rglob("*.jpg")) == []
    finally:
        overlay.close()
        bar.close()
        rt.shutdown()
