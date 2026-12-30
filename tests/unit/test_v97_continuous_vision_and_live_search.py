from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.live_session as live_mod
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    _VISUAL_CUE_PHRASE_RE,
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
    _normalize_visual_target_app,
)

_FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"a" * 600


def _make_stub_runtime(tmp_path: Path, *, screen_enabled: bool = True, window_title: str = "Antigravity - Workspace") -> Any:
    vs = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    return SimpleNamespace(
        data_dir=tmp_path,
        voice=vs,
        secrets=SimpleNamespace(get_secret=lambda _k: "fake_key"),
        store=SimpleNamespace(
            query_memory=lambda *_a, **_kw: [],
            format_recent_dialogue_context=lambda **_kw: "",
            append_conversation_turn=lambda **_kw: None,
        ),
        learning=SimpleNamespace(recall_for_prompt=lambda **_kw: []),
        hermes=SimpleNamespace(
            progressive_disclosure_index=lambda **_kw: [],
            profile=SimpleNamespace(compact_summary=lambda **_kw: []),
        ),
        capture=SimpleNamespace(
            screen_enabled=screen_enabled,
            last_window_title="",
            is_window_excluded=lambda _t: False,
            capture_stream_jpeg=lambda _w, _h, _q: {
                "ok": True,
                "width": _w,
                "height": _h,
                "jpeg_bytes": _FAKE_JPEG,
                "screen_changed": False,
                "window_title": window_title,
            },
        ),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v97",
            unsubscribe=lambda *_a, **_kw: None,
            publish=lambda *_a, **_kw: None,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False, allow_cloud_for_private=True),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


def test_v97_skydive_cadence_constants_budgets_and_tool_wiring(tmp_path: Path) -> None:
    assert LiveVoiceBridge.SKYDIVE_IDLE_INTERVAL_S == pytest.approx(1.25)
    assert LiveVoiceBridge.SKYDIVE_MAX_STALE_FRAME_S == pytest.approx(2.5)
    assert LiveVoiceBridge.SCREEN_BOOST_INTERVAL_S == pytest.approx(0.85)
    assert LiveVoiceBridge.SKYDIVE_BOOST_INTERVAL_S == pytest.approx(0.65)
    assert LiveVoiceBridge.SCREEN_IDLE_INTERVAL_S == pytest.approx(3.5)

    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    voice_tool_names = {t.name for t in VOICE_TOOLS}
    assert "find_on_screen" in voice_tool_names
    assert "research_and_prepare_solution" in voice_tool_names

    run_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "run_jarvis_tool")
    assert "find_on_screen" in (run_decl.description or "")
    assert "research_and_prepare_solution" in (run_decl.description or "")

    assert "find_on_screen" in LiveVoiceBridge._VISUAL_BOOST_TOOLS
    assert "find_on_screen" in LiveVoiceBridge._IMMEDIATE_RESPONSE_TOOLS
    assert "research_and_prepare_solution" in LiveVoiceBridge._IMMEDIATE_RESPONSE_TOOLS
    assert "find_on_screen" in LiveVoiceBridge._DELEGATED_EXECUTOR_TOOLS
    assert "research_and_prepare_solution" in LiveVoiceBridge._DELEGATED_EXECUTOR_TOOLS

    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "find_on_screen" in instr
        assert "research_and_prepare_solution" in instr
        assert 'region="sidebar"' in instr
        assert 'target_app="Chrome"' in instr

    rt = _make_stub_runtime(tmp_path)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        sys_txt = bridge._build_live_system_instruction("Richie")
        assert "find_on_screen" in sys_txt
        assert "research_and_prepare_solution" in sys_txt
        assert 'target_app="Chrome"' in sys_txt
    finally:
        bridge.stop()


