from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
import sqlite3
import statistics
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _match_guidance_target_in_ocr,
    _match_guidance_target_in_uia,
    _normalize_uia_controls_for_guidance,
    clear_visual_pause,
    clear_visual_safety_stop,
    locate_guidance_targets,
    register_visual_agent_tools,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _tone_pcm16(amp: int = 2000, n_samples: int = 480, freq_hz: float = 440.0, sr: int = 24000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _sample_jpeg(size: tuple[int, int] = (640, 360), rgb: tuple[int, int, int] = (24, 30, 42)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _mk_live_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    model_text: str | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
    top_interaction_status: str | None = None,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None, thought=False))
    if model_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_text, thought=False))
    sc = SimpleNamespace(
        interrupted=interrupted,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        interaction_status=top_interaction_status,
        session_resumption_update=None,
        go_away=None,
        server_content=sc,
        tool_call=None,
    )


class _MockCapture:
    def __init__(
        self,
        *,
        screen_enabled: bool = True,
        window_title: str = "Facebook - Google Chrome",
        monitor_left: int = 0,
        monitor_top: int = 0,
        width: int = 1920,
        height: int = 1080,
        excluded_visible: str | None = None,
    ) -> None:
        self.screen_enabled = screen_enabled
        self.window_title = window_title
        self.last_window_title = window_title
        self.monitor_left = monitor_left
        self.monitor_top = monitor_top
        self.width = width
        self.height = height
        self.excluded_visible = excluded_visible
        self.jpeg_bytes = _sample_jpeg()
        self.capture_calls: list[dict[str, Any]] = []

    def is_window_excluded(self, title: str) -> bool:
        low = str(title or "").lower()
        return any(tok in low for tok in ("keepass", "1password", "bitwarden", "incógnito", "incognito"))

    def _any_visible_excluded_window(self) -> str | None:
        return self.excluded_visible

    def list_monitors(self) -> list[dict[str, Any]]:
        return [
            {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
            {"index": 2, "left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
        ]

    def capture_screen(self, **kwargs: Any) -> dict[str, Any]:
        self.capture_calls.append(dict(kwargs))
        return {
            "ok": True,
            "blocked": False,
            "width": self.width,
            "height": self.height,
            "monitor_left": self.monitor_left,
            "monitor_top": self.monitor_top,
            "jpeg_bytes": self.jpeg_bytes,
            "screen_changed": True,
            "window_title": self.window_title,
        }


class _MockScreen:
    def __init__(self, geo: QRect, dpr: float, virtual_geo: QRect | None = None) -> None:
        self._geo = geo
        self._dpr = dpr
        self._vgeo = virtual_geo or geo

    def geometry(self) -> QRect:
        return self._geo

    def virtualGeometry(self) -> QRect:  # noqa: N802 - Qt API
        return self._vgeo

    def devicePixelRatio(self) -> float:  # noqa: N802 - Qt API
        return self._dpr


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


def _patch_window_ctx(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 9701,
    title: str = "Facebook - Google Chrome",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 0, "y": 0, "w": 1920, "h": 1080}),
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: dpi_scale)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: dict(monitor_rect or {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}),
    )


def _assert_zero_saved_screenshots(root: Path) -> None:
    for ext in ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp"):
        assert list(root.rglob(ext)) == []
    for db_name in ("jarvis.db", "memory.db"):
        for db in root.rglob(db_name):
            conn = sqlite3.connect(db)
            try:
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                for tbl in tables:
                    for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():  # noqa: S608
                        joined = " ".join(str(c) for c in row if c is not None)
                        assert "/9j/" not in joined
                        assert "jpeg_bytes" not in joined
            finally:
                conn.close()


