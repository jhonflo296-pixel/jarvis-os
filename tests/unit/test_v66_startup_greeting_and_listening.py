from __future__ import annotations

import array
import asyncio
import json
import math
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.voice.live_session as live_mod
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LiveVoiceBridge,
    build_local_fallback_greeting,
    build_natural_startup_greeting_prompt,
)
from jarvis.voice.speaker_id import OwnerVoiceBiometricProfile
from jarvis.voice.speech_engine import SemanticTurnDetector


def _make_stub_runtime(tmp_path: Path) -> Any:
    vs = VoiceSubsystem(language="es", voiceprint_path=tmp_path / "owner_voiceprint.json")
    return SimpleNamespace(
        voice=vs,
        config=SimpleNamespace(data_dir=tmp_path),
        secrets=SimpleNamespace(get_secret=lambda _k: "fake_test_key"),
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
        capture=SimpleNamespace(screen_enabled=False, is_window_excluded=lambda _t: True, last_window_title=""),
        event_bus=SimpleNamespace(subscribe=lambda *_a, **_kw: "sub1", unsubscribe=lambda *_a: None, publish=lambda *_a: None),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
    )


def _synth_voice(freqs: tuple[float, ...], amp: int = 3200, n_samples: int = 3200, sr: int = 16000) -> bytes:
    arr = array.array("h")
    for i in range(n_samples):
        t = i / float(sr)
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / float(len(freqs))
        arr.append(int(max(-32767, min(32767, amp * val))))
    return arr.tobytes()


def test_period_aware_greeting_deduplication_prompts_and_fallback() -> None:
    p_m1 = build_natural_startup_greeting_prompt("Richie", local_hour=8, variant_idx=0, repeat_same_period=False)
    p_m2 = build_natural_startup_greeting_prompt("Richie", local_hour=11, variant_idx=0, repeat_same_period=True)
    p_t1 = build_natural_startup_greeting_prompt("Richie", local_hour=15, variant_idx=0, repeat_same_period=False)
    p_t2 = build_natural_startup_greeting_prompt("Richie", local_hour=17, variant_idx=1, repeat_same_period=True)
    p_n1 = build_natural_startup_greeting_prompt("Richie", local_hour=21, variant_idx=0, repeat_same_period=False)
    p_n2 = build_natural_startup_greeting_prompt("Richie", local_hour=23, variant_idx=2, repeat_same_period=True)

    assert "Buenos días" in p_m1
    assert "SALUDO DE REGRESO NATURAL" in p_m2 and "PROHIBIDO repetir 'Buenos días'" in p_m2
    assert "Buenas tardes" in p_t1
    assert "SALUDO DE REGRESO NATURAL" in p_t2 and "tarde" in p_t2
    assert "Buenas noches" in p_n1
    assert "SALUDO DE REGRESO NATURAL" in p_n2 and "noche" in p_n2

    f_m1 = build_local_fallback_greeting("Richie", local_hour=8, variant_idx=0, repeat_same_period=False)
    f_m2 = build_local_fallback_greeting("Richie", local_hour=11, variant_idx=0, repeat_same_period=True)
    f_t1 = build_local_fallback_greeting("Richie", local_hour=15, variant_idx=0, repeat_same_period=False)
    f_t2 = build_local_fallback_greeting("Richie", local_hour=17, variant_idx=1, repeat_same_period=True)
    f_n1 = build_local_fallback_greeting("Richie", local_hour=21, variant_idx=0, repeat_same_period=False)

    assert f_m1.startswith("Buenos días")
    assert f_m2.startswith("Hola") and "buenos días" not in f_m2.lower()
    assert f_t1.startswith("Buenas tardes")
    assert "buenas tardes" not in f_t2.lower() and "hola" in f_t2.lower()
    assert f_n1.startswith("Buenas noches")


