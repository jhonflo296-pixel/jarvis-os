from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
import sqlite3
import statistics
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, UserRequest
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    ScreenGuidanceOverlayWidget,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge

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


def _make_sample_jpeg(size: tuple[int, int] = (1280, 720), rgb: tuple[int, int, int] = (28, 36, 52)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int | None = None,
    height: int | None = None,
    *,
    dpr: float | None = None,
) -> QPixmap:
    w = max(40, int(width if width is not None else overlay.width()))
    h = max(40, int(height if height is not None else overlay.height()))
    pm = QPixmap(w, h)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    overlay.render_annotations(painter, float(w), float(h), dpr=dpr, phase=0.6, draw_progress=1.0)
    painter.end()
    return pm


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.5)
    painter.end()
    return pm


def _tone_pcm16(amp: int = 2200, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr)))) for i in range(n_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None))
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    tc = SimpleNamespace(function_calls=tool_calls) if tool_calls else None
    return SimpleNamespace(
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=tc,
    )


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
    hwnd: int = 4401,
    title: str = "Proyecto.txt - Bloc de notas",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 80, "y": 60, "w": 1200, "h": 800}),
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
    window_title: str = "Proyecto.txt - Bloc de notas",
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    payload_bytes = jpeg_bytes if jpeg_bytes is not None else _make_sample_jpeg((640, 360))

    def _fake_capture(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": True,
            "blocked": False,
            "width": width,
            "height": height,
            "monitor_left": monitor_left,
            "monitor_top": monitor_top,
            "jpeg_bytes": payload_bytes,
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


class _FakeLoopback:
    def __init__(self) -> None:
        self.running = False

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def clear(self) -> None:
        return None

    def pop_frame_nowait(self) -> bytes:
        return b""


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
# 1. E2E Localization (circle/arrow/label), Click-Through, Zero Mutations & Latency Benchmark
# ---------------------------------------------------------------------------


def test_v104_e2e_localize_shapes_click_through_zero_mutations_and_latency_benchmark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full E2E: UserRequest -> Planner (0 LLM calls) -> Orchestrator -> guide_on_screen ->
    agent.guidance -> ScreenGuidanceOverlayWidget + SkydiveFloatingBarWidget + Voice fast-path,
    verifying circle/arrow/label rendering, click-through flags, zero clicks/mutations,
    <50ms warm UIA request-to-mark latency, and simulated VLM fallback benchmark."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=5010,
        title="Informe.txt - Bloc de notas",
        rect={"x": 80, "y": 60, "w": 1280, "h": 820},
        monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        dpi_scale=1.0,
    )
    uia_controls = [
        {"name": "Guardar", "role": "Button", "x_norm": 220, "y_norm": 120, "w_norm": 70, "h_norm": 38},
        {"name": "Enviar", "role": "Button", "x_norm": 780, "y_norm": 860, "w_norm": 75, "h_norm": 40},
        {"name": "Archivo", "role": "MenuItem", "x_norm": 45, "y_norm": 40, "w_norm": 55, "h_norm": 28},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    repo = _isolated_repo(tmp_path, "e2e_localize_shapes")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    capture_calls = _patch_mock_capture(rt, monkeypatch, jpeg_bytes=_make_sample_jpeg((1920, 1080)))
    llm_calls: list[str] = []
    monkeypatch.setattr(
        rt.router,
        "route_and_generate",
        lambda prompt, **_kw: llm_calls.append(prompt) or {"ok": False, "error": "unexpected_llm"},
    )

    win = JarvisMainWindow(rt)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    try:
        win.switch_to_compact(force_skydive=True)
        assert win.isVisible() is False

        # Verify non-blocking click-through attributes & Win32 styles
        overlay = win.guidance_overlay
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowTransparentForInput) is True
        assert overlay.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert overlay.set_interactive(True) is False

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, idx: int) -> int:  # noqa: N802
                assert idx == GWL_EXSTYLE
                return 0x00000100

            def SetWindowLongPtrW(self, _hwnd: int, _idx: int, style: int) -> int:  # noqa: N802
                return style

        ex_style = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0xBEEF)
        assert ex_style is not None
        assert (ex_style & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE
        assert bool(ex_style & WS_EX_TRANSPARENT) is True
        assert bool(ex_style & WS_EX_LAYERED) is True
        assert bool(ex_style & WS_EX_NOACTIVATE) is True

        # 1) Circle via "¿Dónde está el botón Guardar?"
        task_circle = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        win.skydive_bar.process_pending_events(now=1.0)
        assert task_circle.status == TaskStatus.SUCCEEDED
        assert llm_calls == []
        assert capture_calls == []
        assert "Guardar" in task_circle.response_text
        assert overlay.has_active_annotations is True
        assert overlay.active_annotations_count == 1
        assert overlay._annotations[0]["kind"] == "circle"
        assert overlay.isVisible() is True
        assert win.skydive_bar.has_active_annotations is True
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is False
        pm_circle = _render_overlay(overlay, 1920, 1080, dpr=1.0)
        assert pm_circle.toImage().pixelColor(int(overlay._annotations[0]["x"]), int(overlay._annotations[0]["y"])).alpha() == 0

        # 2) Arrow via "Señálame con una flecha el botón Enviar"
        task_arrow = rt.orchestrator.run_mission(
            UserRequest(text="Señálame con una flecha el botón Enviar", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.0)
        win.skydive_bar.process_pending_events(now=2.0)
        assert task_arrow.status == TaskStatus.SUCCEEDED
        assert "una flecha" in task_arrow.response_text.lower()
        assert overlay._annotations[0]["kind"] == "arrow"
        assert overlay._annotations[0]["label"] == "Enviar"
        _render_overlay(overlay, 1920, 1080, dpr=1.0)

        # 3) Label via "Pon una etiqueta en el menú Archivo"
        task_label = rt.orchestrator.run_mission(
            UserRequest(text="Pon una etiqueta en el menú Archivo", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.0)
        win.skydive_bar.process_pending_events(now=3.0)
        assert task_label.status == TaskStatus.SUCCEEDED
        assert "una etiqueta" in task_label.response_text.lower()
        assert overlay._annotations[0]["kind"] == "label"
        assert overlay._annotations[0]["label"] == "Archivo"
        _render_overlay(overlay, 1920, 1080, dpr=1.0)

        # 4) Voice/Skydive overlay fast-path (`submit_text_command`) -> directly draws on overlay bypassing live LLM
        sent_to_live: list[Any] = []
        drawn_ev = threading.Event()
        sub_id = rt.event_bus.subscribe(
            "agent.guidance",
            lambda _t, p: drawn_ev.set() if p.get("action") == "show" else None,
        )
        try:
            class _FakeLive:
                async def send_realtime_input(self, **kwargs: Any) -> None:
                    sent_to_live.append(kwargs)

            async def _run_voice_fast() -> None:
                bridge._loop = asyncio.get_running_loop()
                bridge._send_lock = asyncio.Lock()
                bridge._session = _FakeLive()
                res = bridge.submit_text_command("Señálame con una flecha el botón Enviar")
                assert res["ok"] is True
                assert res["route"] == "guide_on_screen"
                assert res["preferred_shape"] == "arrow"
                assert drawn_ev.wait(timeout=4.0)
                assert sent_to_live == []

            asyncio.run(_run_voice_fast())
        finally:
            bridge._session = None
            rt.event_bus.unsubscribe(sub_id)

        overlay.process_pending_events(now=4.0)
        assert overlay.has_active_annotations is True
        assert overlay._annotations[0]["kind"] == "arrow"

        # 5) End-to-End Request-to-Mark Latency Benchmark (Warm UIA fast-path < 50ms)
        uia_e2e_ms: list[float] = []
        for idx in range(15):
            t0 = time.perf_counter()
            t_run = rt.orchestrator.run_mission(
                UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
            )
            overlay.process_pending_events(now=5.0 + idx * 0.1)
            _render_overlay(overlay, 1920, 1080, dpr=1.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert t_run.status == TaskStatus.SUCCEEDED
            assert overlay.has_active_annotations is True
            uia_e2e_ms.append(elapsed_ms)

        uia_p50 = statistics.median(uia_e2e_ms)
        uia_p95 = sorted(uia_e2e_ms)[int(0.95 * (len(uia_e2e_ms) - 1))]
        assert uia_p50 < 50.0, f"Warm UIA E2E request-to-mark p50 too high: {uia_p50:.2f} ms"
        assert uia_p95 < 50.0, f"Warm UIA E2E request-to-mark p95 too high: {uia_p95:.2f} ms"

        # 6) Simulated VLM Fallback E2E Benchmark (0ms local encode+parse & +80ms simulated cloud RTT)
        rt.config.offline_only = False
        rt.router.offline_only = False
        rt.screen_consent.grant()
        monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-v104-key" if k == "GEMINI_API_KEY" else "")
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

        def _make_vlm_post(sim_rtt_s: float) -> Any:
            def _post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
                if sim_rtt_s > 0:
                    time.sleep(sim_rtt_s)
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "outputs": [
                            {
                                "type": "text",
                                "text": '{"found": true, "confidence": 0.91, "annotations": [{"kind": "circle", "x_norm": 220, "y_norm": 120, "w_norm": 70, "h_norm": 38, "label": "Botón rojo", "confidence": 0.91}]}',
                            }
                        ]
                    },
                )

            return _post

        monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _make_vlm_post(0.0))
        vlm_local_ms: list[float] = []
        for idx in range(5):
            t0 = time.perf_counter()
            t_vlm = rt.orchestrator.run_mission(
                UserRequest(text="Señálame el botón rojo", source="gui", mode=OperatingMode.COPILOT)
            )
            overlay.process_pending_events(now=8.0 + idx * 0.1)
            _render_overlay(overlay, 1920, 1080, dpr=1.0)
            vlm_local_ms.append((time.perf_counter() - t0) * 1000.0)
            assert t_vlm.status == TaskStatus.SUCCEEDED
            assert overlay.has_active_annotations is True
            assert overlay._annotations[0]["localization_source"] == "vlm"

        monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _make_vlm_post(0.080))
        vlm_sim_rtt_ms: list[float] = []
        for idx in range(3):
            t0 = time.perf_counter()
            t_vlm = rt.orchestrator.run_mission(
                UserRequest(text="Señálame el botón rojo", source="gui", mode=OperatingMode.COPILOT)
            )
            overlay.process_pending_events(now=9.0 + idx * 0.1)
            _render_overlay(overlay, 1920, 1080, dpr=1.0)
            vlm_sim_rtt_ms.append((time.perf_counter() - t0) * 1000.0)
            assert t_vlm.status == TaskStatus.SUCCEEDED

        assert statistics.median(vlm_sim_rtt_ms) > uia_p50 + 60.0

        # Strictly ZERO mouse clicks or app mutations across entire E2E run
        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_persisted_screenshots(repo)
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. E2E Uncertain / Missing / Ambiguous Targets -> 0 Marks Drawn & Honest Spanish Reply
# ---------------------------------------------------------------------------