def _build_visual_harness(
    tmp_path: Path,
    *,
    capture: _MockCapture | None = None,
    consent_active: bool = True,
    offline_only: bool = False,
) -> tuple[InMemoryToolRegistry, BoundedEventBus, _MockCapture, ScreenShareConsent, list[dict[str, Any]]]:
    clear_visual_safety_stop()
    clear_visual_pause()
    reg = InMemoryToolRegistry()
    bus = BoundedEventBus()
    guidance_events: list[dict[str, Any]] = []
    bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
    cap = capture or _MockCapture()
    consent = ScreenShareConsent()
    if consent_active:
        consent.grant()
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=offline_only,
        allow_cloud_for_private=False,
        screen_consent=consent,
    )
    perms = PersistentPermissionManager(tmp_path / "permissions.json")
    perms.set_resource_permission("screen", True)
    secrets = SimpleNamespace(get_secret=lambda k: "test-v110-e2e-key" if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
        persistent_permissions=perms,
        decision_router=router,
    )
    return reg, bus, cap, consent, guidance_events


# ---------------------------------------------------------------------------
# E2E Test 1: Live voice "¿Ya terminaste?" -> instant adaptive bubble & zero "Pensando" hang
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("backdrop_lum", "expected_theme"), [(240.0, "dark"), (16.0, "light")])
async def test_v110_e2e_live_voice_ya_terminaste_adaptive_bubble_and_no_pensando_hang(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backdrop_lum: float,
    expected_theme: str,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    repo = _isolated_repo(tmp_path, f"v110_e2e_ya_terminaste_{expected_theme}")
    rt = build_runtime(repo, offline=True)
    rt.voice.set_skydive_silent_mode(False, source="test")

    bar_events: list[dict[str, Any]] = []
    thinking_events: list[dict[str, Any]] = []
    s_bar = rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))
    s_thk = rt.event_bus.subscribe("agent.thinking", lambda _t, p: thinking_events.append(dict(p)))

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: backdrop_lum)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.isVisible() is True
        assert bar.reply_card_visible is False

        class _LiveYaTerminasteStream:
            async def receive(self):
                yield _mk_live_msg(in_text="¿Ya terminaste?")
                # gemini-live-1 sends IN_PROGRESS and NEVER sends IDLE, only turn_complete=True
                yield _mk_live_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                bar.process_pending_events(now=1.1)
                assert bar.live_state == "thinking"
                assert bar.live_state_label == "Pensando"

                yield _mk_live_msg(model_audio=_tone_pcm16(), out_text="Sí, ya ")
                bar.process_pending_events(now=1.15)
                assert bar.reply_card_visible is True
                assert bar.streaming_reply_active is True
                assert bar.live_state == "writing"
                assert bar.adaptive_card_theme == expected_theme
                assert bar.reply_text == "Sí, ya"

                yield _mk_live_msg(model_audio=_tone_pcm16(), out_text="terminé todo lo pendiente.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_LiveYaTerminasteStream(), asyncio.Lock())
        bar.process_pending_events(now=1.25)

        assert bridge._model_thinking is False
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is False
        assert bar.live_state == "reply"
        assert bar.live_state_label == "Listo"
        assert bar.adaptive_card_theme == expected_theme
        assert bar.reply_text == "Sí, ya terminé todo lo pendiente."

        # Verify offscreen paint renders cleanly without errors
        pm = QPixmap(max(320, bar.width()), max(120, bar.height()))
        pm.fill(QColor(0, 0, 0, 0))
        bar.render(pm)
        assert pm.width() > 0 and pm.height() > 0

        stream_evs = [e for e in bar_events if e.get("action") == "text" and e.get("streaming") is True]
        final_evs = [e for e in bar_events if e.get("action") == "text" and e.get("streaming") is False]
        assert len(stream_evs) >= 2
        assert all(e.get("live_stream") is True for e in stream_evs)
        assert len(final_evs) == 1
        assert final_evs[0]["live_stream"] is True
        assert {"active": True} in thinking_events
        assert {"active": False} in thinking_events

        # Auto-expires cleanly after 6.5s TTL -> returns to "Escuchando"
        assert bar.expire_reply_if_needed(now=7.9) is True
        assert bar.reply_card_visible is False
        assert bar.live_state == "listening"

        # Pause suppresses live_stream output completely
        bridge.pause_session(source="ui")
        bar.process_pending_events(now=8.0)
        assert bar.live_state == "paused"
        bridge.running = True

        class _LateWhilePaused:
            async def receive(self):
                yield _mk_live_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                yield _mk_live_msg(out_text="Ignorado en pausa", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_LateWhilePaused(), asyncio.Lock())
        bar.process_pending_events(now=8.2)
        assert bar.reply_card_visible is False
        assert bar.live_state == "paused"

        # STOP + close (_user_dismissed) strictly suppresses reopening & writing
        bridge.stop_session(reason="STOP E2E", source="ui")
        bar.process_pending_events(now=8.3)
        bar.dismiss_bar(reason="user_close")
        bridge.on_bar_dismissed(stopped=True)
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        bridge.running = True

        class _LateAfterStop:
            async def receive(self):
                yield _mk_live_msg(top_interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                yield _mk_live_msg(out_text="Bloqueado tras STOP", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_LateAfterStop(), asyncio.Lock())
        bar.process_pending_events(now=8.5)
        assert bar.isVisible() is False
        assert bar.reply_card_visible is False
        assert bar.live_state == "stopped"
        _assert_zero_saved_screenshots(repo)
    finally:
        rt.event_bus.unsubscribe(s_bar)
        rt.event_bus.unsubscribe(s_thk)
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# E2E Test 2: Anti-YouTube-comments hijacking -> floating bubble + screen note, 0 SendInput
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v110_e2e_no_youtube_comments_hijack_routes_to_screen_overlay_and_keeps_app_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    spies = _patch_input_spies(monkeypatch)
    _patch_window_ctx(monkeypatch, hwnd=9720, title="Avicii & Kygo Mix - YouTube - Google Chrome", dpi_scale=1.0)

    repo = _isolated_repo(tmp_path, "v110_e2e_no_yt_hijack")
    rt = build_runtime(repo, offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)

    executor_calls: list[tuple[str, dict[str, Any]]] = []
    orig_exec_step = rt.executor.execute_step

    def _spy_execute_step(*, tool_name: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        executor_calls.append((tool_name, dict(arguments)))
        if tool_name == "type_instant_message":
            return (
                SimpleNamespace(
                    ok=True,
                    verified=True,
                    output={"ok": True, "verified": True, "typed_chars": len(str(arguments.get("text") or ""))},
                    error=None,
                ),
                None,
                None,
            )
        return orig_exec_step(tool_name=tool_name, arguments=arguments, **kwargs)

    monkeypatch.setattr(rt.executor, "execute_step", _spy_execute_step)

    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 22.0)
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _h: {
            "foreground_hwnd": 9720,
            "foreground_title": "Avicii & Kygo Mix - YouTube - Google Chrome",
            "anchor_exists": True,
            "anchor_minimized": False,
            "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
        },
        backdrop_luminance_probe=lambda _r: 22.0,
    )
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # Case A: "¿De quién es la música? ¿Puedes escribir en la pantalla?" -> reroute to bubble + screen note!
        bridge._last_user_utterance = "¿De quién es la música? ¿Puedes escribir en la pantalla?"
        res_a = await bridge._run_voice_tool_body("type_instant_message", {"text": "Avicii & Kygo", "press_enter": False})
        bar.process_pending_events(now=1.1)
        overlay.process_pending_events(now=1.1)

        assert res_a["ok"] is True
        assert res_a["verified"] is True
        assert res_a["rerouted_to"] == "screen_overlay"
        assert res_a["keystrokes_injected"] is False
        assert res_a["screen_note_shown"] is True
        assert executor_calls == []
        assert spies["type"] == []
        assert bar.reply_card_visible is True
        assert bar.reply_text == "Avicii & Kygo"
        assert bar.adaptive_card_theme == "light"  # dark YouTube backdrop -> white bubble
        assert overlay.has_active_annotations is True
        assert overlay._annotations[0]["shape"] == "note"
        assert "Avicii & Kygo" in str(overlay._annotations[0].get("note") or overlay._annotations[0].get("label") or "")

        # Case B: "No busques en los comentarios, solamente escríbeme" (also via run_jarvis_tool) -> bubble only, 0 keystrokes!
        overlay.clear_guidance(reason="reset")
        bridge._last_user_utterance = "No busques en los comentarios, solamente escríbeme"
        res_b = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "type_instant_message", "arguments": {"text": "Avicii & Kygo Album Style", "press_enter": True}},
        )
        bar.process_pending_events(now=1.3)
        overlay.process_pending_events(now=1.3)

        assert res_b["ok"] is True
        assert res_b["rerouted_to"] == "screen_overlay"
        assert res_b["keystrokes_injected"] is False
        assert res_b["screen_note_shown"] is False
        assert executor_calls == []
        assert spies["type"] == []
        assert bar.reply_card_visible is True
        assert bar.reply_text == "Avicii & Kygo Album Style"
        assert overlay.has_active_annotations is False

        # Case C: Real external-app typing ("Escribe hola en WhatsApp") STILL routes normally to executor!
        bridge._last_user_utterance = "Escribe hola en WhatsApp"
        res_c = await bridge._run_voice_tool_body("type_instant_message", {"text": "hola", "press_enter": False})
        assert res_c["ok"] is True
        assert res_c.get("rerouted_to") is None
        assert len(executor_calls) == 1
        assert executor_calls[0][0] == "type_instant_message"
        assert executor_calls[0][1]["text"] == "hola"
        _assert_zero_saved_screenshots(repo)
    finally:
        bridge.stop()
        overlay.close()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# E2E Test 3: Tight bounding-box precision, VLM snap, anti-wrong-element rejection & find_on_screen
