from __future__ import annotations

import asyncio
import json
import shutil
import statistics
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.guidance_overlay as overlay_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
    classify_passive_utterance,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    dst = tmp_path / name
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", dst / "configs")
    return dst


def _fake_live_server_msg(
    *,
    in_text: str = "",
    out_text: str = "",
    turn_complete: bool = False,
) -> SimpleNamespace:
    in_tr = SimpleNamespace(text=in_text) if in_text else None
    out_tr = SimpleNamespace(text=out_text) if out_text else None
    sc = SimpleNamespace(
        interrupted=False,
        model_turn=None,
        input_transcription=in_tr,
        output_transcription=out_tr,
        turn_complete=turn_complete,
        interaction_status=None,
    )
    return SimpleNamespace(
        server_content=sc,
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        tool_call=None,
    )


class _ScriptedLiveSession:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = list(messages)
        self._served = False

    async def receive(self):
        if self._served:
            return
        self._served = True
        for msg in self._messages:
            yield msg


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int = 1280,
    height: int = 720,
    *,
    dpr: float = 1.0,
    now: float | None = None,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(
        p,
        float(width),
        float(height),
        dpr=dpr,
        phase=0.35,
        draw_progress=1.0,
        now=now,
    )
    p.end()
    return pm


def _median_rgb(img: QImage, rect: QRectF) -> tuple[float, float, float]:
    rs: list[float] = []
    gs: list[float] = []
    bs: list[float] = []
    x0 = max(0, int(rect.left() + 6))
    y0 = max(0, int(rect.top() + 5))
    x1 = min(img.width(), int(rect.right() - 6))
    y1 = min(img.height(), int(rect.bottom() - 5))
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                rs.append(float(c.red()))
                gs.append(float(c.green()))
                bs.append(float(c.blue()))
    assert rs, "Expected opaque painted surface pixels in sampled panel region"
    return (statistics.median(rs), statistics.median(gs), statistics.median(bs))


# ---------------------------------------------------------------------------
# Test 1: Live cursor timer E2E (Voice -> LiveVoiceBridge -> EventBus -> Overlay)
# ---------------------------------------------------------------------------


