from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.live_session as live_mod
from jarvis.core.planner import SYSTEM_PLANNER_PROMPT, CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider, resolve_support_portal_url
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)
from jarvis.voice.vad import AdaptiveVoiceGate

SR = 16000
FRAME_SAMPLES = 320  # 20 ms @ 16 kHz


def _to_pcm16(samples: np.ndarray) -> bytes:
    return np.clip(np.rint(samples), -32768.0, 32767.0).astype("<i2").tobytes()


def _make_stub_runtime(tmp_path: Path, bar_events: list[dict[str, Any]] | None = None) -> Any:
    vs = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    events_sink = bar_events if bar_events is not None else []

    def _pub(topic: str, payload: dict[str, Any]) -> None:
        if topic == "agent.skydive_bar":
            events_sink.append(dict(payload))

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
            screen_enabled=False,
            last_window_title="",
            is_window_excluded=lambda _t: False,
        ),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v95",
            unsubscribe=lambda *_a, **_kw: None,
            publish=_pub,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


@pytest.mark.parametrize(
    ("goal", "expected_url_fragment"),
    [
        ("haz una reclamación en Mercado Libre y llena el formulario", "mercadolibre.com/ayuda"),
        ("haz una reclamación en Mercado Libre, ve a soporte y llena el formulario", "mercadolibre.com/ayuda"),
        ("ve a soporte de PayPal y llena los datos del reclamo", "paypal.com/cshelp"),
        ("abre un ticket de soporte en Cloudflare", "dash.cloudflare.com"),
        ("pide un reembolso en Amazon", "amazon.com/gp/help"),
        ("cancela mi suscripción en Netflix", "help.netflix.com"),
    ],
)
def test_v95_support_claims_and_forms_route_directly_to_operate_screen_and_web(
    goal: str,
    expected_url_fragment: str,
) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())

    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True, goal

    sup_url = resolve_support_portal_url(goal)
    assert sup_url is not None and expected_url_fragment in sup_url

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1, f"Expected single unified visual step for {goal!r}, got {steps}"
    st = steps[0]
    assert st["tool_name"] == "operate_screen_and_web"
    args = st["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args["max_steps"] >= 12
    assert expected_url_fragment in str(args.get("start_url") or "")


def test_v95_in_screen_form_filling_operates_on_active_window_without_opening_new_site() -> None:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())

    goal = "llena este formulario en pantalla con mi nombre"
    assert planner.classify_intent(goal).requires_tools is True
    assert resolve_support_portal_url(goal) is None

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True and len(steps) == 1
    st = steps[0]
    assert st["tool_name"] == "operate_screen_and_web"
    args = st["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args.get("focus_browser") is True
    assert not args.get("start_url")

    # Pure casual chat stays non-tool conversation
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False
    assert planner.classify_intent("Cuéntame un chiste corto").requires_tools is False


def test_v95_desktop_app_manipulation_and_chrome_account_routing_without_hijacking() -> None:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())

    # 1. Desktop app + manipulation -> operate_screen_and_web with clean target_app="Excel"
    g_excel = "abre Excel y ordena esta tabla"
    assert planner.classify_intent(g_excel).requires_tools is True
    steps_excel, ok_excel = heuristic._plan_clauses(g_excel)
    assert ok_excel is True and len(steps_excel) == 1
    assert steps_excel[0]["tool_name"] == "operate_screen_and_web"
    assert steps_excel[0]["arguments"]["target_app"] == "Excel"
    assert steps_excel[0]["arguments"]["mode"] == "act"
    assert steps_excel[0]["arguments"]["speed"] == "turbo"

    # 2. Plain "abre Excel" still opens/focuses the desktop app without hijacking
    steps_open, ok_open = heuristic._plan_clauses("abre Excel")
    assert ok_open is True and len(steps_open) == 1
    assert steps_open[0]["tool_name"] == "open_or_focus_app"
    assert steps_open[0]["arguments"]["app_name"] == "Excel"

    # 3. Switch to Chrome and inspect account -> in-session operate_screen_and_web (no dummy start_url)
    g_chrome = "cambia a Chrome y revisa mi cuenta"
    assert planner.classify_intent(g_chrome).requires_tools is True
    steps_ch, ok_ch = heuristic._plan_clauses(g_chrome)
    assert ok_ch is True and len(steps_ch) == 1
    assert steps_ch[0]["tool_name"] == "operate_screen_and_web"
    assert steps_ch[0]["arguments"]["focus_browser"] is True
    assert not steps_ch[0]["arguments"].get("start_url")

    # 4. File organization stays routed to organize_directory (zero hijacking)
    steps_org, ok_org = heuristic._plan_clauses("ordena archivos en 'data/workspace'")
    assert ok_org is True and len(steps_org) == 1
    assert steps_org[0]["tool_name"] == "organize_directory"