# ---------------------------------------------------------------------------


def test_v110_e2e_tight_bbox_snap_wrong_element_rejection_and_find_on_screen_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    spies = _patch_input_spies(monkeypatch)
    _patch_window_ctx(
        monkeypatch,
        hwnd=9730,
        title="Facebook - Google Chrome",
        rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
        monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        dpi_scale=1.0,
    )

    # Dense sidebar layout: "Inicio" (y=220..240), "Grupos" (y=276..296), "Videos" (y=332..352)
    sidebar_with_grupos = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Inicio", "x": 64, "y": 220, "w": 46, "h": 20},
            {"text": "Grupos", "x": 64, "y": 276, "w": 58, "h": 20},
            {"text": "Videos", "x": 64, "y": 332, "w": 54, "h": 20},
        ],
        "words": [
            {"text": "Inicio", "x": 64, "y": 220, "w": 46, "h": 20},
            {"text": "Grupos", "x": 64, "y": 276, "w": 58, "h": 20},
            {"text": "Videos", "x": 64, "y": 332, "w": 54, "h": 20},
        ],
    }

    reg, bus, cap, _consent, events = _build_visual_harness(tmp_path, consent_active=True, offline_only=False)
    overlay = ScreenGuidanceOverlayWidget(
        SimpleNamespace(event_bus=bus),
        window_probe=lambda _h: {
            "foreground_hwnd": 9730,
            "foreground_title": "Facebook - Google Chrome",
            "anchor_exists": True,
            "anchor_minimized": False,
            "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
        },
    )
    try:
        # 3a) VLM drift over dense sidebar snaps tightly to exact "Grupos" OCR bbox & renders fine tight oval
        #     without encompassing neighbors ("Inicio" or "Videos")!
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
                                    "confidence": 0.92,
                                    "annotations": [
                                        {
                                            "kind": "circle",
                                            "x_norm": 50,
                                            "y_norm": 316,  # drifted right onto "Videos" (y=342)!
                                            "w_norm": 90,
                                            "h_norm": 40,
                                            "label": "Grupos",
                                            "confidence": 0.92,
                                        }
                                    ],
                                }
                            ),
                        }
                    ]
                },
            ),
        )
        loc_snap = locate_guidance_targets(
            _sample_jpeg(),
            1920,
            1080,
            "¿Dónde está Grupos?",
            api_key="test-key",
            ocr_boxes=sidebar_with_grupos,
            dpi_scale=1.0,
        )
        assert loc_snap["ok"] is True and loc_snap["found"] is True
        ann = loc_snap["annotations"][0]
        assert ann["localization_source"] == "vlm+ocr"
        assert ann["bbox"] == [64, 276, 122, 296]

        # Feed snapped annotation through EventBus -> ScreenGuidanceOverlayWidget
        s_primary = _MockScreen(QRect(0, 0, 1920, 1080), 1.0)
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s_primary]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s_primary))
            bus.publish(
                "agent.guidance",
                {
                    "action": "show",
                    "annotations": loc_snap["annotations"],
                    "anchor_hwnd": 9730,
                    "anchor_title": "Facebook - Google Chrome",
                    "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
                    "monitor_index": 1,
                    "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
                    "dpi_scale": 1.0,
                },
            )
            overlay.process_pending_events(now=1.0)
            assert overlay.has_active_annotations is True
            cx, cy, rx, ry, sw = overlay._compute_oval_geometry(overlay._annotations[0])
            assert sw == pytest.approx(2.2, abs=0.05)
            assert cx == pytest.approx(93.0, abs=1.0)
            assert cy == pytest.approx(286.0, abs=1.0)
            # Oval top must stay cleanly below "Inicio" (y=240) and bottom cleanly above "Videos" (y=332)!
            assert (cy - ry) > 240.0
            assert (cy + ry) < 332.0

            # Paint offscreen and confirm stroke ink lands around "Grupos" and ZERO ink over "Videos" row
            pm = QPixmap(1920, 1080)
            pm.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm)
            overlay.render_annotations(p, 1920.0, 1080.0, dpr=1.0, phase=0.2, draw_progress=1.0)
            p.end()
            img = pm.toImage()
            grupos_ink = sum(
                1
                for x in range(52, 136, 2)
                for y in range(264, 308, 2)
                if img.pixelColor(x, y).alpha() > 20
            )
            videos_ink = sum(
                1
                for x in range(64, 118, 2)
                for y in range(334, 354, 2)
                if img.pixelColor(x, y).alpha() > 20
            )
            assert grupos_ink > 15
            assert videos_ink == 0

        # 3b) VLM hallucinating onto "Videos" when asked "¿Dónde está Grupos?" (Grupos absent) ->
        #     REJECTED with 0 marks, needs_clarification=True, and overlay CLEARED!
        sidebar_no_grupos = {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "lines": [
                {"text": "Inicio", "x": 64, "y": 220, "w": 46, "h": 20},
                {"text": "Videos", "x": 64, "y": 332, "w": 54, "h": 20},
            ],
            "words": [
                {"text": "Inicio", "x": 64, "y": 220, "w": 46, "h": 20},
                {"text": "Videos", "x": 64, "y": 332, "w": 54, "h": 20},
            ],
        }
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: sidebar_no_grupos)

        guide = reg.get("guide_on_screen").handler
        res_reject = guide({"query": "Grupos", "goal": "¿Dónde está Grupos?"})
        overlay.process_pending_events(now=2.0)

        assert res_reject["ok"] is True
        assert res_reject["found"] is False
        assert res_reject["needs_clarification"] is True
        assert res_reject["marks_drawn"] == 0
        assert res_reject["annotations"] == []
        assert res_reject["reason"] == "wrong_element_mismatch"
        assert events[-1] == {"action": "clear", "reason": "needs_clarification"}
        assert overlay.has_active_annotations is False

        # 3c) find_on_screen(query="Grupos", highlight=True) enforces tight word-span bounds,
        #     wrong-element rejection, negative multi-monitor + 125% DPI, STOP/Pause, and 0 saved screenshots!
        neg_cap = _MockCapture(
            screen_enabled=True,
            window_title="Facebook - Google Chrome",
            monitor_left=-1920,
            monitor_top=0,
            width=1920,
            height=1080,
        )
        _patch_window_ctx(
            monkeypatch,
            hwnd=9731,
            title="Facebook - Google Chrome",
            rect={"x": -1920, "y": 0, "w": 1920, "h": 1080},
            monitor_rect={"left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
            dpi_scale=1.25,
        )
        reg2, bus2, cap2, _consent2, events2 = _build_visual_harness(tmp_path / "m2", capture=neg_cap)
        ov2 = ScreenGuidanceOverlayWidget(
            SimpleNamespace(event_bus=bus2),
            window_probe=lambda _h: {
                "foreground_hwnd": 9731,
                "foreground_title": "Facebook - Google Chrome",
                "anchor_exists": True,
                "anchor_minimized": False,
                "anchor_rect": {"x": -1920, "y": 0, "w": 1920, "h": 1080},
            },
        )
        try:
            wide_line_ocr = {
                "ok": True,
                "width": 1920,
                "height": 1080,
                "lines": [{"text": "Inicio  Grupos  Videos", "x": 120, "y": 60, "w": 400, "h": 22}],
                "words": [
                    {"text": "Inicio", "x": 120, "y": 60, "w": 50, "h": 20},
                    {"text": "Grupos", "x": 240, "y": 60, "w": 62, "h": 20},
                    {"text": "Videos", "x": 420, "y": 60, "w": 56, "h": 20},
                ],
            }
            monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: wide_line_ocr)
            find_fn = reg2.get("find_on_screen").handler
            r_find = find_fn({"query": "Grupos", "highlight": True, "max_scrolls": 0})
            ov2.process_pending_events(now=3.0)

            assert r_find["ok"] is True and r_find["found"] is True and r_find["highlighted"] is True
            assert r_find["width"] == 62 and r_find["height"] == 20
            assert r_find["px"] == -1920 + 271 and r_find["py"] == 70
            assert events2[-1]["dpi_scale"] == 1.25
            assert events2[-1]["monitor_bounds"] == {"left": -1920, "top": 0, "width": 1920, "height": 1080}
            assert events2[-1]["annotations"][0]["bbox"] == [-1920 + 240, 60, -1920 + 302, 80]
            assert ov2.has_active_annotations is True
            assert ov2.geometry().left() < 0  # mapped onto negative secondary monitor!

            # Wrong element absent -> find_on_screen rejects & clears overlay
            monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: sidebar_no_grupos)
            r_miss = find_fn({"query": "Grupos", "highlight": True, "max_scrolls": 0})
            ov2.process_pending_events(now=3.5)
            assert r_miss["found"] is False and r_miss["highlighted"] is False
            assert ov2.has_active_annotations is False

            # STOP & Pause strictly block capture (0 captures)
            cap2.capture_calls.clear()
            trigger_visual_safety_stop()
            assert find_fn({"query": "Grupos", "highlight": True}).get("stopped_by_user") is True
            clear_visual_safety_stop()
            trigger_visual_pause()
            assert find_fn({"query": "Grupos", "highlight": True}).get("status") == "paused"
            clear_visual_pause()
            assert cap2.capture_calls == []
        finally:
            ov2.close()

        assert all(len(v) == 0 for v in spies.values())
        _assert_zero_saved_screenshots(tmp_path)
    finally:
        overlay.close()