def test_v104_e2e_uncertain_missing_ambiguous_and_low_confidence_draw_zero_marks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E: missing control, ambiguous duplicate controls, and low-confidence VLM MUST draw
    0 marks on ScreenGuidanceOverlayWidget, hide any prior stale mark, and reply honestly in Spanish."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=5020, title="Editor Ambiguo")
    uia_controls = [
        {"name": "Guardar", "role": "Button", "x_norm": 180, "y_norm": 90, "w_norm": 60, "h_norm": 36},
        {"name": "Guardar", "role": "Button", "x_norm": 820, "y_norm": 890, "w_norm": 60, "h_norm": 36},
        {"name": "Cancelar", "role": "Button", "x_norm": 680, "y_norm": 890, "w_norm": 60, "h_norm": 36},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

    repo = _isolated_repo(tmp_path, "e2e_uncertain_targets")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    _patch_mock_capture(rt, monkeypatch)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        overlay = win.guidance_overlay

        # Seed a valid mark first ("Cancelar") so we also prove uncertain follow-ups clear stale marks
        t_seed = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Cancelar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.0)
        win.skydive_bar.process_pending_events(now=1.0)
        assert t_seed.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True

        # 1) Missing target -> 0 marks drawn, honest Spanish reply
        t_missing = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Exportar Holograma?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.0)
        win.skydive_bar.process_pending_events(now=2.0)
        assert t_missing.status == TaskStatus.INTERRUPTED
        assert t_missing.error and t_missing.error.code == "NEEDS_CLARIFICATION"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert win.skydive_bar.has_active_annotations is False
        assert "no marqué" in t_missing.response_text.lower() or "certeza" in t_missing.response_text.lower()

        # 2) Ambiguous tie (two identical "Guardar" controls) -> 0 marks drawn, never points to another control
        t_amb = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.0)
        win.skydive_bar.process_pending_events(now=3.0)
        assert t_amb.status == TaskStatus.INTERRUPTED
        assert t_amb.error and t_amb.error.code == "NEEDS_CLARIFICATION"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert win.skydive_bar.has_active_annotations is False
        assert "no marqué" in t_amb.response_text.lower() or "certeza" in t_amb.response_text.lower()

        # 3) Low-confidence VLM response (0.38 < 0.72) -> 0 marks drawn + voice gate forbids false success claim
        rt.config.offline_only = False
        rt.router.offline_only = False
        rt.screen_consent.grant()
        monkeypatch.setattr(rt.secrets, "get_secret", lambda k: "test-v104-key" if k == "GEMINI_API_KEY" else "")
        monkeypatch.setattr(
            vis_mod._VISION_HTTP,
            "post",
            lambda _u, **_kw: SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "outputs": [
                        {
                            "type": "text",
                            "text": '{"found": true, "confidence": 0.38, "annotations": [{"kind": "circle", "x_norm": 500, "y_norm": 500, "label": "Quizás", "confidence": 0.38}]}',
                        }
                    ]
                },
            ),
        )
        t_low = rt.orchestrator.run_mission(
            UserRequest(text="Señálame el botón verde", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=4.0)
        win.skydive_bar.process_pending_events(now=4.0)
        assert t_low.status == TaskStatus.INTERRUPTED
        assert t_low.error and t_low.error.code == "NEEDS_CLARIFICATION"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert "no marqué" in t_low.response_text.lower() or "certeza" in t_low.response_text.lower()

        # Confirm voice truthful gate on the exact step output forbids claiming a mark was drawn
        raw_step = next(iter(t_low.step_results.values()))
        step_out = raw_step.get("output", raw_step) if isinstance(raw_step, dict) else getattr(raw_step, "output", {})
        gated = LiveVoiceBridge._apply_truthful_verification_gate("guide_on_screen", dict(step_out))
        assert gated["marks_drawn"] == 0
        assert gated["must_report_failure_honestly"] is True
        assert "PROHIBIDO" in gated["verification_directive"]

        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_persisted_screenshots(repo)
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. E2E Clearing Marks (Text, Cloud Button, Pause, STOP) + Window Change/Move Auto-Clear
# ---------------------------------------------------------------------------


def test_v104_e2e_clear_marks_all_paths_and_window_change_move_auto_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E: marks cleared via text command, floating cloud clear button, Pause, STOP,
    and automatically invalidated on foreground window switch, window move/resize, and close."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    app = QApplication.instance() or QApplication([])

    _patch_input_spies(monkeypatch)
    probe_state: dict[str, Any] = {
        "foreground_hwnd": 6100,
        "foreground_title": "Documento - Bloc de notas",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 100, "y": 90, "w": 1000, "h": 700},
    }
    _patch_window_context(
        monkeypatch,
        hwnd=6100,
        title="Documento - Bloc de notas",
        rect=dict(probe_state["anchor_rect"]),
    )
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [{"name": "Guardar", "role": "Button", "x_norm": 200, "y_norm": 100, "w_norm": 65, "h_norm": 36}],
    )

    repo = _isolated_repo(tmp_path, "e2e_clear_and_window")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    capture_calls = _patch_mock_capture(rt, monkeypatch)

    win = JarvisMainWindow(rt)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge
    win.guidance_overlay._window_probe = lambda _hwnd: dict(probe_state)
    win.guidance_overlay.set_ignored_hwnds({99901, 99902})
    try:
        win.switch_to_compact(force_skydive=True)
        overlay = win.guidance_overlay
        bar = win.skydive_bar

        def _draw_mark(ts: float) -> None:
            probe_state.update(
                {
                    "foreground_hwnd": 6100,
                    "foreground_title": "Documento - Bloc de notas",
                    "anchor_exists": True,
                    "anchor_minimized": False,
                    "anchor_rect": {"x": 100, "y": 90, "w": 1000, "h": 700},
                }
            )
            t = rt.orchestrator.run_mission(
                UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
            )
            assert t.status == TaskStatus.SUCCEEDED
            overlay.process_pending_events(now=ts)
            bar.process_pending_events(now=ts)
            assert overlay.has_active_annotations is True
            assert bar.has_active_annotations is True

        # A) Text command ("Quita las marcas") via orchestrator
        _draw_mark(1.0)
        t_clear = rt.orchestrator.run_mission(
            UserRequest(text="Quita las marcas", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.2)
        bar.process_pending_events(now=1.2)
        assert t_clear.status == TaskStatus.SUCCEEDED
        assert t_clear.response_text == "Listo, quité las marcas de la pantalla."
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        # B) Floating cloud 1-click "✕ Marcas" button (collapsed cloud, Mission Center stays hidden!)
        bar.collapse_to_cloud()
        _draw_mark(2.0)
        _render_bar(bar)
        assert bar.is_collapsed is True
        assert bar.clear_marks_btn_rect.isEmpty() is False
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        overlay.process_pending_events(now=2.2)
        bar.process_pending_events(now=2.2)
        assert win.isVisible() is False
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False
        assert bar.clear_marks_btn_rect.isEmpty() is True

        # C) Clicking NOVA's own ignored cloud HWND does NOT falsely clear marks
        _draw_mark(3.0)
        probe_state["foreground_hwnd"] = 99901
        probe_state["foreground_title"] = "NOVA — Skydive Bar"
        assert overlay.check_anchor_validity() is None
        assert overlay.has_active_annotations is True

        # D) Foreground window switch to another app -> auto-clear ("window_changed") + cloud synced
        probe_state["foreground_hwnd"] = 7200
        probe_state["foreground_title"] = "Calculadora"
        assert overlay.check_anchor_validity() == "window_changed"
        bar.process_pending_events(now=3.2)
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "window_changed"
        assert bar.has_active_annotations is False

        # E) Anchored window moved (>12px) -> auto-clear ("window_moved") + cloud synced
        _draw_mark(4.0)
        probe_state["anchor_rect"] = {"x": 165, "y": 90, "w": 1000, "h": 700}
        assert overlay.check_anchor_validity() == "window_moved"
        bar.process_pending_events(now=4.2)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_moved"
        assert bar.has_active_annotations is False

        # F) Anchored window closed -> auto-clear ("window_closed")
        _draw_mark(5.0)
        probe_state["anchor_exists"] = False
        assert overlay.check_anchor_validity() == "window_closed"
        bar.process_pending_events(now=5.2)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_closed"
        assert bar.has_active_annotations is False

        # G) Pause immediately clears marks
        _draw_mark(6.0)
        bridge.pause_session(source="ui")
        overlay.process_pending_events(now=6.2)
        bar.process_pending_events(now=6.2)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False
        bridge.resume_session(source="ui")
        vis_mod.clear_visual_pause()

        # H) STOP immediately clears marks
        _draw_mark(7.0)
        bar._trigger_stop_action()
        app.processEvents()
        overlay.process_pending_events(now=7.2)
        bar.process_pending_events(now=7.2)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        # Zero screen captures performed during warm UIA + clears
        assert capture_calls == []
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. E2E DPI Scaling (125%/150%/200%) & Multi-Monitor (Negative Left & Right Offsets)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "dpi_scale", "monitor_bounds", "mock_screens", "expected_geo", "expected_local_xy"),
    [
        (
            "primary_125",
            1.25,
            {"left": 0, "top": 0, "width": 2400, "height": 1350, "is_primary": True},
            None,
            QRect(0, 0, 1920, 1080),
            (480.0, 270.0),
        ),
        (
            "primary_150",
            1.5,
            {"left": 0, "top": 0, "width": 2880, "height": 1620, "is_primary": True},
            None,
            QRect(0, 0, 1920, 1080),
            (480.0, 270.0),
        ),
        (
            "primary_200",
            2.0,
            {"left": 0, "top": 0, "width": 3840, "height": 2160, "is_primary": True},
            None,
            QRect(0, 0, 1920, 1080),
            (480.0, 270.0),
        ),
        (
            "left_negative_150",
            1.5,
            {"left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
            None,
            QRect(-1280, 0, 1280, 720),
            (320.0, 180.0),
        ),
        (
            "right_offset_125_mixed_dpi",
            1.25,
            {"left": 1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
            (
                _MockScreen(QRect(0, 0, 1920, 1080), 1.0, QRect(0, 0, 3456, 1080)),
                _MockScreen(QRect(1920, 0, 1536, 864), 1.25, QRect(0, 0, 3456, 1080)),
            ),
            QRect(1920, 0, 1536, 864),
            (384.0, 216.0),
        ),
    ],
)
def test_v104_e2e_dpi_scaling_and_multimonitor_negative_and_right_offsets(
    case_name: str,
    dpi_scale: float,
    monitor_bounds: dict[str, Any],
    mock_screens: tuple[_MockScreen, ...] | None,
    expected_geo: QRect,
    expected_local_xy: tuple[float, float],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E: Orchestrator -> guide_on_screen -> agent.guidance -> ScreenGuidanceOverlayWidget
    accurately maps target coordinates across 125%/150%/200% DPI and multi-monitor
    negative-left (-1920..0) and right (1920..3840) offsets with zero drift."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=7700,
        title=f"App - {case_name}",
        rect={
            "x": int(monitor_bounds["left"]) + 50,
            "y": int(monitor_bounds["top"]) + 40,
            "w": 1200,
            "h": 800,
        },
        monitor_rect=monitor_bounds,
        dpi_scale=dpi_scale,
    )
    # Control placed at exact (25%, 25%) of the target monitor (x_norm=250, y_norm=250)
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [{"name": "Guardar", "role": "Button", "x_norm": 250, "y_norm": 250, "w_norm": 80, "h_norm": 40}],
    )
    if mock_screens is not None:
        monkeypatch.setattr(QGuiApplication, "screens", staticmethod(lambda: list(mock_screens)))
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: mock_screens[0]))

    repo = _isolated_repo(tmp_path, f"e2e_dpi_{case_name}")
    rt = build_runtime(repo, offline=True)
    rt.capture.screen_enabled = True
    win = JarvisMainWindow(rt)
    try:
        task = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        assert task.status == TaskStatus.SUCCEEDED
        overlay = win.guidance_overlay
        overlay.process_pending_events(now=1.0)
        assert overlay.has_active_annotations is True
        assert overlay.geometry() == expected_geo

        lx, ly, lw, lh = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=float(overlay.width()),
            view_h=float(overlay.height()),
        )
        assert lx == pytest.approx(expected_local_xy[0], abs=1.5)
        assert ly == pytest.approx(expected_local_xy[1], abs=1.5)
        assert lw > 0 and lh > 0

        # Negative-X monitor annotations have negative physical X; right monitor has X >= 1920
        if monitor_bounds["left"] < 0:
            assert overlay._annotations[0]["x"] < 0
        elif monitor_bounds["left"] >= 1920:
            assert overlay._annotations[0]["x"] >= 1920

        _render_overlay(overlay, overlay.width(), overlay.height(), dpr=dpi_scale)
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 5. E2E Pause & STOP Regressions, Revoked Screen AI Isolation & Zero Persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v104_e2e_pause_stop_regressions_revoked_screen_ai_and_zero_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E regression guard:
    - Pausing clears marks and persists through ambient talking without drawing marks.
    - Resuming pause NEVER reactivates revoked Screen AI (`screen_consent=False`, `capture.screen_enabled=False`).
    - After STOP, asking '¿Dónde está Guardar?' performs ZERO screen capture, ZERO UIA queries,
      draws ZERO marks, and keeps Screen AI revoked (`screen_consent=False`, `capture.screen_enabled=False`).
    - Zero screenshot_b64 / jpeg_bytes persisted in SQLite `missions.state_json` or disk."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    app = QApplication.instance() or QApplication([])

    _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=8100, title="Proyecto.txt - Bloc de notas")
    uia_queries: list[int] = []

    def _spy_uia(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        uia_queries.append(1)
        return [{"name": "Guardar", "role": "Button", "x_norm": 200, "y_norm": 120, "w_norm": 65, "h_norm": 36}]

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", _spy_uia)
    monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (False, ""))

    repo = _isolated_repo(tmp_path, "e2e_pause_stop_regression")
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    capture_calls = _patch_mock_capture(rt, monkeypatch)

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge._loopback = _FakeLoopback()  # type: ignore[assignment]
    rt.live_voice = bridge
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        win.skydive_bar.expand_bar(now=1.0)
        _render_bar(win.skydive_bar)
        overlay = win.guidance_overlay
        bar = win.skydive_bar

        # 1) Draw a mark while active
        t0 = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el botón Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=1.1)
        bar.process_pending_events(now=1.1)
        assert t0.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True
        assert bar.has_active_annotations is True

        # 2) Revoke Screen AI via discreet ⋯ menu ("Desactivar Pantalla IA") / helper, then click Pause -> clears marks!
        menu_actions = {a.text(): a for a in bar.build_context_menu().actions() if a.text()}
        assert "Desactivar Pantalla IA" in menu_actions
        menu_actions["Desactivar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        app.processEvents()
        overlay.process_pending_events(now=1.3)
        bar.process_pending_events(now=1.3)
        assert bridge.voice_control_state == "paused"
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        # 3) While paused, ambient talking + asking "¿Dónde está Guardar?" persist Pause and draw 0 marks
        uia_before_pause_talk = len(uia_queries)
        cap_before_pause_talk = len(capture_calls)
        blocked_paused = bridge.submit_text_command("¿Dónde está Guardar?")
        assert blocked_paused["ok"] is False
        assert blocked_paused["marks_drawn"] == 0
        assert blocked_paused["capture_performed"] is False
        assert bridge.voice_control_state == "paused"

        bridge.running = True
        sent_tool_responses: list[Any] = []

        class _ScriptedPausedTalkSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_tool_responses.extend(function_responses)

            async def receive(self):
                yield _mk_server_msg(in_text="Estoy hablando con un compañero sobre el botón Guardar", turn_complete=True)
                yield _mk_server_msg(in_text="sigue comentando esto con él", turn_complete=True)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(amp=2000, n_samples=1600),
                    out_text="No debería hablar en pausa.",
                )
                yield _mk_server_msg(
                    tool_calls=[
                        SimpleNamespace(id="tc_pause_guide", name="guide_on_screen", args={"action": "show", "goal": "Guardar"})
                    ]
                )
                await asyncio.sleep(0.03)
                assert bridge.voice_control_state == "paused"
                # Explicit voice resume -> lifts pause, MUST NOT reactivate revoked Screen AI!
                yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
                assert bridge.voice_control_state == "listening"
                bridge.running = False

        await bridge._receive_loop(_ScriptedPausedTalkSession(), asyncio.Lock())
        overlay.process_pending_events(now=2.0)
        bar.process_pending_events(now=2.0)
        assert len(uia_queries) == uia_before_pause_talk
        assert len(capture_calls) == cap_before_pause_talk
        assert overlay.has_active_annotations is False
        assert len(sent_tool_responses) == 1
        assert sent_tool_responses[0].response["result"]["blocked"] is True
        # Resuming pause MUST NEVER reactivate revoked Screen AI!
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bar.screen_ai_active is False

        # 4) Explicitly re-enable Screen AI via discreet ⋯ menu / helper, show a mark, then hit STOP!
        vis_mod.clear_visual_pause()
        menu_actions_re = {a.text(): a for a in bar.build_context_menu().actions() if a.text()}
        assert "Activar Pantalla IA" in menu_actions_re
        menu_actions_re["Activar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True

        t_before_stop = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=2.5)
        bar.process_pending_events(now=2.5)
        assert t_before_stop.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True

        # Trigger STOP via floating cloud STOP button
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        app.processEvents()
        overlay.process_pending_events(now=3.0)
        bar.process_pending_events(now=3.0)
        assert bridge.voice_control_state == "stopped"
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 5) After STOP: asking "¿Dónde está Guardar?" performs ZERO capture, ZERO UIA, draws ZERO marks, keeps Screen AI OFF!
        uia_before_stop_ask = len(uia_queries)
        cap_before_stop_ask = len(capture_calls)

        v_after_stop = bridge.submit_text_command("¿Dónde está Guardar?")
        assert v_after_stop["ok"] is False
        assert v_after_stop["blocked"] is True
        assert v_after_stop["state"] == "stopped"
        assert v_after_stop["marks_drawn"] == 0
        assert v_after_stop["capture_performed"] is False

        t_after_stop = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está Guardar?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=3.5)
        bar.process_pending_events(now=3.5)
        assert t_after_stop.status in (TaskStatus.CANCELLED, TaskStatus.FAILED)
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert bar.has_active_annotations is False
        assert len(uia_queries) == uia_before_stop_ask
        assert len(capture_calls) == cap_before_stop_ask
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge.voice_control_state == "stopped"

        # 6) Verify ZERO screenshot_b64 / jpeg_bytes persisted in SQLite `missions.state_json` or disk
        _assert_zero_persisted_screenshots(repo)
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.running = False
        bridge.stop()
        win.close()
        rt.shutdown()