def test_v95_zero_refusal_skydive_prompts_and_strict_budgets(tmp_path: Path) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    for prompt_txt in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION, SYSTEM_PLANNER_PROMPT):
        low = prompt_txt.lower()
        assert "no puedo llenar formularios" in low
        assert "no puedo acceder" in low
        assert "operate_screen_and_web" in prompt_txt

    rt = _make_stub_runtime(tmp_path)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        sys_txt = bridge._build_live_system_instruction("Richie")
        assert "formularios" in sys_txt.lower()
        assert "reclamaciones" in sys_txt.lower()
        assert "no puedo llenar formularios" in sys_txt.lower()
        assert "sin reiniciar desde cero" in sys_txt.lower()
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v95_mid_task_spoken_redirection_preserves_context_and_v93_same_turn_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bar_events: list[dict[str, Any]] = []
    rt = _make_stub_runtime(tmp_path, bar_events=bar_events)
    rt.voice.set_skydive_silent_mode(True, source="test")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 1000.0}
        started_1 = asyncio.Event()
        release_1 = asyncio.Event()
        safety_stops: list[float] = []
        dispatched: list[dict[str, Any]] = []

        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "Ayuda - Mercado Libre - Google Chrome")
        monkeypatch.setattr(
            vis_mod,
            "trigger_visual_safety_stop",
            lambda *_a, **_kw: safety_stops.append(clock["now"]) or release_1.set(),
        )

        async def _fake_dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            dispatched.append({"name": name, "args": dict(args)})
            if len(dispatched) == 1:
                started_1.set()
                await release_1.wait()
                return {"ok": True, "status": "stopped_by_user", "summary_es": "Interrumpido por redirección."}
            return {"ok": True, "visual_decision_verified": True, "status": "completed", "steps_completed": 2, "summary_es": "Correo actualizado."}

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        # Turn 1 starts a support claim task
        with bridge._visual_op_lock:
            bridge._user_turn_seq = 1
        t1 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {
                    "action": "run",
                    "goal": "Haz una reclamación en Mercado Libre y llena el formulario",
                    "start_url": "https://www.mercadolibre.com/ayuda",
                },
            )
        )
        await asyncio.wait_for(started_1.wait(), timeout=2.0)

        # Speculative pre-action readiness updated HUD & screen boost immediately
        assert any(e.get("action") == "status" and e.get("status") == "Buscando soporte…" for e in bar_events)
        assert bridge._active_visual_boost_until >= clock["now"] + bridge.SCREEN_BOOST_WINDOW_S

        # Same-turn duplicate call MUST NOT self-preempt (v93 contract preserved!)
        clock["now"] = 1001.0
        dup_res = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Llena los campos del reclamo"},
        )
        assert dup_res == {
            "ok": True,
            "status": "already_running",
            "deduplicated": True,
            "summary_es": "Ya estoy ejecutando esa acción en pantalla en este momento.",
        }
        assert safety_stops == []
        assert len(dispatched) == 1

        # Now simulate a genuinely NEW spoken mid-task redirection arriving via _receive_loop!
        class _FakeSession:
            async def receive(self) -> Any:
                # 1. Tiny noise artifact should NOT trigger safety stop
                clock["now"] = 1001.5
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="Mhm."),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                assert safety_stops == []
                # 2. Real spoken redirection mid-task -> bumps _user_turn_seq, stops op 1, saves context!
                clock["now"] = 1002.1
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text=" no, pon otro correo"),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                bridge.running = False

        bridge.running = True
        await bridge._receive_loop(_FakeSession(), asyncio.Lock())
        res_1 = await asyncio.wait_for(t1, timeout=2.0)
        assert res_1["status"] == "stopped_by_user"
        assert bridge._user_turn_seq >= 2
        assert len(safety_stops) == 1
        assert bridge._last_interrupted_visual_context is not None
        assert "Mercado Libre" in bridge._last_interrupted_visual_context["previous_goal"]
        assert "Mercado Libre" in bridge._last_interrupted_visual_context["window_title"]
        assert any(e.get("action") == "status" and e.get("status") == "Redirigiendo…" for e in bar_events)

        # Follow-up visual call inherits preserved previous task context via resume_note + stays on active window
        clock["now"] = 1002.6
        res_2 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Pon otro correo en el campo de email"},
        )
        assert res_2["ok"] is True and res_2["status"] == "completed"
        assert len(dispatched) == 2
        args_2 = dispatched[1]["args"]
        assert "Mercado Libre" in str(args_2.get("resume_note") or "")
        assert "sin reiniciar desde cero" in str(args_2.get("resume_note") or "").lower()
        assert args_2.get("focus_browser") is True
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_v95_spoken_wait_stop_and_speculative_form_hud_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bar_events: list[dict[str, Any]] = []
    rt = _make_stub_runtime(tmp_path, bar_events=bar_events)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        stops: list[str] = []
        monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda *_a, **_kw: stops.append("stop"))

        # Simulate active op while user says "espera, detente"
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_started_ts = 10.0

        class _StopSession:
            async def receive(self) -> Any:
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="espera, detente"),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                bridge.running = False

        bridge.running = True
        await bridge._receive_loop(_StopSession(), asyncio.Lock())
        assert stops == ["stop"]
        assert any(e.get("action") == "status" and e.get("status") == "Detenido." for e in bar_events)

        # Speculative HUD labels for form filling vs generic act vs guide
        assert bridge._infer_skydive_action_status("operate_screen_and_web", {"goal": "Llena este formulario"}) == "Llenando formulario…"
        assert bridge._infer_skydive_action_status("operate_screen_and_web", {"goal": "Abre soporte de PayPal"}) == "Buscando soporte…"
        assert bridge._infer_skydive_action_status("operate_screen_and_web", {"goal": "Ordena la tabla en Excel"}) == "Actuando…"
        assert bridge._infer_skydive_action_status("guide_on_screen", {"goal": "botón enviar"}) == "Señalando…"
    finally:
        bridge.stop()


