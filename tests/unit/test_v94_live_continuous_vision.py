from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.live_session as live_mod
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)

_FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"a" * 600


def _make_stub_runtime(tmp_path: Path, *, screen_enabled: bool = False) -> Any:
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
                "window_title": "YouTube - Google Chrome",
            },
        ),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v94",
            unsubscribe=lambda *_a, **_kw: None,
            publish=lambda *_a, **_kw: None,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False, allow_cloud_for_private=True),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


def test_v94_screen_boost_interval_and_budgets_intact() -> None:
    assert LiveVoiceBridge.SCREEN_BOOST_INTERVAL_S == pytest.approx(0.85)
    assert LiveVoiceBridge.SKYDIVE_BOOST_INTERVAL_S == pytest.approx(0.65)
    assert LiveVoiceBridge._VISUAL_POST_DONE_DEDUP_WINDOW_S == pytest.approx(3.5)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)


@pytest.mark.asyncio
async def test_stream_screen_boost_960x540_ignores_recent_speech_and_respects_busy_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 100.0}
        real_sleep = asyncio.sleep
        capture_calls: list[tuple[int, int, int, bool]] = []
        sent_frames: list[tuple[float, int, int, int]] = []
        screen_changed_box = {"val": False}
        last_req: dict[str, int] = {"w": 0, "h": 0, "q": 0}
        tick = {"n": 0}

        def _fake_capture(max_w: int, max_h: int, quality: int) -> dict[str, Any]:
            last_req["w"], last_req["h"], last_req["q"] = max_w, max_h, quality
            capture_calls.append((max_w, max_h, quality, screen_changed_box["val"]))
            return {
                "ok": True,
                "width": max_w,
                "height": max_h,
                "jpeg_bytes": _FAKE_JPEG,
                "screen_changed": screen_changed_box["val"],
                "window_title": "YouTube - Google Chrome",
            }

        class _FakeSession:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "video" in kwargs:
                    sent_frames.append((clock["now"], last_req["w"], last_req["h"], last_req["q"]))

        rt.capture.capture_stream_jpeg = _fake_capture
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "YouTube - Google Chrome")
        monkeypatch.setattr(vis_mod, "is_jarvis_own_window", lambda _t: False)

        # Deterministic phased clock driven by each loop sleep
        async def _fake_sleep(dt: float) -> None:
            tick["n"] += 1
            n = tick["n"]
            if n == 1:
                # Phase 1: boost active + user just spoke + model thinking + screen changed
                clock["now"] = 100.75
                bridge._active_visual_boost_until = 120.0
                bridge._last_user_audio_ts = clock["now"]
                bridge._pending_user_speech_since = clock["now"]
                bridge._model_thinking = True
                bridge._model_turn_active = False
                bridge._active_tool_calls = 0
                screen_changed_box["val"] = True
            elif n == 2:
                # Phase 2: boost + unchanged at +2.0s since frame (below 3.0s heartbeat)
                clock["now"] = 102.75
                bridge._last_user_audio_ts = clock["now"]
                bridge._pending_user_speech_since = clock["now"]
                screen_changed_box["val"] = False
            elif n == 3:
                # Phase 3: boost + unchanged at +3.1s since frame (heartbeat >= 3.0s must fire)
                clock["now"] = 103.85
                bridge._last_user_audio_ts = clock["now"]
                bridge._pending_user_speech_since = clock["now"]
                screen_changed_box["val"] = False
            elif n == 4:
                # Phase 4: active visual session continues during tool calls
                clock["now"] = 105.0
                bridge._active_tool_calls = 1
                screen_changed_box["val"] = True
            elif n == 5:
                # Phase 5: active visual session continues during model turn
                clock["now"] = 106.5
                bridge._active_tool_calls = 0
                bridge._model_turn_active = True
                screen_changed_box["val"] = True
            elif n == 6:
                # Phase 6: idle mode MUST still pause when user spoke recently / pending speech
                clock["now"] = 125.0
                rt.voice.set_skydive_silent_mode(False, source="test")
                bridge._active_visual_boost_until = 0.0
                bridge._model_turn_active = False
                bridge._model_thinking = False
                bridge._pending_user_speech_since = clock["now"]
                bridge._last_user_audio_ts = clock["now"]
                screen_changed_box["val"] = True
            elif n == 7:
                # Phase 7: idle mode sends 640x360 q44 once quiet
                clock["now"] = 130.0
                bridge._pending_user_speech_since = None
                bridge._last_user_audio_ts = 125.0
                screen_changed_box["val"] = True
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
            (100.75, 960, 540, 60),  # boost frame despite recent user speech & thinking
            (103.85, 960, 540, 60),  # boost 3.0s heartbeat with screen_changed=False
            (105.0, 960, 540, 60),   # continuous visual stream during tool call
            (106.5, 960, 540, 60),   # continuous visual stream during model turn
            (130.0, 640, 360, 44),   # idle frame once speech quiet
        ]
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_push_fresh_screen_frame_now_after_visual_tool_and_short_suppress_in_skydive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        events: list[str] = []
        cap_args: list[tuple[int, int, int]] = []

        def _fake_capture(max_w: int, max_h: int, quality: int) -> dict[str, Any]:
            cap_args.append((max_w, max_h, quality))
            return {
                "ok": True,
                "width": max_w,
                "height": max_h,
                "jpeg_bytes": _FAKE_JPEG,
                "screen_changed": True,
                "window_title": "YouTube - Google Chrome",
            }

        class _FakeSession:
            async def send_tool_response(self, **_kwargs: Any) -> None:
                events.append("tool_response")

            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "video" in kwargs:
                    events.append("video_frame")

        async def _fake_exec(fc: Any) -> Any:
            return live_mod.types.FunctionResponse(
                id=getattr(fc, "id", None),
                name=fc.name,
                response={"result": {"ok": True, "verified": True, "status": "completed"}},
            )

        rt.capture.capture_stream_jpeg = _fake_capture
        session = _FakeSession()
        bridge.running = True
        bridge._session = session
        monkeypatch.setattr(bridge, "_execute_single_voice_call", _fake_exec)

        # Visual tool pushes a crisp 960x540 q62 frame immediately AFTER send_tool_response
        await bridge._handle_tool_batch(
            session,
            asyncio.Lock(),
            [SimpleNamespace(id="c1", name="operate_screen_and_web", args={"action": "run", "goal": "play video"})],
        )
        assert events == ["tool_response", "video_frame"]
        assert cap_args == [(960, 540, 62)]

        # Non-visual tool must NOT push a fresh frame
        events.clear()
        cap_args.clear()
        await bridge._handle_tool_batch(
            session,
            asyncio.Lock(),
            [SimpleNamespace(id="c2", name="web_search", args={"query": "clima"})],
        )
        assert events == ["tool_response"]
        assert cap_args == []

        # Mismatched session must NOT push a frame
        events.clear()
        bridge._session = object()
        await bridge._handle_tool_batch(
            session,
            asyncio.Lock(),
            [SimpleNamespace(id="c3", name="open_or_focus_app", args={"app_name": "Chrome"})],
        )
        assert events == []  # No data or commands go to a superseded session.
        assert cap_args == []

        # Capture error must be swallowed cleanly without breaking _handle_tool_batch
        events.clear()
        bridge._session = session

        def _boom(_w: int, _h: int, _q: int) -> dict[str, Any]:
            raise RuntimeError("capture failed")

        rt.capture.capture_stream_jpeg = _boom
        await bridge._handle_tool_batch(
            session,
            asyncio.Lock(),
            [SimpleNamespace(id="c4", name="control_chrome_tabs", args={"action": "next"})],
        )
        assert events == ["tool_response"]

        # Post-completed _suppress_screen_until in Skydive mode is <= 0.45s
        clock = {"now": 500.0}
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])

        async def _fake_dispatch(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "visual_decision_verified": True, "status": "completed", "steps_completed": 1}

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)
        bridge._suppress_screen_until = 0.0
        res = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Unmute YouTube"},
        )
        assert res["ok"] is True
        assert (bridge._suppress_screen_until - clock["now"]) <= 0.45

        # Non-Skydive voice mode keeps 1.8s suppress window (preserves v92 contract)
        rt.voice.set_skydive_silent_mode(False, source="test")
        clock["now"] = 510.0
        bridge._suppress_screen_until = 0.0
        res_voice = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Abrir configuración de pantalla"},
        )
        assert res_voice["ok"] is True
        assert (bridge._suppress_screen_until - clock["now"]) == pytest.approx(1.8)
    finally:
        bridge.stop()


