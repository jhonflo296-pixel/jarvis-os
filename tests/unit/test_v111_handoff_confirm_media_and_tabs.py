from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    _SKYDIVE_MEDIA_CONTROL_RE,
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
    classify_media_voice_command,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(REPO_ROOT / "configs" / fname, root / "configs" / fname)
    return root


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        self.events.append({"topic": topic, **(payload or {})})

    def subscribe(self, _topic: str, _cb: Any) -> int:
        return 1

    def unsubscribe(self, _sub_id: int) -> None:
        return None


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
    def __init__(self, messages: list[Any], *, delay_s: float = 0.0) -> None:
        self._messages = list(messages)
        self._delay_s = delay_s
        self._delivered = False

    async def receive(self) -> Any:
        if self._delivered:
            return
        self._delivered = True
        for msg in self._messages:
            if self._delay_s > 0.0:
                await asyncio.sleep(self._delay_s)
            yield msg


def _make_stub_bridge(
    tmp_path: Path,
    *,
    silent_mode: bool = True,
    screen_enabled: bool = True,
    grant_screen_consent: bool = True,
    registry: InMemoryToolRegistry | None = None,
) -> tuple[LiveVoiceBridge, SimpleNamespace, _EventCollector, list[str]]:
    bus = _EventCollector()
    orch_stops: list[str] = []
    voice = VoiceSubsystem(
        language="es",
        prefs_path=tmp_path / "voice_prefs.json",
        skydive_silent_mode=silent_mode,
    )
    consent = ScreenShareConsent()
    if grant_screen_consent:
        consent.grant()

    class _FakePerception:
        def __init__(self) -> None:
            self.context_store = SimpleNamespace(paused=False)

        def pause(self) -> None:
            self.context_store.paused = True

        def emergency_stop(self) -> None:
            self.context_store.paused = True

        def resume(self) -> None:
            self.context_store.paused = False

    perc = _FakePerception()
    capture = SimpleNamespace(
        screen_enabled=screen_enabled,
        last_window_title="",
        is_window_excluded=lambda _t: False,
    )
    router = SimpleNamespace(
        offline_only=True,
        allow_cloud_for_private=False,
        screen_consent=consent,
        screen_cloud_allowed=lambda gen=None: consent.is_active(gen) and capture.screen_enabled and not perc.context_store.paused,
        screen_share_generation=lambda: consent.generation,
        governor=None,
    )
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=voice,
        screen_consent=consent,
        perception=perc,
        capture=capture,
        router=router,
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _r: True),
        orchestrator=SimpleNamespace(stop_all=lambda reason="": orch_stops.append(str(reason))),
        session=SimpleNamespace(mode=OperatingMode.OPERATOR),
        registry=registry,
        executor=None,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    return bridge, rt, bus, orch_stops