def test_v95_vad_rejects_keyboard_and_fan_noise_with_crisp_speech_and_fast_endpoint() -> None:
    gate = AdaptiveVoiceGate(base_floor=34.0, min_speech_rms=42.0, noise_suppression=True)
    assert gate.hangover_seconds == pytest.approx(0.30)

    # 1. Stationary fan noise (60Hz + 120Hz + low-passed turbulence) adapts with zero false triggers
    n_fan = 45
    t_fan = np.arange(n_fan * FRAME_SAMPLES, dtype=np.float64) / float(SR)
    rng = np.random.default_rng(95)
    spec = np.fft.rfft(rng.normal(0.0, 1.0, len(t_fan)))
    freqs = np.fft.rfftfreq(len(t_fan), d=1.0 / SR)
    spec /= 1.0 + (freqs / 900.0) ** 2
    spec[0] = 0.0
    turb = np.fft.irfft(spec, n=len(t_fan))
    turb *= 200.0 / (float(np.sqrt(np.mean(turb * turb))) + 1e-9)
    fan = turb + 250.0 * np.sin(2.0 * np.pi * 60.0 * t_fan)

    for idx in range(n_fan):
        frame = _to_pcm16(fan[idx * FRAME_SAMPLES : (idx + 1) * FRAME_SAMPLES])
        out, speech, barge = gate.process_frame(frame, now=1.0 + idx * 0.02)
        assert barge is False
        if idx >= 18:
            assert speech is False
            assert out == b"\x00" * len(frame)

    # 2. Sharp mechanical keyboard key-tap impulse while idle -> rejected cleanly!
    key_click = np.zeros(FRAME_SAMPLES, dtype=np.float64)
    # 2ms oscillatory click burst inside 20ms frame -> high crest factor (> 6.0) & high ZCR
    click_t = np.arange(12, dtype=np.float64)
    key_click[80:92] = 2800.0 * np.exp(-click_t / 4.0) * np.where((np.arange(12) % 2) == 0, 1.0, -1.0)
    out_k, sp_k, barge_k = gate.process_frame(_to_pcm16(key_click), now=2.0)
    assert sp_k is False and barge_k is False
    assert out_k == b"\x00" * (FRAME_SAMPLES * 2)
    assert gate.telemetry()["non_vocal_rejected"] >= 1

    # 3. Clear harmonic speech triggers immediately on first frames
    t_sp = np.arange(12 * FRAME_SAMPLES, dtype=np.float64) / float(SR)
    voice = sum((1.0 / (k**0.7)) * np.sin(2.0 * np.pi * (190.0 * k) * t_sp + k) for k in range(1, 10))
    voice *= 700.0 / (float(np.sqrt(np.mean(voice * voice))) + 1e-9)
    sp_hits = 0
    for idx in range(12):
        frame = _to_pcm16(voice[idx * FRAME_SAMPLES : (idx + 1) * FRAME_SAMPLES])
        _out, sp, _ = gate.process_frame(frame, now=2.10 + idx * 0.02)
        if sp:
            sp_hits += 1
    assert sp_hits >= 11

    # 4. Continuous silence right after speech closes endpoint quickly (~200 ms instead of full 300 ms)
    silence = b"\x00" * (FRAME_SAMPLES * 2)
    last_sp_ts = 2.10 + 11 * 0.02
    closed_at_ms: float | None = None
    for idx in range(1, 16):
        ts = last_sp_ts + idx * 0.02
        _out, sp, _ = gate.process_frame(silence, now=ts)
        if not sp:
            closed_at_ms = (ts - last_sp_ts) * 1000.0
            break
    assert closed_at_ms is not None
    assert 160.0 <= closed_at_ms <= 240.0
    assert gate.telemetry()["fast_endpoint_closures"] >= 1
    assert math.isfinite(float(gate.telemetry()["noise_reduction_db"]))