# ---------------------------------------------------------------------------
# E2E Test 4: Latency measurement (live streaming E2E delivery + tight-bbox + overlay paint)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v110_e2e_measure_live_stream_delivery_and_tight_bbox_overlay_latencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v110_e2e_latency")
    rt = build_runtime(repo, offline=True)
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: 230.0)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True

    ov = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=rt.event_bus))
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        # 1) Live streaming E2E delivery latency (publish chunk -> EventBus -> SkydiveFloatingBarWidget render state)
        stream_lat_ms: list[float] = []
        acc = ""
        for idx in range(30):
            acc = f"{acc} palabra{idx}".strip()
            t0 = time.perf_counter()
            bridge._publish_skydive_bar_text(acc, streaming=True, live_stream=True)
            bar.process_pending_events(now=2.0 + idx * 0.01)
            stream_lat_ms.append((time.perf_counter() - t0) * 1000.0)
            assert bar.reply_card_visible is True
            assert bar.streaming_reply_active is True

        # 2) Tight-bbox localization latencies (Tier 1 UIA, Tier 2 OCR word-span, Tier 3 VLM post-snap)
        mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        raw_uia = [
            {"name": "Inicio", "role": "Hyperlink", "rect": {"x": 64, "y": 220, "w": 46, "h": 20}},
            {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 64, "y": 276, "w": 58, "h": 20}},
            {"name": "Videos", "role": "Hyperlink", "rect": {"x": 64, "y": 332, "w": 54, "h": 20}},
            {"name": "Marketplace", "role": "Hyperlink", "rect": {"x": 64, "y": 388, "w": 92, "h": 20}},
        ]
        norm_uia = _normalize_uia_controls_for_guidance(raw_uia, mon)
        ocr_sidebar = {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "lines": [{"text": "Inicio  Grupos  Videos", "x": 64, "y": 276, "w": 360, "h": 20}],
            "words": [
                {"text": "Inicio", "x": 64, "y": 276, "w": 46, "h": 20},
                {"text": "Grupos", "x": 180, "y": 276, "w": 58, "h": 20},
                {"text": "Videos", "x": 310, "y": 276, "w": 54, "h": 20},
            ],
        }
        uia_lat_ms: list[float] = []
        ocr_lat_ms: list[float] = []
        vlm_snap_lat_ms: list[float] = []
        override_vlm = {
            "found": True,
            "confidence": 0.92,
            "annotations": [
                {"kind": "circle", "x_norm": 120, "y_norm": 265, "w_norm": 70, "h_norm": 36, "label": "Grupos", "confidence": 0.92}
            ],
        }
        jpg = _sample_jpeg()
        for _ in range(30):
            t0 = time.perf_counter()
            u_hit = _match_guidance_target_in_uia("Grupos", norm_uia, mon)
            uia_lat_ms.append((time.perf_counter() - t0) * 1000.0)
            assert u_hit["matched"] is True

            t0 = time.perf_counter()
            o_hit = _match_guidance_target_in_ocr("Grupos", ocr_sidebar, 1920, 1080, dpi_scale=1.0)
            ocr_lat_ms.append((time.perf_counter() - t0) * 1000.0)
            assert o_hit["matched"] is True

            t0 = time.perf_counter()
            v_hit = locate_guidance_targets(
                jpg,
                1920,
                1080,
                "Grupos",
                api_key="",
                ocr_boxes=ocr_sidebar,
                override_result=override_vlm,
                dpi_scale=1.0,
            )
            vlm_snap_lat_ms.append((time.perf_counter() - t0) * 1000.0)
            assert v_hit["found"] is True and v_hit["annotations"][0]["bbox"] == [180, 276, 238, 296]

        # 3) Overlay paint latency
        ov.show_guidance(
            [{"shape": "circle", "x": 209, "y": 286, "w": 58, "h": 20, "label": "Grupos"}],
            monitor_bounds=mon,
            dpi_scale=1.0,
            now=5.0,
        )
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        pw = QPainter(pm)
        ov.render_annotations(pw, 1280.0, 720.0, dpr=1.0, phase=0.1, draw_progress=1.0)
        pw.end()
        paint_lat_ms: list[float] = []
        for i in range(30):
            pm.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm)
            t0 = time.perf_counter()
            ov.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.05 * i, draw_progress=1.0)
            paint_lat_ms.append((time.perf_counter() - t0) * 1000.0)
            p.end()

        stream_p50 = statistics.median(stream_lat_ms)
        uia_p50 = statistics.median(uia_lat_ms)
        ocr_p50 = statistics.median(ocr_lat_ms)
        snap_p50 = statistics.median(vlm_snap_lat_ms)
        paint_p50 = statistics.median(paint_lat_ms)
        paint_p95 = sorted(paint_lat_ms)[int(len(paint_lat_ms) * 0.95)]

        print(
            f"[v110-e2e-metrics] stream_p50={stream_p50:.3f}ms "
            f"uia_p50={uia_p50:.3f}ms ocr_p50={ocr_p50:.3f}ms "
            f"vlm_snap_p50={snap_p50:.3f}ms paint_p50={paint_p50:.3f}ms paint_p95={paint_p95:.3f}ms"
        )
        assert stream_p50 < 25.0
        assert uia_p50 < 5.0
        assert ocr_p50 < 5.0
        assert snap_p50 < 10.0
        assert paint_p50 < 1.5
    finally:
        bridge.stop()
        ov.close()
        bar.close()
        rt.shutdown()