@pytest.mark.parametrize(
    "phrase",
    [
        "mira acá arriba",
        "busca NOVA AGENT",
        "ves esto",
        "dónde está el chat en la barra lateral",
        "encuentra la opción Dominios abajo",
        "qué ves aquí en pantalla",
    ],
)
def test_v97_visual_cue_phrase_triggers_immediate_boost_and_fresh_frame_signal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phrase: str,
) -> None:
    assert _VISUAL_CUE_PHRASE_RE.search(phrase) is not None
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 200.0}
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        assert bridge._screen_force_push_evt.is_set() is False

        triggered = bridge._maybe_trigger_visual_cue_boost(phrase, duration_s=18.0)
        assert triggered is True
        assert bridge._active_visual_boost_until == pytest.approx(218.0)
        assert bridge._screen_force_push_evt.is_set() is True
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v97_spoken_and_typed_visual_cues_trigger_boost_and_force_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    rt.voice.set_passive_listening(False, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 300.0}
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])

        # Non-visual casual speech does NOT set force push
        assert bridge._maybe_trigger_visual_cue_boost("hola cómo estás hoy") is False
        assert bridge._screen_force_push_evt.is_set() is False

        # Spoken visual cue via _receive_loop triggers 18s boost + force push
        class _FakeSession:
            async def receive(self) -> Any:
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="mira acá arriba en la barra lateral"),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                bridge.running = False

        bridge.running = True
        await bridge._receive_loop(_FakeSession(), asyncio.Lock())
        assert bridge._active_visual_boost_until == pytest.approx(318.0)
        assert bridge._screen_force_push_evt.is_set() is True

        # Typed visual cue via submit_text_command also triggers 18s boost + force push
        bridge._screen_force_push_evt.clear()
        clock["now"] = 350.0
        bridge.submit_text_command("busca NOVA AGENT")
        assert bridge._active_visual_boost_until == pytest.approx(368.0)
        assert bridge._screen_force_push_evt.is_set() is True
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v97_stream_screen_skydive_idle_cadence_stale_keyframe_and_force_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True, window_title="Antigravity - Workspace")
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 100.0}
        real_sleep = asyncio.sleep
        sent_frames: list[tuple[float, int, int, int]] = []
        screen_changed_box = {"val": False}
        title_box = {"val": "Antigravity - Workspace"}
        last_req = {"w": 0, "h": 0, "q": 0}
        tick = {"n": 0}

        def _fake_capture(max_w: int, max_h: int, quality: int) -> dict[str, Any]:
            last_req["w"], last_req["h"], last_req["q"] = max_w, max_h, quality
            return {
                "ok": True,
                "width": max_w,
                "height": max_h,
                "jpeg_bytes": _FAKE_JPEG,
                "screen_changed": screen_changed_box["val"],
                "window_title": title_box["val"],
            }

        class _FakeSession:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "video" in kwargs:
                    sent_frames.append((clock["now"], last_req["w"], last_req["h"], last_req["q"]))

        rt.capture.capture_stream_jpeg = _fake_capture
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: title_box["val"])
        monkeypatch.setattr(vis_mod, "is_jarvis_own_window", lambda t: "nova" in (t or "").lower())

        async def _fake_sleep(dt: float) -> None:
            tick["n"] += 1
            n = tick["n"]
            if n == 1:
                # Skydive idle (not boosted) at +1.30s (>= 1.25s SKYDIVE_IDLE_INTERVAL_S, well below 3.5s)
                clock["now"] = 101.30
                bridge._active_visual_boost_until = 0.0
                screen_changed_box["val"] = True
            elif n == 2:
                # Skydive idle at +2.55s since 101.30 (>= 2.5s SKYDIVE_MAX_STALE_FRAME_S) even with screen_changed=False
                clock["now"] = 103.85
                screen_changed_box["val"] = False
            elif n == 3:
                # Visual cue force-push arrives only +0.2s later -> pushes 960x540 q62 immediately!
                clock["now"] = 104.05
                title_box["val"] = "NOVA — Skydive"  # own window must NOT overwrite _last_non_nova_window_title
                screen_changed_box["val"] = False
                bridge._force_fresh_screen_frame()
            else:
                clock["now"] += dt
                bridge.running = False
            await real_sleep(0)

        monkeypatch.setattr(live_mod.asyncio, "sleep", _fake_sleep)
        bridge.running = True
        bridge._greeting_pending_since = None
        bridge._greeting_spoken = True

        await bridge._stream_screen(_FakeSession(), asyncio.Lock())

        assert sent_frames == [
            (100.0, 768, 432, 54),   # initial connect frame
            (101.30, 960, 540, 60),  # Skydive idle 1.25s cadence frame
            (103.85, 960, 540, 60),  # Skydive 2.5s stale-frame forced keyframe
            (104.05, 960, 540, 62),  # Immediate visual-cue force push frame
        ]
        assert bridge._last_non_nova_window_title == "Antigravity - Workspace"
    finally:
        bridge.stop()


