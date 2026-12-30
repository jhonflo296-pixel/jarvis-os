from __future__ import annotations

import base64
import io
import json
import math
import shutil
import sqlite3
import statistics
import struct
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import TaskStatus, UserRequest
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    GeminiProvider,
    LocalHeuristicPlannerProvider,
    _extract_clean_desktop_app_name,
    parse_screen_guidance_request,
)
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    trigger_visual_safety_stop,
)
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.audio import FasterWhisperRecognizer, VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.stt_worker import (
    SPANISH_STT_INITIAL_PROMPT,
    _filter_whisper_hallucination,
    resolve_best_cached_whisper_model,
)
from jarvis.voice.stt_worker import main as stt_worker_main

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str, *, screen_enabled: bool = True) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "permissions_state.json").write_text(
        json.dumps(
            {
                "resources": {
                    "screen": screen_enabled,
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
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp"):
        assert list(repo_root.rglob(ext)) == []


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


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
    p.end()
    return pm


def _render_overlay(overlay: ScreenGuidanceOverlayWidget, width: int = 1280, height: int = 720) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(p, float(width), float(height), dpr=1.0, phase=0.4, draw_progress=1.0)
    p.end()
    return pm


def _sse_chunk(parts: list[dict[str, Any]]) -> str:
    return "data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}, ensure_ascii=False)


def _tone_pcm16(amp: int = 2600, n_samples: int = 8000, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _wait_until(pred: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


class _FakeSecrets:
    def __init__(self, key: str = "test-gemini-key") -> None:
        self._key = key

    def get_secret(self, name: str) -> str | None:
        return self._key if name == "GEMINI_API_KEY" else None

    def set_secret(self, name: str, value: str) -> None:  # noqa: ARG002
        return None


class _FakeStreamResponse:
    def __init__(
        self,
        lines: list[str],
        *,
        status_code: int = 200,
        chunk_delay_s: float = 0.0,
        on_line_yielded: Any = None,
    ) -> None:
        self.status_code = status_code
        self._lines = lines
        self._chunk_delay_s = chunk_delay_s
        self._on_line_yielded = on_line_yielded
        self.headers: dict[str, str] = {}
        self.text = ""

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def iter_lines(self):
        for idx, line in enumerate(self._lines):
            if self._chunk_delay_s > 0:
                time.sleep(self._chunk_delay_s)
            if callable(self._on_line_yielded):
                self._on_line_yielded(idx, line)
            yield line


class _FakePostResponse:
    def __init__(self, body: dict[str, Any], *, status_code: int = 200) -> None:
        self.status_code = status_code
        self._body = body
        self.headers: dict[str, str] = {}
        self.text = json.dumps(body)

    def json(self) -> dict[str, Any]:
        return self._body


class _FakeHttpClient:
    def __init__(
        self,
        *,
        stream_lines: list[str] | None = None,
        stream_delay_s: float = 0.0,
        on_line_yielded: Any = None,
        post_reply: str = "Respuesta completa bloqueante.",
        post_delay_s: float = 0.0,
    ) -> None:
        self.stream_lines = stream_lines if stream_lines is not None else []
        self.stream_delay_s = stream_delay_s
        self.on_line_yielded = on_line_yielded
        self.post_reply = post_reply
        self.post_delay_s = post_delay_s
        self.stream_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeStreamResponse:
        self.stream_calls.append({"method": method, "url": url, **kwargs})
        return _FakeStreamResponse(
            self.stream_lines,
            chunk_delay_s=self.stream_delay_s,
            on_line_yielded=self.on_line_yielded,
        )

    def post(self, url: str, **kwargs: Any) -> _FakePostResponse:
        self.post_calls.append({"url": url, **kwargs})
        if self.post_delay_s > 0:
            time.sleep(self.post_delay_s)
        return _FakePostResponse(
            {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": self.post_reply}],
                    }
                ]
            }
        )


def _seed_cached_whisper_model(hub_root: Path, model_name: str, *, complete: bool = True) -> Path:
    snap = hub_root / f"models--Systran--faster-whisper-{model_name}" / "snapshots" / "rev_v109"
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "config.json").write_text('{"model_type": "whisper"}', encoding="utf-8")
    if complete:
        (snap / "model.bin").write_bytes(b"ct2-model-weights")
    else:
        blobs = snap.parents[1] / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)
        (blobs / "weights.incomplete").write_bytes(b"partial")
    return snap


# ---------------------------------------------------------------------------
# 1. E2E Real SSE Token Streaming -> SkydiveFloatingBarWidget + TTFT + STOP
# ---------------------------------------------------------------------------


def test_v109_e2e_real_sse_streaming_ttft_benchmark_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end SSE streaming:
    GeminiProvider.generate_stream -> ModelRouter.route_text_stream ->
    orchestrator._run_conversational_turn -> event_bus -> SkydiveFloatingBarWidget.
    Verifies progressive 'pam-pam-pam' bubble rendering, sub-blocking TTFT speedup,
    thinkingBudget=0 on flash-lite, clean STOP mid-stream abort, and zero saved screenshots."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    repo = _isolated_repo(tmp_path, "v109_e2e_sse_stream")
    rt = build_runtime(repo, offline=True)
    chunks = ["La ", "luz ", "viaja ", "a ", "300 000 ", "km/s ", "en ", "el vacío."]
    chunk_delay_s = 0.035  # 8 chunks * 35ms = ~280ms full generation

    # --- BEFORE baseline: blocking generate() waits for the entire turn ---
    prov_before = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    prov_before._http_client = _FakeHttpClient(
        post_reply="".join(chunks),
        post_delay_s=len(chunks) * chunk_delay_s,
    )  # type: ignore[assignment]
    t_b0 = time.perf_counter()
    res_before = prov_before.generate("Solo responde: ¿cuál es la velocidad de la luz?")
    ttft_before_ms = (time.perf_counter() - t_b0) * 1000.0
    assert res_before["ok"] is True

    # --- AFTER E2E: SSE streaming wired into real JarvisRuntime + SkydiveFloatingBarWidget ---
    prov_after = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite", metrics=rt.metrics)
    fake_http = _FakeHttpClient(
        stream_lines=[
            _sse_chunk([{"thought": True, "text": "pensamiento interno oculto"}]),
            *[_sse_chunk([{"text": tok}]) for tok in chunks],
            "data: [DONE]",
        ],
        stream_delay_s=chunk_delay_s,
    )
    prov_after._http_client = fake_http  # type: ignore[assignment]

    stream_router = ModelRouter(
        {"gemini": prov_after, "local_offline": LocalHeuristicPlannerProvider()},
        priority=["gemini", "local_offline"],
        offline_only=False,
        metrics=rt.metrics,
        tier_routing={"fast": {"thinking_level": "low", "models": {"gemini": "gemini-3.1-flash-lite"}}},
    )
    rt.config.offline_only = False
    rt.router = stream_router
    rt.orchestrator.router = stream_router
    rt.planner.router = stream_router

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 230.0)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.isVisible() is True
        assert bar.reply_card_visible is False

        t_a0 = time.perf_counter()
        result_box: list[Any] = []
        worker = threading.Thread(
            target=lambda: result_box.append(
                rt.orchestrator.run_mission(
                    UserRequest(
                        text="Solo responde: ¿cuál es la velocidad de la luz?",
                        source="skydive_bar",
                    )
                )
            ),
            daemon=True,
        )
        worker.start()

        ui_snapshots: list[tuple[float, str, bool]] = []
        last_seen_text = ""
        deadline = time.perf_counter() + 4.0
        while (worker.is_alive() or not result_box) and time.perf_counter() < deadline:
            bar.process_pending_events(now=time.perf_counter())
            if bar.reply_card_visible and bar.reply_text and bar.reply_text != last_seen_text:
                last_seen_text = bar.reply_text
                ui_snapshots.append(
                    ((time.perf_counter() - t_a0) * 1000.0, bar.reply_text, bar.streaming_reply_active)
                )
            time.sleep(0.005)
        worker.join(timeout=3.0)
        bar.process_pending_events(now=time.perf_counter())

        assert len(result_box) == 1
        task = result_box[0]
        assert task.status == TaskStatus.SUCCEEDED
        assert task.response_text == "".join(chunks)

        # Verify SSE request used thinkingBudget=0 on flash-lite and skipped thought parts
        assert len(fake_http.stream_calls) == 1
        assert fake_http.stream_calls[0]["url"].endswith("/v1beta/models/gemini-3.1-flash-lite:streamGenerateContent?alt=sse")
        assert fake_http.stream_calls[0]["json"]["generationConfig"] == {
            "temperature": 0.2,
            "thinkingConfig": {"thinkingBudget": 0},
        }
        assert "pensamiento interno" not in bar.reply_text

        # Progressive pam-pam-pam updates landed on the real SkydiveFloatingBarWidget
        assert len(ui_snapshots) >= 4, f"Expected progressive live UI frames, got {ui_snapshots}"
        lengths = [len(txt) for _ts, txt, _s in ui_snapshots]
        assert lengths == sorted(lengths) and lengths[0] < lengths[-1]
        assert any(is_streaming for _ts, _txt, is_streaming in ui_snapshots[:-1])

        # Final bubble state after streaming finishes
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.reply_text == "".join(chunks)
        assert bar.adaptive_card_theme == "dark"

        # TTFT E2E measurement beats blocking full-turn generation decisively
        ttft_after_ms = ui_snapshots[0][0]
        assert ttft_after_ms < ttft_before_ms * 0.5, (
            f"Expected E2E UI TTFT ({ttft_after_ms:.1f}ms) < 50% of blocking TTFT ({ttft_before_ms:.1f}ms)"
        )
        timings = rt.metrics.snapshot().get("timings", {})
        assert "llm.gemini.ttft" in timings
        assert "router.ttft" in timings
        assert "orchestrator.conversation.ttft" in timings

        # --- STOP mid-stream E2E: stops SSE stream + hides bubble + blocks post-STOP chunks ---
        reached_second = threading.Event()
        release_stream = threading.Event()

        def _pause_mid_stream(idx: int, _line: str) -> None:
            if idx == 1:
                reached_second.set()
                release_stream.wait(timeout=2.0)

        prov_after._http_client = _FakeHttpClient(
            stream_lines=[
                _sse_chunk([{"text": "Comienzo "}]),
                _sse_chunk([{"text": "interrumpido "}]),
                _sse_chunk([{"text": "NUNCA_DEBE_APARECER"}]),
            ],
            on_line_yielded=_pause_mid_stream,
        )  # type: ignore[assignment]

        stop_box: list[Any] = []
        stop_worker = threading.Thread(
            target=lambda: stop_box.append(
                rt.orchestrator.run_mission(UserRequest(text="Solo responde: cuenta hasta diez", source="skydive_bar"))
            ),
            daemon=True,
        )
        stop_worker.start()
        assert reached_second.wait(timeout=2.0) is True
        bar.process_pending_events(now=20.0)
        bar._trigger_stop_action()
        bar.process_pending_events(now=20.1)
        release_stream.set()
        stop_worker.join(timeout=3.0)
        bar.process_pending_events(now=20.2)

        assert len(stop_box) == 1
        assert stop_box[0].status == TaskStatus.CANCELLED
        assert bar.live_state == "stopped"
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False
        assert "NUNCA_DEBE_APARECER" not in bar.reply_text
        assert "NUNCA_DEBE_APARECER" not in bar.last_reply_text

        _assert_zero_persisted_screenshots(repo)
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Adaptive Contrast Bubble E2E (Light/Dark, TTL, × Dismiss, v107, STOP)
# ---------------------------------------------------------------------------


def test_v109_e2e_adaptive_contrast_bubble_ttl_dismiss_v107_and_stop_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adaptive black/white streaming bubble on light vs dark backdrop, TTL auto-hide,
    instant × dismiss, strict v107 auto_show_reply_card=False preservation on legacy text,
    and zero popups when stopped or _user_dismissed."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    repo = _isolated_repo(tmp_path, "v109_e2e_adaptive_bubble")
    rt = build_runtime(repo, offline=True)
    lum_state = {"value": 235.0}
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    try:
        assert bar.auto_show_reply_card is False
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.isVisible() is True
        assert bar.height() == bar.COMPACT_HEIGHT

        # 1) Light screen backdrop (lum=235 >= 140) -> dark high-contrast bubble (#0f172a)
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Fondo claro -> burbuja oscura.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=2.0)
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is True
        assert bar.adaptive_card_theme == "dark"
        pm_dark = _render_bar(bar)
        card = bar._card_rect
        dark_lum = _median_surface_luminance(
            pm_dark.toImage(),
            int(card.left() + 14),
            int(card.top() + 8),
            int(card.right() - 28),
            int(card.bottom() - 8),
        )
        assert dark_lum < 45.0

        # 2) Dark screen backdrop (lum=18 < 140) -> white high-contrast bubble (#ffffff)
        lum_state["value"] = 18.0
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Fondo oscuro -> burbuja blanca.", "streaming": False, "live_stream": True},
        )
        bar.process_pending_events(now=3.0)
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.adaptive_card_theme == "light"
        pm_light = _render_bar(bar)
        card_l = bar._card_rect
        light_lum = _median_surface_luminance(
            pm_light.toImage(),
            int(card_l.left() + 14),
            int(card_l.top() + 8),
            int(card_l.right() - 28),
            int(card_l.bottom() - 8),
        )
        assert light_lum > 225.0

        # 3) Auto-hides cleanly after 6.5s TTL
        assert bar.expire_reply_if_needed(now=9.3) is False
        assert bar.reply_card_visible is True
        assert bar.expire_reply_if_needed(now=9.6) is True
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # 4) Instant × dismiss
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Descartar con equis.", "streaming": False, "live_stream": True},
        )
        bar.process_pending_events(now=12.0)
        assert bar.reply_card_visible is True
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._card_dismiss_rect.center()))
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == "Descartar con equis."

        # 5) Legacy non-stream action="text" obeys v107 auto_show_reply_card=False (both direct event & monkeypatched router)
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Evento legado v107.", "streaming": False},
        )
        bar.process_pending_events(now=13.0)
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == "Evento legado v107."

        monkeypatch.setattr(
            rt.router,
            "route_and_generate",
            lambda *_a, **_kw: {"ok": True, "provider": "local_offline", "text": "Respuesta sin stream."},
        )
        legacy_task = rt.orchestrator.run_mission(
            UserRequest(text="¿Cuál es la velocidad de la luz?", source="skydive_bar")
        )
        assert legacy_task.status == TaskStatus.SUCCEEDED
        bar.process_pending_events(now=14.0)
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # 6) NEVER pops open when stopped
        bar._trigger_stop_action()
        bar.process_pending_events(now=15.0)
        assert bar.live_state == "stopped"
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Bloqueado tras STOP.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=15.1)
        assert bar.reply_card_visible is False
        assert bar.streaming_reply_active is False

        # 7) NEVER reopens or pops open when _user_dismissed
        bar.dismiss_bar(reason="user_close")
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Bloqueado tras cierre.", "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=16.0)
        assert bar.isVisible() is False
        assert bar.reply_card_visible is False
    finally:
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Direct On-Screen Writing E2E -> ScreenGuidanceOverlayWidget (< 30 ms)
# ---------------------------------------------------------------------------