@pytest.mark.asyncio
async def test_live_voice_bridge_greets_on_relaunch_with_resume_handle_and_tracks_periods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_stub_runtime(tmp_path)
    now_box = [datetime(2026, 12, 6, 8, 5)]

    class _FakeDateTime:
        @staticmethod
        def now() -> datetime:
            return now_box[0]

    monkeypatch.setattr(live_mod, "datetime", _FakeDateTime)

    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(live_mod.asyncio, "sleep", _fast_sleep)

    async def _run_launch_cycle(dt_val: datetime, *, drop_once: bool = False) -> tuple[list[str], list[str | None]]:
        now_box[0] = dt_val
        bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
        bridge.running = True
        greetings: list[str] = []
        handles: list[str | None] = []
        attempt = {"n": 0}

        async def _idle(*_a: Any, **_kw: Any) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(bridge, "_stream_mic", _idle)
        monkeypatch.setattr(bridge, "_stream_meet_audio", _idle)
        monkeypatch.setattr(bridge, "_stream_screen", _idle)

        class _Sess:
            def __init__(self, idx: int) -> None:
                self._idx = idx

            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "text" in kwargs:
                    greetings.append(str(kwargs["text"]))

            async def receive(self):
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=SimpleNamespace(resumable=True, new_handle="persisted_hdl_99"),
                    go_away=None,
                    server_content=None,
                    tool_call=None,
                )
                if drop_once and self._idx == 1:
                    raise RuntimeError("transient_drop")
                bridge.running = False

        class _Ctx:
            def __init__(self, cfg: Any) -> None:
                handles.append(getattr(cfg.session_resumption, "handle", None))
                attempt["n"] += 1
                self._idx = attempt["n"]

            async def __aenter__(self):
                return _Sess(self._idx)

            async def __aexit__(self, *_a: Any) -> bool:
                return False

        monkeypatch.setattr(
            live_mod.genai,
            "Client",
            lambda **_kw: SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=lambda model, config: _Ctx(config)))),
        )
        try:
            await bridge._live_forever()
        finally:
            bridge.stop()
        return greetings, handles

    # Seed persisted resume handle BEFORE first launch to prove fresh app launch still greets
    (tmp_path / "live_session_handle.json").write_text(
        json.dumps({"handle": "persisted_hdl_99", "model": "gemini-3.8-live", "voice_name": "Kore", "updated_at": 9999999999.0}),
        encoding="utf-8",
    )

    # Launch 1 at 08:05 AM (with drop_once=True -> reconnect mid-session does NOT re-greet)
    g1, h1 = await _run_launch_cycle(datetime(2026, 12, 6, 8, 5), drop_once=True)
    assert h1 == ["persisted_hdl_99", "persisted_hdl_99"]
    assert len(g1) == 1
    assert "Buenos días" in g1[0] and "SALUDO INICIAL NATURAL" in g1[0]

    # Launch 2 at 11:10 AM (same morning + resumed handle) -> greets with casual Hola, NO "Buenos días" repeat
    g2, h2 = await _run_launch_cycle(datetime(2026, 12, 6, 11, 10))
    assert h2 == ["persisted_hdl_99"]
    assert len(g2) == 1
    assert "SALUDO DE REGRESO NATURAL" in g2[0] and "PROHIBIDO repetir 'Buenos días'" in g2[0]

    # Launch 3 at 14:40 (first afternoon launch) -> greets with "Buenas tardes"
    g3, _ = await _run_launch_cycle(datetime(2026, 12, 6, 14, 40))
    assert len(g3) == 1 and "Buenas tardes" in g3[0] and "SALUDO INICIAL NATURAL" in g3[0]

    # Launch 4 at 17:20 (second afternoon launch) -> return greeting without "Buenas tardes"
    g4, _ = await _run_launch_cycle(datetime(2026, 12, 6, 17, 20))
    assert len(g4) == 1 and "SALUDO DE REGRESO NATURAL" in g4[0]

    # Launch 5 at 21:00 (first night launch) -> greets with "Buenas noches"
    g5, _ = await _run_launch_cycle(datetime(2026, 12, 6, 21, 0))
    assert len(g5) == 1 and "Buenas noches" in g5[0] and "SALUDO INICIAL NATURAL" in g5[0]

    # Launch 6 next morning (Dec 7 08:15) -> greets with "Buenos días" again
    g6, _ = await _run_launch_cycle(datetime(2026, 12, 7, 8, 15))
    assert len(g6) == 1 and "Buenos días" in g6[0] and "SALUDO INICIAL NATURAL" in g6[0]