def test_v113_e2e_live_cursor_timer_voice_to_overlay_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(live_mod, "_get_cursor_pos", lambda: (320, 180))
    monkeypatch.setattr(overlay_mod, "_get_cursor_pos", lambda: (320, 180))

    rt = build_runtime(_isolated_repo(tmp_path, "v113_e2e_timer"), offline=True)
    bridge = LiveVoiceBridge(rt)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        assert overlay.is_click_through is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True

        # 1) Voice command starts live floating cursor timer at mocked (320, 180)
        res_start = bridge.handle_local_fallback_transcript(
            "pon donde tengo el ratón un cronómetro flotante",
            silence_ms=650.0,
        )
        assert res_start["ok"] is True
        assert res_start["action"] == "timer_start"
        assert (res_start["x"], res_start["y"]) == (320, 180)

        overlay.process_pending_events(now=100.0)
        st0 = overlay.timer_state(now=100.0)
        assert st0["active"] is True
        assert st0["running"] is True
        assert st0["paused"] is False
        assert st0["x"] == pytest.approx(320.0)
        assert st0["y"] == pytest.approx(180.0)
        assert st0["formatted"] == "00:00"
        assert overlay.isVisible() is True

        # 2) Deterministic monotonic progression 00:00 -> 00:05 with zero real sleeps
        assert overlay.timer_state(now=105.0)["formatted"] == "00:05"
        _render_overlay(overlay, 1280, 720, dpr=1.0, now=105.0)
        assert not overlay.last_timer_rect.isEmpty()
        assert overlay.last_timer_rect.contains(QPointF(320.0, 180.0))
        assert overlay.last_timer_close_rect.isEmpty()  # Minimalist Skydive style (#387): no visible × button

        # 3) Voice pause freezes stopwatch at 00:05 without tripping global NOVA STOP/Pause
        res_pause = bridge.submit_text_command("para el cronómetro")
        assert res_pause["ok"] is True
        assert res_pause["action"] == "timer_pause"
        assert bridge.voice_control_state == "listening"

        overlay.process_pending_events(now=105.0)
        st_paused = overlay.timer_state(now=125.0)
        assert st_paused["active"] is True
        assert st_paused["running"] is False
        assert st_paused["paused"] is True
        assert st_paused["formatted"] == "00:05"

        # 4) STOP (agent.safety_stop) clears timer immediately
        rt.event_bus.publish("agent.safety_stop", {"source": "e2e_test"})
        overlay.process_pending_events(now=126.0)
        assert overlay.timer_state(now=126.0)["active"] is False
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "safety_stop"
    finally:
        overlay.close()
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 2: Preferred cursor zone + restyling + dual stacked EN/ZH live panels E2E
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v113_e2e_preferred_zone_dual_en_zh_panels_restyle_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    cursor_pos = [420, 260]
    monkeypatch.setattr(live_mod, "_get_cursor_pos", lambda: (cursor_pos[0], cursor_pos[1]))
    monkeypatch.setattr(overlay_mod, "_get_cursor_pos", lambda: (cursor_pos[0], cursor_pos[1]))

    rt = build_runtime(_isolated_repo(tmp_path, "v113_e2e_panels"), offline=True)
    bridge = LiveVoiceBridge(rt)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        # 1) Pin preferred cursor zone via voice -> EventBus -> Overlay
        res_pin = bridge.submit_text_command("ponme todos los mensajes donde tengo el ratón")
        assert res_pin["ok"] is True
        assert res_pin["action"] == "pin_zone"
        overlay.process_pending_events(now=10.0)
        assert overlay.preferred_anchor_pos == (420, 260)

        # 2) Spawn dual stacked EN + ZH panels anchored at pinned cursor zone
        res_dual = bridge.submit_text_command("pon dos paneles de texto, uno en inglés y otro en chino")
        assert res_dual["ok"] is True
        assert bridge._live_translation_panels == ["en", "zh"]
        overlay.process_pending_events(now=11.0)

        init_snaps = overlay.floating_panels_snapshot()
        assert set(init_snaps.keys()) == {"en", "zh"}
        assert init_snaps["en"]["streaming"] is True and init_snaps["en"]["display_text"].endswith("●")
        assert init_snaps["zh"]["streaming"] is True and init_snaps["zh"]["display_text"].endswith("●")

        _render_overlay(overlay, 1280, 720, dpr=1.0, now=11.0)
        r_en_init = overlay.last_panel_rects["en"]
        r_zh_init = overlay.last_panel_rects["zh"]
        assert not r_en_init.isEmpty() and not r_zh_init.isEmpty()
        assert not r_en_init.intersects(r_zh_init)
        assert r_en_init.bottom() <= r_zh_init.top()

        # 3) Speaking streams live text with ● cursor dot (mid-stream) -> finalized text without ● into BOTH panels
        midstream_dots_observed: list[tuple[bool, bool]] = []

        def _fake_route_text(prompt: str, target_lang: str = "en") -> dict[str, Any]:
            if target_lang == "en":
                # Process Phase-1 streaming=True events already published to EventBus before returning Phase-2 text
                overlay.process_pending_events(now=12.0)
                mid = overlay.floating_panels_snapshot()
                midstream_dots_observed.append(
                    (
                        mid["en"]["streaming"] and mid["en"]["display_text"].endswith("●"),
                        mid["zh"]["streaming"] and mid["zh"]["display_text"].endswith("●"),
                    )
                )
                return {"ok": True, "text": "Good evening, welcome to the live showcase."}
            if target_lang == "zh":
                return {"ok": True, "text": "晚上好，欢迎来到实时演示。"}
            return {"ok": True, "text": prompt}

        monkeypatch.setattr(rt.router, "route_text", _fake_route_text, raising=False)
        bridge.running = True
        session = _ScriptedLiveSession(
            [_fake_live_server_msg(in_text="Buenas noches, bienvenidos a la demo en vivo.", turn_complete=True)]
        )
        await bridge._receive_loop(session, asyncio.Lock())
        overlay.process_pending_events(now=13.0)

        assert midstream_dots_observed == [(True, True)]
        done_snaps = overlay.floating_panels_snapshot()
        assert done_snaps["en"]["text"] == "Good evening, welcome to the live showcase."
        assert done_snaps["zh"]["text"] == "晚上好，欢迎来到实时演示。"
        assert done_snaps["en"]["streaming"] is False and "●" not in done_snaps["en"]["display_text"]
        assert done_snaps["zh"]["streaming"] is False and "●" not in done_snaps["zh"]["display_text"]

        # 4) Dynamic restyling ("fondo azul y letra amarilla") preserves translated text & renders blue bg without overlap
        res_style = bridge.submit_text_command("pon el panel con fondo azul y letra amarilla")
        assert res_style["ok"] is True
        assert res_style["action"] == "panel_style"
        overlay.process_pending_events(now=14.0)

        styled = overlay.floating_panels_snapshot()
        assert styled["en"]["text"] == "Good evening, welcome to the live showcase."
        assert styled["zh"]["text"] == "晚上好，欢迎来到实时演示。"
        assert styled["en"]["bg_color"] == "#3b82f6"
        assert styled["en"]["text_color"] == "#facc15"
        assert styled["zh"]["bg_color"] == "#3b82f6"
        assert styled["zh"]["text_color"] == "#facc15"

        pm_styled = _render_overlay(overlay, 1280, 720, dpr=1.0, now=14.0)
        r_en_s = overlay.last_panel_rects["en"]
        r_zh_s = overlay.last_panel_rects["zh"]
        assert not r_en_s.intersects(r_zh_s)
        assert r_en_s.bottom() <= r_zh_s.top()
        r_med, _g_med, b_med = _median_rgb(pm_styled.toImage(), r_en_s)
        assert b_med > r_med + 90.0

        # 5) STOP clears all panels cleanly on BOTH LiveVoiceBridge and ScreenGuidanceOverlayWidget
        bridge.stop_session(reason="e2e_stop", source="ui")
        overlay.process_pending_events(now=15.0)
        assert bridge._live_translation_panels == []
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 3: close_others + direct URL jump + Windows Camera alias + STOP/Pause E2E
# ---------------------------------------------------------------------------