def test_v109_e2e_direct_screen_note_fastpath_overlay_clear_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct 'Escribe en la pantalla «Listo para trabajar»' routes zero-LLM ->
    guide_on_screen(preferred_shape='note') -> ScreenGuidanceOverlayWidget adaptive note
    in < 30 ms, 0 clicks, 0 saved screenshots, clears on 'quita las marcas'/Pause/STOP,
    and is strictly blocked after STOP."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    clear_visual_safety_stop()
    clear_visual_pause()

    # Spy all OS mouse/keyboard input calls -> MUST stay 0!
    input_spies: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "wheel": [], "move": [], "drag": []}
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda *a, **kw: input_spies["click"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *a, **kw: input_spies["type"].append((a, kw)) or 0)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *a, **kw: input_spies["hotkey"].append((a, kw)) or True)
    monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *a, **kw: input_spies["wheel"].append((a, kw)) or {"ok": True})
    monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *a, **kw: input_spies["move"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "perform_drag_drop", lambda *a, **kw: input_spies["drag"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    # Mock foreground window/monitor geometry deterministically
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 9501)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Pizarra de Trabajo")
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 80, "y": 60, "w": 1280, "h": 760})
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: 1.0)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
    )

    repo = _isolated_repo(tmp_path, "v109_e2e_screen_note", screen_enabled=True)
    rt = build_runtime(repo, offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True

    capture_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **kw: capture_calls.append(dict(kw)) or {"ok": True, "width": 1920, "height": 1080, "jpeg_bytes": b""},
    )

    llm_calls: list[str] = []
    monkeypatch.setattr(
        rt.router,
        "route_and_generate",
        lambda prompt, **_kw: llm_calls.append(str(prompt)) or {"ok": False, "error": "llm_forbidden"},
    )
    monkeypatch.setattr(
        rt.router,
        "route_text_stream",
        lambda prompt, **_kw: llm_calls.append(str(prompt)) or {"ok": False, "error": "llm_forbidden"},
    )

    lum_state = {"value": 230.0}
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _hwnd: {
            "foreground_hwnd": 9501,
            "foreground_title": "Pizarra de Trabajo",
            "anchor_exists": True,
            "anchor_minimized": False,
            "anchor_rect": {"x": 80, "y": 60, "w": 1280, "h": 760},
        },
        backdrop_luminance_probe=lambda: lum_state["value"],
    )
    bar = SkydiveFloatingBarWidget(rt)
    try:
        # Click-through Win32 contract verified
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, idx: int) -> int:  # noqa: N802
                assert idx == GWL_EXSTYLE
                return 0

            def SetWindowLongPtrW(self, _hwnd: int, _idx: int, style: int) -> int:  # noqa: N802
                return style

        ex = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0x4444)
        assert ex is not None
        assert (ex & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE
        assert bool(ex & WS_EX_TRANSPARENT) and bool(ex & WS_EX_LAYERED) and bool(ex & WS_EX_NOACTIVATE)

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Direct "Escribe en la pantalla «Listo para trabajar»" through full orchestrator -> overlay (< 30 ms!)
        prompt = "Escribe en la pantalla «Listo para trabajar»"
        parsed = parse_screen_guidance_request(prompt)
        assert parsed is not None
        assert parsed["action"] == "show"
        assert parsed["preferred_shape"] == "note"
        assert parsed["text"] == "Listo para trabajar"

        e2e_latencies_ms: list[float] = []
        for idx in range(5):
            t0 = time.perf_counter()
            task = rt.orchestrator.run_mission(UserRequest(text=prompt, source="skydive_bar"))
            overlay.process_pending_events(now=2.0 + idx)
            bar.process_pending_events(now=2.0 + idx)
            pm_dark = _render_overlay(overlay, 1280, 720)
            e2e_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            assert task.status == TaskStatus.SUCCEEDED
            assert task.response_text == "Escribí en pantalla: «Listo para trabajar»."
            assert overlay.has_active_annotations is True
            assert overlay.isVisible() is True
            assert bar.has_active_annotations is True

        med_ms = statistics.median(e2e_latencies_ms)
        assert med_ms < 30.0, f"Direct screen-note E2E median too slow: {med_ms:.2f} ms (all={e2e_latencies_ms})"
        assert llm_calls == []
        assert capture_calls == []
        assert all(len(v) == 0 for v in input_spies.values())

        # Adaptive contrast on whiteboard note: bright screen -> dark box; dark screen -> white box
        nr = overlay.last_note_rect
        assert not nr.isEmpty()
        assert overlay.note_adaptive_theme == "dark"
        dark_lum = _median_surface_luminance(
            pm_dark.toImage(),
            int(nr.left() + 18),
            int(nr.top() + 8),
            int(nr.right() - 14),
            int(nr.bottom() - 8),
        )
        assert dark_lum < 45.0

        lum_state["value"] = 18.0
        pm_light = _render_overlay(overlay, 1280, 720)
        assert overlay.note_adaptive_theme == "light"
        light_lum = _median_surface_luminance(
            pm_light.toImage(),
            int(nr.left() + 18),
            int(nr.top() + 8),
            int(nr.right() - 14),
            int(nr.bottom() - 8),
        )
        assert light_lum > 225.0

        # 2) Clear cleanly via "quita las marcas" through orchestrator
        clear_task = rt.orchestrator.run_mission(UserRequest(text="quita las marcas", source="skydive_bar"))
        overlay.process_pending_events(now=10.0)
        bar.process_pending_events(now=10.0)
        assert clear_task.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert bar.has_active_annotations is False

        # 3) Clear cleanly via Pause
        rt.orchestrator.run_mission(UserRequest(text=prompt, source="skydive_bar"))
        overlay.process_pending_events(now=11.0)
        assert overlay.has_active_annotations is True
        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        overlay.process_pending_events(now=11.1)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "paused"
        rt.event_bus.publish("agent.paused", {"paused": False, "source": "test"})
        overlay.process_pending_events(now=11.2)

        # 4) Clear cleanly via STOP + strictly BLOCKED after STOP
        rt.orchestrator.run_mission(UserRequest(text=prompt, source="skydive_bar"))
        overlay.process_pending_events(now=12.0)
        assert overlay.has_active_annotations is True
        bar._trigger_stop_action()
        trigger_visual_safety_stop(event_bus=rt.event_bus)
        overlay.process_pending_events(now=12.1)
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False

        guide = rt.registry.get("guide_on_screen").handler
        blocked = guide({"action": "show", "preferred_shape": "note", "text": "Listo para trabajar"})
        overlay.process_pending_events(now=12.2)
        assert blocked["ok"] is False
        assert blocked["status"] == "stopped"
        assert blocked["marks_drawn"] == 0
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False

        # 5) Anti-hijack check: Bloc de notas & negations never route to guide_on_screen
        plan_notepad = rt.planner.try_fast_build_plan("t_np", "escribe en el Bloc de notas hola")
        assert plan_notepad is not None and [s.tool_name for s in plan_notepad.steps] == ["operate_desktop_app"]
        plan_neg = rt.planner.try_fast_build_plan("t_neg", "No mires la pantalla ni escribas nada")
        assert plan_neg is not None and plan_neg.steps == []

        _assert_zero_persisted_screenshots(repo)
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bar.close()
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. "ya abre el Google Chrome" + Offline Whisper Base + Hallucinations + Gates
# ---------------------------------------------------------------------------


def test_v109_e2e_chrome_filler_cleanup_offline_whisper_base_and_voice_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'ya abre el Google Chrome' extracts clean 'Google Chrome' without leading filler leakage;
    offline Whisper prefers cached 'base' (zero downloads, local_files_only=True) and filters
    hallucinations while preserving paused/stopped/SpeechPauseTurnGate gates end-to-end."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("NOVA_WHISPER_MODEL", raising=False)
    _app = QApplication.instance() or QApplication([])

    # 1) Leading filler cleanup for Chrome & desktop apps
    assert _extract_clean_desktop_app_name("ya abre el Google Chrome") == "Google Chrome"
    assert _extract_clean_desktop_app_name("oye abre el Spotify") == "Spotify"
    assert _extract_clean_desktop_app_name("por favor abre la Calculadora") == "Calculadora"

    # 2) Offline Whisper selector prefers cached 'base' over 'small'/'tiny' with zero network downloads
    hub_root = tmp_path / "hf_hub"
    _seed_cached_whisper_model(hub_root, "tiny", complete=True)
    _seed_cached_whisper_model(hub_root, "small", complete=True)
    _seed_cached_whisper_model(hub_root, "base", complete=True)
    monkeypatch.setenv("HF_HUB_CACHE", str(hub_root))

    assert resolve_best_cached_whisper_model(cache_root=hub_root) == "base"
    assert FasterWhisperRecognizer().model_size == "base"
    voice_probe = VoiceSubsystem(language="es", prefs_path=tmp_path / "v_probe.json")
    assert voice_probe.stt.model_size == "base"

    # Incomplete 'base' snapshot is skipped in favor of complete 'small'
    hub_inc = tmp_path / "hf_hub_inc"
    _seed_cached_whisper_model(hub_inc, "tiny", complete=True)
    _seed_cached_whisper_model(hub_inc, "small", complete=True)
    _seed_cached_whisper_model(hub_inc, "base", complete=False)
    assert resolve_best_cached_whisper_model(cache_root=hub_inc) == "small"

    # In-process stt_worker.main() verifies local_files_only=True, Spanish initial_prompt, and hallucination filtering
    init_kwargs: list[dict[str, Any]] = []
    transcribe_kwargs: list[dict[str, Any]] = []
    fake_outputs = iter(["Gracias por ver...", "Subtítulos realizados por Amara.org", "ya abre el Google Chrome"])

    class _FakeWhisperModel:
        def __init__(self, model_name: str, **kw: Any) -> None:
            init_kwargs.append({"model_name": model_name, **kw})

        def transcribe(self, _audio: Any, **kw: Any) -> tuple[list[Any], Any]:
            transcribe_kwargs.append(dict(kw))
            return [SimpleNamespace(text=next(fake_outputs, ""))], SimpleNamespace()

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_FakeWhisperModel))
    monkeypatch.setattr(sys, "argv", ["stt_worker.py"])
    pcm_b64 = base64.b64encode(_tone_pcm16(amp=2400, n_samples=16000)).decode("ascii")
    stdin_payload = "\n".join(
        json.dumps({"id": i, "sample_rate": 16000, "language": "es", "pcm": pcm_b64}) for i in (1, 2, 3)
    ) + "\n"
    buf_out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_payload))
    monkeypatch.setattr(sys, "stdout", buf_out)
    assert stt_worker_main() == 0

    worker_lines = [json.loads(ln) for ln in buf_out.getvalue().splitlines() if ln.strip()]
    assert worker_lines[0]["ready"] is True and worker_lines[0]["model"] == "base"
    assert worker_lines[1] == {"id": 1, "text": ""}
    assert worker_lines[2] == {"id": 2, "text": ""}
    assert worker_lines[3] == {"id": 3, "text": "ya abre el Google Chrome"}
    assert init_kwargs[0]["local_files_only"] is True
    assert init_kwargs[0]["model_name"] == "base"
    assert transcribe_kwargs[0]["initial_prompt"] == SPANISH_STT_INITIAL_PROMPT
    assert transcribe_kwargs[0]["beam_size"] == 2
    assert _filter_whisper_hallucination("Suscríbete al canal.") == ""

    # 3) Full E2E LiveVoiceBridge + real JarvisRuntime: hallucination ignored, Chrome & Spotify launched cleanly,
    #    direct screen note via voice fast-path, SSE voice reply (no double publish), and strict paused/stopped gates!
    repo = _isolated_repo(tmp_path, "v109_e2e_voice_chrome", screen_enabled=True)
    rt = build_runtime(repo, offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True

    browser_calls: list[dict[str, Any]] = []
    app_calls: list[dict[str, Any]] = []
    browser_done = threading.Event()
    app_done = threading.Event()

    def _spy_open_browser(args: dict[str, Any]) -> dict[str, Any]:
        browser_calls.append(dict(args))
        browser_done.set()
        return {"ok": True, "verified": True, "url": args.get("url", ""), "browser": "chrome"}

    def _spy_open_or_focus(args: dict[str, Any]) -> dict[str, Any]:
        app_calls.append(dict(args))
        app_done.set()
        return {"ok": True, "verified": True, "app_name": args.get("app_name", ""), "pid_alive": True}

    monkeypatch.setattr(rt.registry.get("open_browser_url"), "handler", _spy_open_browser)
    monkeypatch.setattr(rt.registry.get("open_or_focus_app"), "handler", _spy_open_or_focus)

    # Mock STT outputs for local fallback PCM turns
    stt_queue = iter(
        [
            "Gracias por ver...",
            "ya abre el Google Chrome",
            "ya abre la app Spotify",
            "Escribe en la pantalla «Listo para trabajar»",
        ]
    )
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda _pcm, sample_rate=16000, language="es": next(stt_queue, ""),
    )

    # Mock window context for voice direct screen note
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 9601)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Escritorio")
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 0, "y": 0, "w": 1920, "h": 1080})
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: 1.0)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
    )

    bar_events: list[dict[str, Any]] = []
    guidance_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p or {})))
    rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p or {})))

    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        speech_chunk = _tone_pcm16(amp=2600, n_samples=8000)

        # (a) Hallucination PCM turn -> dropped, 0 dispatch
        bridge.process_local_fallback_pcm(speech_chunk, speech_detected=True, now=10.0, sync=True)
        r_hal = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=10.50, sync=True)
        assert r_hal["dispatched"] is False
        assert browser_calls == [] and app_calls == []

        # (b) "ya abre el Google Chrome" -> launches Chrome cleanly via open_browser_url (no filler leaked)
        bridge.process_local_fallback_pcm(speech_chunk, speech_detected=True, now=20.0, sync=True)
        r_chrome = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=20.50, sync=True)
        assert r_chrome["dispatched"] is True
        assert browser_done.wait(timeout=2.5) is True
        assert len(browser_calls) == 1
        assert browser_calls[0]["url"] == "https://www.google.com"

        # (c) "ya abre la app Spotify" -> clean app_name="Spotify" (no "ya abre" leaked)
        bridge.process_local_fallback_pcm(speech_chunk, speech_detected=True, now=30.0, sync=True)
        r_spot = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=30.50, sync=True)
        assert r_spot["dispatched"] is True
        assert app_done.wait(timeout=2.5) is True
        assert len(app_calls) == 1
        assert app_calls[0]["app_name"] == "Spotify"

        # (d) Spoken "Escribe en la pantalla «Listo para trabajar»" -> direct guide_on_screen fast-path (< 30 ms)
        t_note0 = time.perf_counter()
        bridge.process_local_fallback_pcm(speech_chunk, speech_detected=True, now=40.0, sync=True)
        r_note = bridge.process_local_fallback_pcm(b"\x00" * 640, speech_detected=False, now=40.50, sync=True)
        assert r_note["dispatched"] is True
        assert r_note["route"] == "guide_on_screen"
        assert r_note["preferred_shape"] == "note"
        assert r_note["note_text"] == "Listo para trabajar"
        assert _wait_until(lambda: len(guidance_events) == 1, timeout_s=2.0) is True
        voice_note_ms = (time.perf_counter() - t_note0) * 1000.0
        assert voice_note_ms < 250.0  # thread wake + handler fast-path
        assert guidance_events[0]["annotations"][0]["shape"] == "note"
        assert guidance_events[0]["annotations"][0]["text"] == "Listo para trabajar"

        # (e) SpeechPauseTurnGate mid-sentence buffering preserved
        g1 = bridge.handle_local_fallback_transcript("abre la...", silence_ms=450.0, now=50.0)
        assert g1["dispatched"] is False and g1["decision"] == "buffering"

        # (f) Paused gate strictly blocks dispatch & emits 0 bar popups
        bridge.pause_session(source="ui")
        bar_events.clear()
        p_res = bridge.handle_local_fallback_transcript("ya abre el Google Chrome", now=60.0)
        assert p_res["dispatched"] is False and p_res["action"] == "ignored_while_paused"
        assert bar_events == []

        # (g) Stopped gate strictly blocks dispatch & emits 0 bar popups
        bridge.stop_session(reason="STOP QA", source="ui")
        bar_events.clear()
        s_res = bridge.handle_local_fallback_transcript("Escribe en la pantalla «No debe salir»", now=70.0)
        assert s_res["dispatched"] is False and s_res["action"] == "ignored_while_stopped"
        assert bar_events == []

        _assert_zero_persisted_screenshots(repo)
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bridge.stop()
        rt.shutdown()