def test_v97_normalize_visual_target_app_prevents_chrome_hijack() -> None:
    # Non-browser desktop app active + goal doesn't mention Chrome/web -> clear target_app to ""
    assert (
        _normalize_visual_target_app(
            "Chrome",
            goal="Click NOVA AGENT en la barra lateral",
            active_window_title="Antigravity - Workspace",
        )
        == ""
    )
    assert (
        _normalize_visual_target_app(
            "chrome.exe",
            goal="Busca la opción Dominios aquí",
            active_window_title="Visual Studio Code",
        )
        == ""
    )
    assert (
        _normalize_visual_target_app(
            "Google Chrome",
            goal="Ordena la columna B",
            active_window_title="Presupuesto.xlsx - Excel",
        )
        == ""
    )

    # Explicit browser/web intent keeps "Chrome"
    assert (
        _normalize_visual_target_app(
            "Chrome",
            goal="Abre YouTube en Chrome",
            active_window_title="Antigravity - Workspace",
        )
        == "Chrome"
    )
    assert (
        _normalize_visual_target_app(
            "Chrome",
            goal="Cambia a la pestaña de Gmail",
            active_window_title="Antigravity - Workspace",
        )
        == "Chrome"
    )
    assert (
        _normalize_visual_target_app(
            "Chrome",
            goal="Abre https://cloudflare.com",
            active_window_title="Antigravity - Workspace",
        )
        == "Chrome"
    )

    # Already inside Chrome or targeting a specific non-Chrome desktop app stays untouched
    assert (
        _normalize_visual_target_app(
            "Chrome",
            goal="Haz clic en el botón Enviar",
            active_window_title="YouTube - Google Chrome",
        )
        == "Chrome"
    )
    assert (
        _normalize_visual_target_app(
            "Excel",
            goal="Ordena la tabla",
            active_window_title="Antigravity - Workspace",
        )
        == "Excel"
    )


@pytest.mark.asyncio
async def test_v97_live_dispatch_sanitizes_chrome_target_and_wires_find_and_research(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path, window_title="Antigravity - Workspace")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        bridge._last_non_nova_window_title = "Antigravity - Workspace"
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "Antigravity - Workspace")

        dispatched: list[tuple[str, dict[str, Any]]] = []

        async def _fake_dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            dispatched.append((name, dict(args)))
            return {"ok": True, "visual_decision_verified": True, "status": "completed", "steps_completed": 1}

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        # 1. Model erroneously emits target_app="Chrome" while user works in Antigravity -> sanitized to ""
        res_op = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Click NOVA AGENT en la barra lateral",
                "target_app": "Chrome",
            },
        )
        assert res_op["ok"] is True
        assert dispatched[-1][0] == "operate_screen_and_web"
        assert dispatched[-1][1]["target_app"] == ""

        # 2. run_jarvis_tool -> find_on_screen maps Spanish direction/region + strips false Chrome target_app
        res_find = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "find_on_screen",
                "query": "NOVA AGENT",
                "direction": "arriba",
                "region": "barra lateral",
                "click_when_found": True,
                "target_app": "Chrome",
            },
        )
        assert res_find["ok"] is True
        assert dispatched[-1][0] == "find_on_screen"
        assert dispatched[-1][1]["query"] == "NOVA AGENT"
        assert dispatched[-1][1]["direction"] == "up"
        assert dispatched[-1][1]["region"] == "sidebar"
        assert dispatched[-1][1]["click_when_found"] is True
        assert dispatched[-1][1]["highlight"] is True
        assert dispatched[-1][1]["target_app"] == ""

        # 3. run_jarvis_tool -> research_and_prepare_solution maps goal/target_app/open_in_chrome/return_to_origin
        res_research = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "research_and_prepare_solution",
                "goal": "Cómo vincular Antigravity con la app de escritorio",
                "target_app": "la app de escritorio de Antigravity",
                "open_in_chrome": True,
            },
        )
        assert res_research["ok"] is True
        assert dispatched[-1][0] == "research_and_prepare_solution"
        assert dispatched[-1][1]["query"] == "Cómo vincular Antigravity con la app de escritorio"
        assert dispatched[-1][1]["target_app"] == "Antigravity"
        assert dispatched[-1][1]["open_in_chrome"] is True
        assert dispatched[-1][1]["return_to_origin"] is True

        # 4. Speculative HUD status labels
        assert bridge._infer_skydive_action_status("find_on_screen", {"query": "NOVA AGENT"}) == "Buscando en pantalla…"
        assert (
            bridge._infer_skydive_action_status("research_and_prepare_solution", {"query": "webhooks"})
            == "Investigando solución…"
        )
    finally:
        bridge.stop()