def test_v113_e2e_close_others_direct_url_windows_camera_and_stop_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    rt = build_runtime(_isolated_repo(tmp_path, "v113_e2e_tabs_cam"), offline=True)
    bridge = LiveVoiceBridge(rt)
    try:
        combos: list[str] = []
        launched_uris: list[str] = []
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": True)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Skool - Google Chrome")
        monkeypatch.setattr(wc_mod, "_launch_protocol_uri", lambda uri: launched_uris.append(uri) or True)
        monkeypatch.setattr(vis_mod, "_launch_protocol_uri", lambda uri: launched_uris.append(uri) or True)
        monkeypatch.setattr(wc_mod, "_enum_visible_windows", lambda: [])
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Skool - Google Chrome",
            },
        )

        # 1) Keep first tab (default keep_index=1) and close all others
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["Skool", "YouTube", "Lichess"])
        res_first, _, _ = rt.executor.execute_step(
            task_id="e2e_co1",
            step_id="s1",
            correlation_id="c1",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_first.ok is True and res_first.verified is True
        assert res_first.output["kept_tab"] == "Skool"
        assert res_first.output["closed_count"] == 2
        assert combos == ["ctrl+3", "ctrl+w", "ctrl+2", "ctrl+w"]

        # 2) Keep "Skool" tab by keep_hint when not first
        combos.clear()
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["Gmail", "Skool - Community", "Drive"])
        res_skool, _, _ = rt.executor.execute_step(
            task_id="e2e_co2",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_skool.ok is True and res_skool.verified is True
        assert res_skool.output["kept_tab"] == "Skool - Community"
        assert res_skool.output["closed_count"] == 2
        assert combos == ["ctrl+3", "ctrl+w", "ctrl+1", "ctrl+w"]

        # 3) Refuses missing keep_hint and refuses NOVA own window
        combos.clear()
        res_missing, _, _ = rt.executor.execute_step(
            task_id="e2e_co3",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "NoExiste", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_missing.ok is False and res_missing.verified is False
        assert res_missing.output["closed_count"] == 0
        assert combos == []

        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "NOVA Agent — Skydive")
        res_nova, _, _ = rt.executor.execute_step(
            task_id="e2e_co4",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nova.ok is False and res_nova.output.get("blocked") is True
        assert res_nova.output["closed_count"] == 0
        assert combos == []

        # 4) Fast direct URL resolution (Drive, Lichess, etc.)
        assert vis_mod._resolve_fast_direct_url("abre google drive") == "https://drive.google.com"
        assert vis_mod._resolve_fast_direct_url("juguemos en lichess") == "https://lichess.org"
        assert vis_mod._resolve_fast_direct_url("abre ajedrez") == "https://lichess.org"
        assert vis_mod._resolve_fast_direct_url("abre skydrive") == ""

        # 5) "activa la cámara" dispatches microsoft.windows.camera: via mocked seam
        res_cam = bridge.handle_local_fallback_transcript("activa la cámara", silence_ms=650.0)
        assert res_cam["ok"] is True and res_cam["verified"] is True
        assert res_cam["protocol_uri"] == "microsoft.windows.camera:"
        assert launched_uris == ["microsoft.windows.camera:"]

        # 6) Strictly respects Pause and STOP
        launched_uris.clear()
        bridge.pause_session(source="ui")
        assert bridge.submit_text_command("activa la cámara")["blocked"] is True
        assert launched_uris == []

        bridge.stop_session(reason="e2e_stop", source="ui")
        assert bridge.submit_text_command("activa la cámara")["blocked"] is True
        assert launched_uris == []
        vis_mod.trigger_visual_safety_stop()
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Skool - Google Chrome")
        res_stopped_tabs, _, _ = rt.executor.execute_step(
            task_id="e2e_co5",
            step_id="s1",
            correlation_id="c5",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_others", "keep_hint": "Skool", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_stopped_tabs.ok is False and res_stopped_tabs.output.get("blocked") is True
        assert combos == []
    finally:
        vis_mod.clear_visual_safety_stop()
        vis_mod.clear_visual_pause()
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# Test 4: v112 passive listening coexistence + live prompt/tool budgets
# ---------------------------------------------------------------------------


def test_v113_e2e_passive_listening_coexistence_and_live_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(live_mod, "_get_cursor_pos", lambda: (320, 180))
    monkeypatch.setattr(overlay_mod, "_get_cursor_pos", lambda: (320, 180))

    launched_uris: list[str] = []
    monkeypatch.setattr(wc_mod, "_launch_protocol_uri", lambda uri: launched_uris.append(uri) or True)

    rt = build_runtime(_isolated_repo(tmp_path, "v113_e2e_passive"), offline=True)
    bridge = LiveVoiceBridge(rt)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        bridge.set_passive_listening(True, source="e2e_test")
        assert rt.voice.passive_listening is True

        # 1) Casual Spanish acknowledgment stays completely silent in passive mode
        casual = "si está todo correcto ahí nomás ya"
        cls_casual = classify_passive_utterance(casual, passive_mode=True)
        assert cls_casual["should_respond"] is False

        res_casual = bridge.handle_local_fallback_transcript(casual, silence_ms=700.0)
        assert res_casual["action"] == "ignored_passive_listening"
        assert res_casual["dispatched"] is False
        overlay.process_pending_events(now=50.0)
        assert overlay.timer_state(now=50.0)["active"] is False
        assert overlay.floating_panels_snapshot() == {}
        assert launched_uris == []

        # 2) Actionable timer, panel, tab, and camera commands trigger immediately in passive mode
        for phrase in (
            "pon donde tengo el ratón un cronómetro flotante",
            "pon dos paneles de texto, uno en inglés y otro en chino",
            "cierra todas las pestañas menos la de Skool",
            "activa la cámara",
        ):
            assert classify_passive_utterance(phrase, passive_mode=True)["should_respond"] is True, phrase

        res_t = bridge.handle_local_fallback_transcript("pon donde tengo el ratón un cronómetro flotante", silence_ms=650.0)
        assert res_t["ok"] is True and res_t["action"] == "timer_start"
        overlay.process_pending_events(now=51.0)
        assert overlay.timer_state(now=51.0)["active"] is True

        res_p = bridge.handle_local_fallback_transcript(
            "pon dos paneles de texto, uno en inglés y otro en chino",
            silence_ms=650.0,
        )
        assert res_p["ok"] is True
        overlay.process_pending_events(now=52.0)
        assert set(overlay.floating_panels_snapshot().keys()) == {"en", "zh"}

        res_c = bridge.handle_local_fallback_transcript("activa la cámara", silence_ms=650.0)
        assert res_c["ok"] is True and res_c["protocol_uri"] == "microsoft.windows.camera:"
        assert launched_uris == ["microsoft.windows.camera:"]

        # 3) Live prompt & tool budgets strictly met
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_tools = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
        assert len(raw_tools.encode("utf-8")) < 3940
    finally:
        overlay.close()
        bridge.stop()
        rt.shutdown()