def test_vad_preserves_spanish_sibilants_and_soft_speech_while_keeping_cough_rejection() -> None:
    vs = VoiceSubsystem(language="es")
    gate = vs.gate

    # 1. Soft spoken syllable (~78 RMS) must be detected cleanly without dropping
    soft_voice = _synth_voice((180.0, 360.0), amp=155, n_samples=320)
    out_soft, sp_soft, bi_soft = gate.process_frame(soft_voice, now=1.00)
    assert sp_soft is True and bi_soft is False and len(out_soft) == 640

    # 2. High-ZCR Spanish sibilant (/s/, /ch/) during ongoing speech MUST pass intact
    sibilant = array.array("h", [340 if (i % 2 == 0) else -340 for i in range(320)]).tobytes()
    out_sib, sp_sib, _ = gate.process_frame(sibilant, now=1.02)
    assert sp_sib is True
    assert gate.telemetry()["non_vocal_rejected"] == 0
    assert out_sib != b"\x00" * 640

    # 3. High-ZCR sibilant onset even from idle must NOT be false-rejected by ZCR alone
    gate_fresh = VoiceSubsystem(language="es").gate
    _, sp_sib_idle, _ = gate_fresh.process_frame(sibilant, now=2.00)
    assert sp_sib_idle is True
    assert gate_fresh.telemetry()["non_vocal_rejected"] == 0

    # 4. Impulsive transient cough while JARVIS is speaking must still be rejected cleanly
    gate.is_speaking = True
    gate.last_tts_ts = 5.00
    cough_vals = [9500 if i in (20, 22, 24, 90, 92) else (45 if i % 2 == 0 else -45) for i in range(320)]
    out_c, sp_c, bi_c = gate.process_frame(array.array("h", cough_vals).tobytes(), now=5.02)
    assert sp_c is False and bi_c is False
    assert out_c == b"\x00" * 640
    assert gate.telemetry()["non_vocal_rejected"] >= 1

    vad_cfg = SemanticTurnDetector(sensitivity="balanced").live_vad_parameters()
    assert vad_cfg["silence_duration_ms"] >= 600
    assert vad_cfg["prefix_padding_ms"] >= 240


def test_owner_voiceprint_warmup_hysteresis_and_crowd_rejection(tmp_path: Path) -> None:
    vp_path = tmp_path / "owner_vp.json"
    vp = OwnerVoiceBiometricProfile(prefs_path=vp_path)
    assert vp.threshold == pytest.approx(0.66)
    assert vp.lock_seconds >= 2.0

    owner_w = _synth_voice((135.0, 270.0, 405.0), n_samples=3200)
    crowd_w = _synth_voice((980.0, 1960.0, 2940.0), n_samples=3200)
    res = vp.enroll_from_frames([owner_w, owner_w, owner_w], owner_label="Amo")
    assert res["ok"] is True

    # Verify fresh utterance warmup tracking before 3200 bytes accumulate
    vp.owner_verified_until = 0.0
    vp._eval_buf.clear()
    first_chunk = owner_w[:640]  # 20ms frame
    ok1, _ = vp.verify_frame(first_chunk, now=10.0)
    assert ok1 is False
    assert vp.is_warming_up(now=10.0) is True

    # Remaining frames complete warmup window and verify owner cleanly
    ok2, sim2 = vp.verify_frame(owner_w[640:], now=10.08)
    assert ok2 is True and sim2 >= 0.66
    assert vp.is_warming_up(now=10.08) is False

    # After lock expiry (> 2.5s), distinct crowd voice is rejected
    ok_crowd, sim_crowd = vp.verify_frame(crowd_w, now=15.0)
    assert ok_crowd is False and sim_crowd < 0.66