def _patch_fake_visual_env(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    window_title: str,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"clicks": [], "combos": [], "types": []}
    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda **_kw: True)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 4242)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _h: True)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: window_title)
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", lambda: {"ok": True})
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
# 1. Contextual CAPTCHA handoff (Amazon "I am human") + resume ONLY on "listo"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_captcha_handoff_emits_below_anchor_note_never_clicks_and_resumes_on_listo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v111_captcha"), offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")
    events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("*", lambda topic, payload: events.append({"topic": topic, **dict(payload)}))

    calls = _patch_fake_visual_env(monkeypatch, rt, window_title="Amazon — Verify you are human - Google Chrome")
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        captcha_box = {"x": 760, "y": 410, "w": 320, "h": 92}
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
                        "thought": "Amazon muestra la casilla I am human para verificación.",
                        "avoid_rect": captcha_box,
                    }
                ],
            },
        )

        # 1) Guard NEVER clicks CAPTCHA
        assert res["status"] == "awaiting_user_input"
        assert res["blocker_type"] == "captcha_required"
        assert res["can_resume"] is True
        assert calls["clicks"] == []
        assert res["steps_completed"] == 0

        # 2) Contextual agent.guidance note emitted cleanly BELOW the CAPTCHA box
        guidance_shows = [e for e in events if e["topic"] == "agent.guidance" and e.get("action") == "show"]
        assert len(guidance_shows) >= 1
        g_evt = guidance_shows[-1]
        assert "anchor_rect" not in g_evt  # Inner avoid_rect must NOT masquerade as full HWND window rect
        assert g_evt["avoid_rect"] == captcha_box
        ann = g_evt["annotations"][0]
        assert ann["shape"] == "note"
        assert ann["kind"] == "handoff"
        assert ann["placement"] == "below_anchor"
        assert ann["direct_note"] is True
        assert ann["streaming"] is False
        assert ann["label"] == ""  # No noisy eyebrow / duplicated line 1
        assert ann["avoid_rect"] == captcha_box
        note_top = ann["y"] - ann["h"] / 2.0
        assert note_top >= captcha_box["y"] + captcha_box["h"]

        # 3) Skydive bar receives concise actionable prompt with live_stream=True
        bar_texts = [
            e for e in events
            if e["topic"] == "agent.skydive_bar" and e.get("action") == "text" and e.get("live_stream") is True
        ]
        assert bar_texts
        assert "humano" in bar_texts[-1]["text"].lower() or "captcha" in bar_texts[-1]["text"].lower()

        # 4) Task pill truthfully paused with crisp label
        done_pills = [e for e in events if e["topic"] == "agent.task_pill" and e.get("phase") == "done"]
        assert done_pills
        assert done_pills[-1]["status"] == "paused"
        assert done_pills[-1]["verified"] is False
        assert done_pills[-1]["label"] == "Esperando verificación"

        # 5) Structured _pending_user_handoff recorded; ambient chatter ignored
        assert bridge._pending_user_handoff is not None
        assert bridge._pending_user_handoff["blocker_type"] == "captcha_required"
        assert bridge._classify_pending_handoff_response("qué molesto este captcha") is None
        assert bridge._pending_user_handoff is not None

        # 6) Explicit "listo" clears handoff, clears guidance note, returns resume_note
        resume_trig = bridge._classify_pending_handoff_response("listo")
        assert resume_trig is not None
        assert resume_trig["decision"] == "resume"
        assert resume_trig["blocker_type"] == "captcha_required"
        assert resume_trig["resume_note"]
        assert bridge._pending_user_handoff is None
        assert any(e["topic"] == "agent.guidance" and e.get("action") == "clear" for e in events)

        # Also verify other explicit completion phrases ("ya marqué", "ya está", "continúa")
        for phrase in ("ya marqué", "ya está", "continúa"):
            bridge._pending_user_handoff = {
                "blocker_type": "captcha_required",
                "goal": "Amazon",
                "prompt": "Marca la casilla",
                "created_ts": time.monotonic(),
            }
            trig = bridge._classify_pending_handoff_response(phrase)
            assert trig is not None and trig["decision"] == "resume", phrase
            assert bridge._pending_user_handoff is None

        # 7) Zero screenshots saved on disk
        saved_imgs = list(tmp_path.rglob("*.png")) + list(tmp_path.rglob("*.jpg")) + list(tmp_path.rglob("*.jpeg"))
        assert saved_imgs == []
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 2. Destructive Recycle Bin / "vaciar el basurero" confirmation + cancel/confirm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_empty_trash_confirmation_blocks_cancels_and_requires_explicit_confirmar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # Verify expanded regexes cover all Latin-American Spanish & English Trash phrasings
    for phrase in (
        "vaciar el basurero",
        "vaciar basurero",
        "vaciar la papelera de reciclaje",
        "vaciar papelera",
        "tirar todo lo que está ahí",
        "tirar todo",
        "empty trash",
        "empty the recycle bin",
        "permanently erase",
    ):
        assert vis_mod._IRREVERSIBLE_UI_ACTION_RE.search(phrase), phrase
        assert vis_mod._DESTRUCTIVE_OR_FINANCIAL_CONTEXT_RE.search(phrase), phrase

    rt = build_runtime(_isolated_repo(tmp_path, "v111_trash"), offline=True)
    rt.screen_consent.grant()
    rt.capture.screen_enabled = True
    rt.voice.set_skydive_silent_mode(True, event_bus=None, source="test")
    events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("*", lambda topic, payload: events.append({"topic": topic, **dict(payload)}))

    calls = _patch_fake_visual_env(monkeypatch, rt, window_title="Vaciar el basurero - Papelera de reciclaje")
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    try:
        dialog_box = {"x": 680, "y": 420, "w": 420, "h": 160}
        res = await bridge._run_voice_tool_body(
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
                        "thought": "Pulsar Empty Trash para vaciar el basurero permanentemente.",
                        "avoid_rect": dialog_box,
                    }
                ],
            },
        )

        # 1) Stops BEFORE clicking Empty Trash
        assert res["status"] == "awaiting_user_input"
        assert res["blocker_type"] == "confirmation_required"
        assert calls["clicks"] == []

        # 2) Contextual confirmation note rendered cleanly below dialog
        g_shows = [e for e in events if e["topic"] == "agent.guidance" and e.get("action") == "show"]
        assert g_shows
        assert "anchor_rect" not in g_shows[-1]
        ann = g_shows[-1]["annotations"][0]
        assert ann["shape"] == "note"
        assert ann["kind"] == "confirm"
        assert ann["placement"] == "below_anchor"
        assert ann["avoid_rect"] == dialog_box
        assert ann["direct_note"] is True
        assert ann["streaming"] is False
        assert ann["label"] == ""
        assert (ann["y"] - ann["h"] / 2.0) >= dialog_box["y"] + dialog_box["h"]

        # 3) Running pill used crisp 2-4 word label; paused pill says "Confirmar acción"
        run_pills = [e for e in events if e["topic"] == "agent.task_pill" and e.get("phase") == "running"]
        done_pills = [e for e in events if e["topic"] == "agent.task_pill" and e.get("phase") == "done"]
        assert run_pills and run_pills[-1]["label"] == "Vaciar el basurero"
        assert done_pills and done_pills[-1]["status"] == "paused"
        assert done_pills[-1]["label"] == "Confirmar acción"

        # 4) Ambient chatter / vague "listo" MUST NOT confirm a destructive confirmation_required!
        assert bridge._pending_user_handoff is not None
        for non_confirm in ("ah sí, qué bien", "listo", "ok", "bueno veamos"):
            assert bridge._classify_pending_handoff_response(non_confirm) is None, non_confirm
            assert bridge._pending_user_handoff is not None

        # 5) Saying "cancelar" cancels cleanly without clicking confirm & without locking NOVA into stopped
        events.clear()
        cancel_out = bridge.submit_text_command("cancelar", source="voice_local_fallback")
        assert cancel_out["ok"] is True
        assert cancel_out["decision"] == "cancel"
        assert cancel_out["cancelled"] is True
        assert bridge._pending_user_handoff is None
        assert bridge.voice_control_state == "listening"
        assert calls["clicks"] == []
        assert any(e["topic"] == "agent.guidance" and e.get("action") == "clear" for e in events)
        assert any(
            e["topic"] == "agent.task_pill" and e.get("phase") == "done" and e.get("status") == "cancelled"
            for e in events
        )

        # Also test "no" and "mejor no"
        for cancel_phrase in ("no", "mejor no"):
            bridge._pending_user_handoff = {
                "blocker_type": "confirmation_required",
                "goal": "Vaciar el basurero",
                "prompt": "¿Confirmas?",
                "task_id": "t_trash",
                "created_ts": time.monotonic(),
            }
            c_res = bridge.submit_text_command(cancel_phrase, source="skydive_composer")
            assert c_res["decision"] == "cancel" and c_res["cancelled"] is True, cancel_phrase
            assert bridge._pending_user_handoff is None

        # 6) Explicit "confirmar" / "sí, confirmo" / "sí, confirma" authorizes resume cleanly
        for confirm_phrase in ("confirmar", "sí, confirmo", "sí, confirma"):
            bridge._pending_user_handoff = {
                "blocker_type": "confirmation_required",
                "goal": "Vaciar el basurero",
                "prompt": "¿Confirmas vaciar el basurero?",
                "task_id": "t_trash_ok",
                "created_ts": time.monotonic(),
            }
            ok_res = bridge.submit_text_command(confirm_phrase, source="skydive_composer")
            assert ok_res["ok"] is True
            assert ok_res["decision"] == "resume"
            assert ok_res["confirmed_by_user"] is True
            assert ok_res["resume_note"]
            assert bridge._pending_user_handoff is None

        # Verify local fallback preserves handoff_decision cleanly
        bridge._pending_user_handoff = {
            "blocker_type": "confirmation_required",
            "goal": "Vaciar el basurero",
            "prompt": "¿Confirmas vaciar el basurero?",
            "task_id": "t_trash_fb",
            "created_ts": time.monotonic(),
        }
        fb_res = bridge.handle_local_fallback_transcript("confirmar", silence_ms=600.0, now=15.0)
        assert fb_res["ok"] is True
        assert fb_res["handoff_decision"] == "resume"
        assert fb_res["confirmed_by_user"] is True
        assert bridge._pending_user_handoff is None

        # 7) _publish_contextual_handoff_note respects visual pause & safety stop
        vis_mod.trigger_visual_pause(event_bus=None)
        try:
            blocked_bus = _EventCollector()
            assert vis_mod._publish_contextual_handoff_note(
                blocked_bus,
                blocker_type="captcha_required",
                prompt_text="No debe emitirse en pausa",
            ) is None
            assert blocked_bus.events == []
        finally:
            vis_mod.clear_visual_pause()

        vis_mod.trigger_visual_safety_stop(event_bus=None)
        try:
            blocked_bus2 = _EventCollector()
            assert vis_mod._publish_contextual_handoff_note(
                blocked_bus2,
                blocker_type="confirmation_required",
                prompt_text="No debe emitirse en STOP",
            ) is None
            assert blocked_bus2.events == []
        finally:
            vis_mod.clear_visual_safety_stop()
    finally:
        bridge.stop()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Instant Media Transport Control WITHOUT False Global STOP / PAUSE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v111_instant_media_control_never_trips_stop_while_standalone_stop_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    dispatched_vks: list[int] = []
    monkeypatch.setattr(wc_mod, "_dispatch_media_vk", lambda vk: dispatched_vks.append(int(vk)) or True)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True})
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)

    # 1) Direct send_media_key VK mapping
    r_pp = wc_mod.send_media_key("play_pause")
    r_st = wc_mod.send_media_key("stop")
    r_nx = wc_mod.send_media_key("next")
    r_pr = wc_mod.send_media_key("prev")
    r_bad = wc_mod.send_media_key("volume_turbo_invalid")
    assert r_pp["ok"] is True and r_pp["vk"] == 0xB3
    assert r_st["ok"] is True and r_st["vk"] == 0xB2
    assert r_nx["ok"] is True and r_nx["vk"] == 0xB0
    assert r_pr["ok"] is True and r_pr["vk"] == 0xB1
    assert r_bad["ok"] is False and r_bad["verified"] is False
    assert dispatched_vks == [0xB3, 0xB2, 0xB0, 0xB1]
    dispatched_vks.clear()

    # 2) Classifier regex matrix
    assert _SKYDIVE_MEDIA_CONTROL_RE.match("Para la canción")
    assert classify_media_voice_command("Para la canción") == "play_pause"
    assert classify_media_voice_command("Para la música") == "play_pause"
    assert classify_media_voice_command("Pausa la canción") == "play_pause"
    assert classify_media_voice_command("Pausa la música") == "play_pause"
    assert classify_media_voice_command("Detén la música") == "play_pause"
    assert classify_media_voice_command("Detén la canción") == "play_pause"
    assert classify_media_voice_command("Reanuda la música") == "play_pause"
    assert classify_media_voice_command("Siguiente canción") == "next"
    assert classify_media_voice_command("Canción anterior") == "prev"
    for ctrl in ("Para", "Detente", "Stop", "Pausa", "Pausa la tarea"):
        assert classify_media_voice_command(ctrl) is None, ctrl

    bridge, _rt, bus, orch_stops = _make_stub_bridge(tmp_path)
    bridge.running = True
    try:
        # 3) Tool wiring via control_laptop_system
        c_pp = await bridge._run_voice_tool_body("control_laptop_system", {"action": "media_play_pause"})
        c_nx = await bridge._run_voice_tool_body("control_laptop_system", {"action": "media_next"})
        c_pr = await bridge._run_voice_tool_body("control_laptop_system", {"action": "media_prev"})
        c_st = await bridge._run_voice_tool_body("control_laptop_system", {"action": "media_stop"})
        assert all(x["ok"] and x["verified"] for x in (c_pp, c_nx, c_pr, c_st))
        assert dispatched_vks == [0xB3, 0xB0, 0xB1, 0xB2]
        dispatched_vks.clear()

        # 4) Voice/composer phrases pause media instantly (<20 ms) while voice_control_state stays "listening"
        t0 = time.perf_counter()
        res_m1 = bridge.submit_text_command("Para la canción", source="skydive_composer")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res_m1["ok"] is True
        assert res_m1["media_action"] == "play_pause"
        assert bridge.voice_control_state == "listening"
        assert elapsed_ms < 20.0
        assert dispatched_vks == [0xB3]

        res_m2 = bridge.handle_local_fallback_transcript("Pausa la música", silence_ms=600.0, now=10.0)
        assert res_m2["ok"] is True and res_m2["dispatched"] is True
        assert bridge.voice_control_state == "listening"

        res_m3 = bridge.handle_local_fallback_transcript("Siguiente canción", silence_ms=600.0, now=12.0)
        assert res_m3["ok"] is True and res_m3["dispatched"] is True
        assert bridge.voice_control_state == "listening"
        assert dispatched_vks == [0xB3, 0xB3, 0xB0]
        assert orch_stops == []
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)
        assert not any(e["topic"] == "agent.paused" for e in bus.events)

        # 5) Streamed STT: "Para" chunk followed by " la canción" chunk MUST NOT trip global STOP!
        dispatched_vks.clear()
        sess_stream = _ScriptedLiveSession(
            [
                _mk_server_msg(in_text="Para"),
                _mk_server_msg(in_text=" la canción", turn_complete=True),
                _mk_server_msg(in_text="Pausa"),
                _mk_server_msg(in_text=" la música", turn_complete=True),
            ]
        )
        await bridge._receive_loop(sess_stream, asyncio.Lock())
        assert bridge.voice_control_state == "listening"
        assert dispatched_vks == [0xB3, 0xB3]
        assert orch_stops == []
        assert not any(e["topic"] == "agent.safety_stop" for e in bus.events)

        # 6) Standalone "Pausa" STILL transitions to "paused"
        sess_pause = _ScriptedLiveSession([_mk_server_msg(in_text="Pausa", turn_complete=True)])
        await bridge._receive_loop(sess_pause, asyncio.Lock())
        assert bridge.voice_control_state == "paused"

        # Resume back to listening
        bridge.resume_session(reactivate_screen=False, source="ui")
        assert bridge.voice_control_state == "listening"

        # 7) Standalone "Para", "Detente", "Stop" STILL immediately transition to "stopped"!
        for stop_word in ("Para", "Detente", "Stop"):
            bridge.resume_session(reactivate_screen=False, source="ui")
            assert bridge.voice_control_state == "listening"
            bus.events.clear()
            sess_stop = _ScriptedLiveSession([_mk_server_msg(in_text=stop_word, turn_complete=True)])
            await bridge._receive_loop(sess_stop, asyncio.Lock())
            assert bridge.voice_control_state == "stopped", stop_word
            assert any(e["topic"] == "agent.safety_stop" for e in bus.events), stop_word

        # While stopped, "Para la canción" MUST be blocked (strict STOP persistence!)
        dispatched_vks.clear()
        blocked_media = bridge.submit_text_command("Para la canción", source="skydive_composer")
        assert blocked_media["ok"] is False and blocked_media["blocked"] is True
        assert bridge.voice_control_state == "stopped"
        assert dispatched_vks == []
    finally:
        bridge.stop()


