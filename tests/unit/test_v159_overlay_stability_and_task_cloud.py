"""Tests for NOVA v159: rock-steady Skydive overlay (zero mouse-move flicker) & persistent live task cloud."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from jarvis.core.state import BoundedEventBus
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    WS_EX_TOOLWINDOW,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _ensure_qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _render(overlay: ScreenGuidanceOverlayWidget, *, now: float | None = None) -> QImage:
    img = QImage(overlay.width(), overlay.height(), QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    p = QPainter(img)
    try:
        overlay.render_annotations(p, float(overlay.width()), float(overlay.height()), now=now)
    finally:
        p.end()
    return img


def _opaque_pixels(img: QImage, rect: QRectF, min_alpha: int = 120) -> int:
    r = rect.toAlignedRect().intersected(img.rect())
    cnt = 0
    for y in range(r.top(), r.bottom() + 1):
        for x in range(r.left(), r.right() + 1):
            if img.pixelColor(x, y).alpha() >= min_alpha:
                cnt += 1
    return cnt


def _make_runtime() -> SimpleNamespace:
    return SimpleNamespace(
        event_bus=BoundedEventBus(),
        voice=SimpleNamespace(skydive_silent_mode=False, skydive_speed="turbo", skydive_action_mode="act"),
        capture=None,
        screen_consent=None,
        router=None,
        live_voice=None,
    )


def test_v159_overlay_stays_visible_on_mouse_move_and_commits_swp_framechanged() -> None:
    _ensure_qapp()
    rt = _make_runtime()
    overlay = ScreenGuidanceOverlayWidget(rt)
    try:
        overlay.resize(1280, 720)
        overlay.show_annotations(
            [
                {
                    "shape": "note",
                    "note_id": "n_steady",
                    "text": "Paso 1: revisa el panel",
                    "is_live_reply": True,
                }
            ],
            ttl_seconds=12.0,
            now=100.0,
        )
        # 1) Synthetic-clock note stays fully opaque even on real-clock paintEvent (time.monotonic() >> 112.0)
        overlay._in_paint_event = True
        try:
            real_img = _render(overlay, now=time.monotonic())
        finally:
            overlay._in_paint_event = False
        rect = QRectF(overlay._annotations[0]["layout_rect"])
        assert _opaque_pixels(real_img, rect) > 100

        # 2) Moving mouse directly over note never sets reveal_underneath=True or hides pixels
        cx, cy = rect.center().x(), rect.center().y()
        overlay.update_cursor_interaction(cx, cy, left_down=False, now=100.5)
        assert overlay._annotations[0]["reveal_underneath"] is False
        hover_img = _render(overlay, now=100.5)
        assert _opaque_pixels(hover_img, rect) > 100

        # 3) _note_obstacles excludes cursor box so notes don't jump away when mouse passes nearby
        overlay._poll_physical_cursor_logical = lambda: (cx, cy)  # type: ignore[method-assign]
        obstacles = overlay._note_obstacles()
        assert not any(
            abs(ob.width() - 130.0) < 0.5 and abs(ob.height() - 90.0) < 0.5
            for ob in obstacles
        )

        # 4) Win32 click-through applies SetWindowPos with SWP_FRAMECHANGED (0x20)
        calls: list[tuple[str, tuple[Any, ...]]] = []

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, _idx: int) -> int:
                return 0

            def SetWindowLongPtrW(self, hwnd: int, idx: int, val: int) -> int:
                calls.append(("set_long", (hwnd, idx, val)))
                return val

            def SetWindowPos(self, hwnd: int, after: int, x: int, y: int, cx_: int, cy_: int, flags: int) -> int:
                calls.append(("set_pos", (hwnd, after, x, y, cx_, cy_, flags)))
                return 1

        desired = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=42)
        assert desired == (CLICK_THROUGH_WIN32_EX_STYLE | WS_EX_TOOLWINDOW)
        assert any(name == "set_pos" and (args[-1] & 0x20) != 0 for name, args in calls)

        # 5) _tick() skips unconditional self.update() when only a static note is visible & idle
        overlay._annotations[0]["_synthetic_clock"] = True
        overlay._annotations[0]["streaming"] = False
        overlay._annotations[0].pop("_anim_from_rect", None)
        overlay._poll_physical_cursor_logical = lambda: None  # type: ignore[method-assign]
        overlay.reposition_obstructed_notes = lambda **_kw: 0  # type: ignore[method-assign]
        overlay.check_anchor_validity = lambda: None  # type: ignore[method-assign]
        overlay.prune_expired = lambda: False  # type: ignore[method-assign]
        overlay.advance_temporal_ticks = lambda: False  # type: ignore[method-assign]
        update_count = {"n": 0}
        overlay.update = lambda *_a, **_kw: update_count.__setitem__("n", update_count["n"] + 1)  # type: ignore[method-assign]
        overlay._tick()
        assert update_count["n"] == 0
    finally:
        overlay.close()


def test_v159_task_cloud_step_progress_multitask_paused_and_cancel_safety() -> None:
    _ensure_qapp()
    rt = _make_runtime()
    bar = SkydiveFloatingBarWidget(rt)
    try:
        bar._activate(status="Escuchando", now=1.0, user_initiated=True)

        # 1) Live multi-task: Task A starts, Task B starts then finishes -> falls back to Task A
        bar._apply_task_pill_event(
            {"phase": "running", "task_id": "t_a", "kind": "task", "label": "Dibujando reloj"},
            ts=1.0,
        )
        assert bar.task_pill_visible is True
        assert bar.task_pill_text == "Dibujando reloj"

        bar._apply_task_pill_event(
            {"phase": "running", "task_id": "t_b", "kind": "task", "label": "Verificando"},
            ts=1.2,
        )
        assert bar.task_pill_text == "Verificando"
        bar._apply_task_pill_event(
            {"phase": "done", "task_id": "t_b", "status": "succeeded", "verified": True, "ok": True, "label": "Listo"},
            ts=1.4,
        )
        assert bar.task_pill_visible is True
        assert bar.task_pill_state == "running"
        assert bar._task_pill_task_id == "t_a"
        assert bar.task_pill_text == "Dibujando reloj"

        # 2) Scoped phase="clear" for an unrelated task_id does NOT wipe Task A
        bar._apply_task_pill_event({"phase": "clear", "task_id": "unrelated_id"}, ts=1.5)
        assert bar.task_pill_visible is True
        assert bar._task_pill_task_id == "t_a"

        # 3) Live step-by-step agent.skydive_bar "status" mirrors onto running task cloud & live_state_label
        rt.event_bus.publish("agent.skydive_bar", {"action": "status", "status": "Clic: Enviar"})
        rt.event_bus.publish("agent.cursor", {"state": "move", "x": 100, "y": 100, "label": "move"})
        bar.process_pending_events(now=1.6)
        assert bar.live_state_label == "Clic: Enviar"
        assert bar.task_pill_text == "Clic: Enviar"

        # 4) expire_collapse_if_needed refuses to collapse mid-task
        bar._minimal_dock = True
        bar._expanded = True
        bar._hover_collapse_deadline = 1.0
        assert bar.expire_collapse_if_needed(now=5.0) is False

        # 5) Cancelled-origin phase="done" MUST pass through so pill never sticks in "running"
        cancelled_turn = SimpleNamespace(cancelled=lambda: True)
        bar._q.put(
            (
                "agent.task_pill",
                {
                    "_origin_turn": cancelled_turn,
                    "phase": "done",
                    "task_id": "t_a",
                    "status": "cancelled",
                    "verified": False,
                    "ok": False,
                    "label": "Detenido",
                },
            )
        )
        bar.process_pending_events(now=2.0)
        assert bar.task_pill_state == "cancelled"

        # 6) paused & waiting_approval pills persist without 3.2s TTL auto-destroy
        bar._apply_task_pill_event(
            {"phase": "done", "task_id": "t_p", "status": "waiting_approval", "label": "Esperando aprobación"},
            ts=3.0,
        )
        assert bar.task_pill_state == "waiting_approval"
        assert bar._task_pill_expires_at == 0.0
        assert bar.expire_task_pill_if_needed(now=60.0) is False
        assert bar.task_pill_visible is True

        # 7) agent.voice_state stopped cleanly transitions a running pill
        bar._state = "listening"
        bar._apply_task_pill_event(
            {"phase": "running", "task_id": "t_run", "kind": "task", "label": "Analizando"},
            ts=4.0,
        )
        rt.event_bus.publish("agent.voice_state", {"state": "stopped", "source": "test"})
        bar.process_pending_events(now=4.2)
        assert bar.task_pill_state == "cancelled"
    finally:
        bar.close()