def test_inspect_live_screen_hd_attaches_live_audio_and_injects_prompt_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        fake_audio = {
            "ok": True,
            "supported": True,
            "master_volume_pct": 42,
            "master_muted": True,
            "system_peak": 0.0,
            "media_sessions": [],
            "media_muted": True,
            "media_volume_pct": 100,
            "media_peak": 0.0,
            "media_audible": False,
            "error": "",
        }
        fake_audio_mod = ModuleType("jarvis.tools.audio_control")
        fake_audio_mod.probe_windows_audio_state = lambda: fake_audio  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jarvis.tools.audio_control", fake_audio_mod)

        captured_prompts: list[str] = []

        class _FakeResp:
            status_code = 200

            def json(self) -> dict[str, Any]:
                return {
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": "Audio silenciado en pantalla."}],
                        }
                    ]
                }

        class _FakeHttp:
            def post(self, _url: str, headers: Any = None, json: Any = None) -> _FakeResp:  # noqa: ARG002
                parts = json["input"][0]["content"]
                captured_prompts.append(parts[1]["text"])
                return _FakeResp()

            def close(self) -> None:
                pass

        bridge._http_client = _FakeHttp()  # type: ignore[assignment]
        info = bridge._inspect_live_screen_hd("¿Está sonando la música?")
        assert info["ok"] is True
        assert info["live_audio"] == fake_audio
        assert info["visual_analysis"] == "Audio silenciado en pantalla."
        assert len(captured_prompts) == 1
        prompt = captured_prompts[0]
        assert "volumen_sistema=42%" in prompt
        assert "silenciado=True" in prompt
        assert "navegador_emitiendo_audio=False" in prompt
        assert "pico=0.0" in prompt

        # Graceful fallback when probe_windows_audio_state raises
        def _fail_probe() -> dict[str, Any]:
            raise RuntimeError("WASAPI unavailable")

        fake_audio_mod.probe_windows_audio_state = _fail_probe  # type: ignore[attr-defined]
        info_fallback = bridge._inspect_live_screen_hd("¿Qué ves?")
        assert info_fallback["ok"] is True
        assert "live_audio" not in info_fallback
    finally:
        bridge.stop()