# ---------------------------------------------------------------------------
# 4. Targeted control_chrome_tabs (close by tab_hint, new_window, close_window)
#    + crisp natural 2-4 word Skydive pill labels
# ---------------------------------------------------------------------------


def test_v111_control_chrome_tabs_targeted_close_new_window_and_protected_close_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v111_tabs"), offline=True)
    try:
        combos: list[str] = []
        focus_calls: list[str] = []
        clicks: list[tuple[int, int]] = []
        popens: list[list[str]] = []
        closed_hwnds: list[int] = []

        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": focus_calls.append(title_hint) or True)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((x, y)) or (x, y))
        monkeypatch.setattr(vis_mod.subprocess, "Popen", lambda cmd, **_kw: popens.append(list(cmd)))
        monkeypatch.setattr(vis_mod, "_close_window_hwnd", lambda hwnd: closed_hwnds.append(int(hwnd)) or True)
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Google Chrome")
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
                "window_title": "Google Chrome",
            },
        )

        # 1) Targeted close with tab_hint="Maps" via tab strip: focuses tab #2 then closes ONLY it
        monkeypatch.setattr(vis_mod, "list_open_browser_windows", lambda: [])
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["YouTube", "Google Maps", "Amazon"])
        res_close_ok, _, _ = rt.executor.execute_step(
            task_id="t_close_maps",
            step_id="s1",
            correlation_id="c1",
            tool_name="control_chrome_tabs",
            arguments={"action": "close", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_close_ok.ok is True and res_close_ok.verified is True
        assert res_close_ok.output["closed"] is True
        assert res_close_ok.output["matched_tab"] == "Google Maps"
        assert combos == ["ctrl+2", "ctrl+w"]

        # 2) Targeted close with tab_hint="Maps" when missing -> ok=False, verified=False, ZERO ctrl+w!
        combos.clear()
        monkeypatch.setattr(vis_mod, "list_chrome_tab_strip", lambda: ["YouTube", "Amazon"])
        res_close_miss, _, _ = rt.executor.execute_step(
            task_id="t_close_miss",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={"action": "close", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_close_miss.ok is False and res_close_miss.verified is False
        assert res_close_miss.output["closed"] is False
        assert combos == []

        # 3) Targeted close via grounding_override (found=True vs found=False)
        combos.clear()
        clicks.clear()
        res_g_ok, _, _ = rt.executor.execute_step(
            task_id="t_close_cattle",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={
                "action": "close",
                "tab_hint": "Cattle Ranch",
                "dry_run": False,
                "grounding_override": {"found": True, "x_norm": 300, "y_norm": 25, "element_label": "Cattle Ranch"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_g_ok.ok is True and res_g_ok.verified is True
        assert clicks == [(576, 27)]
        assert combos == ["ctrl+w"]

        combos.clear()
        clicks.clear()
        res_g_miss, _, _ = rt.executor.execute_step(
            task_id="t_close_cattle_miss",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={
                "action": "close",
                "tab_hint": "Cattle Ranch",
                "dry_run": False,
                "grounding_override": {"found": False, "thought": "No existe."},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_g_miss.ok is False and res_g_miss.verified is False
        assert clicks == []
        assert combos == []

        # 4) action="new_window" with URL validates URL & launches --new-window
        fake_chrome = tmp_path / "chrome.exe"
        fake_chrome.write_text("", encoding="utf-8")
        monkeypatch.setattr(vis_mod, "CHROME_EXE", fake_chrome)

        res_nw_bad, _, _ = rt.executor.execute_step(
            task_id="t_nw_bad",
            step_id="s1",
            correlation_id="c5",
            tool_name="control_chrome_tabs",
            arguments={"action": "new_window", "url": "javascript:alert(1)", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nw_bad.ok is False
        assert popens == []

        res_nw_ok, _, _ = rt.executor.execute_step(
            task_id="t_nw_ok",
            step_id="s1",
            correlation_id="c6",
            tool_name="control_chrome_tabs",
            arguments={"action": "new_window", "url": "https://maps.google.com", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_nw_ok.ok is True and res_nw_ok.verified is True
        assert res_nw_ok.output["url"] == "https://maps.google.com"
        assert popens == [[str(fake_chrome), "--new-window", "https://maps.google.com"]]

        # 5) action="close_window" strictly refuses NOVA/JARVIS/Skydive's own window!
        monkeypatch.setattr(
            vis_mod,
            "_enum_visible_windows",
            lambda: [
                {"hwnd": 1001, "title": "NOVA Agent — Skydive"},
                {"hwnd": 2002, "title": "Google Maps - Google Chrome"},
            ],
        )
        for nova_hint in ("NOVA", "NOVA Agent — Skydive", "JARVIS", "Skydive"):
            res_refuse, _, _ = rt.executor.execute_step(
                task_id="t_cw_nova",
                step_id="s1",
                correlation_id="c7",
                tool_name="control_chrome_tabs",
                arguments={"action": "close_window", "tab_hint": nova_hint, "dry_run": False},
                mode=OperatingMode.OPERATOR,
            )
            assert res_refuse.ok is False and res_refuse.verified is False, nova_hint
            assert res_refuse.output.get("blocked") is True, nova_hint
            assert res_refuse.output.get("closed") is False, nova_hint
        assert closed_hwnds == []

        # Foreground NOVA with no tab_hint also strictly refused!
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "NOVA — Skydive")
        res_fg_refuse, _, _ = rt.executor.execute_step(
            task_id="t_cw_fg_nova",
            step_id="s1",
            correlation_id="c8",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_window", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_fg_refuse.ok is False and res_fg_refuse.output.get("blocked") is True
        assert closed_hwnds == []

        # Non-NOVA browser window closes cleanly via _close_window_hwnd
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Google Maps - Google Chrome")
        res_cw_ok, _, _ = rt.executor.execute_step(
            task_id="t_cw_maps",
            step_id="s1",
            correlation_id="c9",
            tool_name="control_chrome_tabs",
            arguments={"action": "close_window", "tab_hint": "Maps", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_cw_ok.ok is True and res_cw_ok.verified is True
        assert res_cw_ok.output["closed"] is True
        assert res_cw_ok.output["hwnd"] == 2002
        assert closed_hwnds == [2002]
    finally:
        rt.shutdown()


def test_v111_natural_pill_labels_and_strict_live_budgets() -> None:
    # 1) Crisp 2-4 word Spanish task pill labels
    assert LiveVoiceBridge._infer_tool_pill_label("operate_screen_and_web", {"goal": "Busca un café cercano en Google Maps"}) == "Café cercano"
    assert LiveVoiceBridge._infer_tool_pill_label("operate_screen_and_web", {"goal": "Buscar un regalo de Navidad en Amazon"}) == "Regalo de Navidad"
    assert LiveVoiceBridge._infer_tool_pill_label("operate_screen_and_web", {"goal": "Abre el basurero y tira todo lo que está ahí"}) == "Vaciar el basurero"
    assert LiveVoiceBridge._infer_tool_pill_label("control_laptop_system", {"action": "media_play_pause"}) == "Pausando música"
    assert LiveVoiceBridge._infer_tool_pill_label("control_chrome_tabs", {"action": "close"}) == "Cerrando pestaña"
    assert LiveVoiceBridge._infer_tool_pill_label("control_chrome_tabs", {"action": "close", "tab_hint": "Maps"}) == "Cerrando Maps"
    assert LiveVoiceBridge._infer_tool_pill_label("control_chrome_tabs", {"action": "new_window"}) == "Nueva ventana"

    # Existing v105/v109/v110 label invariants preserved
    assert LiveVoiceBridge._infer_tool_pill_label("guide_on_screen", {"action": "clear"}) == "Quitando marcas..."
    assert LiveVoiceBridge._infer_tool_pill_label("operate_desktop_app", {"action": "calculate", "expression": "17*23"}) == "Calculando 17*23..."
    assert LiveVoiceBridge._infer_tool_pill_label("open_or_focus_app", {"app_name": "Calculadora"}) == "Abriendo Calculadora..."

    # 2) Strict Live prompt & tool budgets
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    sys_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "control_laptop_system")
    sys_enum = sys_decl.parameters.properties["action"].enum
    for act in ("media_play_pause", "media_stop", "media_next", "media_prev"):
        assert act in sys_enum