def test_is_same_platform_media_goal_deduplicates_mute_unmute_oscillation() -> None:
    same = LiveVoiceBridge._is_same_platform_media_goal
    assert same("Unmute the video on YouTube", "", "Click the mute/unmute button on YouTube", "") is True
    assert same("Mute YouTube", "https://www.youtube.com", "Unmute YouTube", "") is True
    assert same("Sube el volumen en YouTube", "", "Activa el sonido en YouTube", "") is True
    assert same("Silenciar audio en YouTube", "", "Reanudar en YouTube", "") is True
    assert same("Pausar YouTube", "", "Desactiva el silencio en YouTube", "") is True
    assert same("Pause Spotify", "", "Resume Spotify", "") is True

    # Negative guards across different platforms / non-media apps
    assert same("Mute YouTube", "", "Unmute Spotify", "") is False
    assert same("Mute YouTube", "", "Open Gmail inbox", "") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_by", ["offline", "privacy", "screen", "paused", "budget"])
async def test_lab_screen_stream_never_captures_when_policy_blocks(tmp_path: Path, blocked_by: str) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    bridge = LiveVoiceBridge(rt)
    captures, sends = [], []
    rt.capture.capture_stream_jpeg = lambda *_a: captures.append(1) or {"ok": True, "jpeg_bytes": _FAKE_JPEG}
    if blocked_by == "offline":
        rt.router.offline_only = True
    elif blocked_by == "privacy":
        rt.router.allow_cloud_for_private = False
    elif blocked_by == "screen":
        rt.persistent_permissions = SimpleNamespace(is_resource_enabled=lambda _r: False)
    elif blocked_by == "paused":
        rt.perception = SimpleNamespace(context_store=SimpleNamespace(paused=True))
    else:
        rt.router.governor = SimpleNamespace(is_budget_exceeded=lambda: True)
    class Session:
        async def send_realtime_input(self, **kw):
            sends.append(kw)
    try:
        assert not await bridge._push_fresh_screen_frame_now(Session(), asyncio.Lock())
        assert captures == [] and sends == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_lab_screen_revoked_during_capture_is_never_transmitted(tmp_path: Path) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    bridge = LiveVoiceBridge(rt)
    sends = []
    def capture(*_a):
        rt.router.allow_cloud_for_private = False
        return {"ok": True, "jpeg_bytes": _FAKE_JPEG}
    rt.capture.capture_stream_jpeg = capture
    class Session:
        async def send_realtime_input(self, **kw):
            sends.append(kw)
    try:
        assert not await bridge._push_fresh_screen_frame_now(Session(), asyncio.Lock())
        assert sends == []
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_lab_screen_never_waits_behind_audio_send_lock(tmp_path: Path) -> None:
    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    bridge = LiveVoiceBridge(rt)
    captures, sends = [], []
    rt.capture.capture_stream_jpeg = lambda *_a: captures.append(1) or {"ok": True, "jpeg_bytes": _FAKE_JPEG}
    class Session:
        async def send_realtime_input(self, **kw):
            sends.append(kw)
    lock = asyncio.Lock()
    try:
        async with lock:
            assert not await asyncio.wait_for(bridge._push_fresh_screen_frame_now(Session(), lock), timeout=0.25)
        assert captures == [] and sends == []
        assert await bridge._push_fresh_screen_frame_now(Session(), lock)
        assert captures == [1] and len(sends) == 1
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_lab_revoke_then_regrant_discards_frame_captured_under_old_consent(tmp_path: Path) -> None:
    from jarvis.core.router import ModelRouter
    from jarvis.core.screen_consent import ScreenShareConsent

    rt = _make_stub_runtime(tmp_path, screen_enabled=True)
    consent = ScreenShareConsent()
    consent.grant()
    rt.router = ModelRouter({}, priority=[], screen_consent=consent)
    bridge = LiveVoiceBridge(rt)
    sent = []
    def capture(*_a):
        consent.revoke()
        consent.grant()
        return {"ok": True, "jpeg_bytes": _FAKE_JPEG}
    rt.capture.capture_stream_jpeg = capture
    class Session:
        async def send_realtime_input(self, **kw):
            sent.append(kw)
    try:
        assert not await bridge._push_fresh_screen_frame_now(Session(), asyncio.Lock())
        assert sent == []
    finally:
        bridge.stop()
