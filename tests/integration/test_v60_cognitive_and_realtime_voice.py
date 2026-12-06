from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import MemoryRecord, OperatingMode
from jarvis.intelligence.cognitive_engine import CognitiveReasoningEngine
from jarvis.intelligence.metacognition import MetacognitiveVerifier
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.speech_engine import (
    ConversationDeduplicator,
    PronunciationDictionary,
    SemanticTurnDetector,
)
from jarvis.voice.vad import AdaptiveVoiceGate


def _make_runtime(tmp_path: Path, name: str = "jarvis_v6") -> Any:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return build_runtime(tmp_repo, offline=True)


def test_d1_d2_realtime_voice_turn_detection_barge_in_aec_pronunciation_and_latency(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v6_voice")
    try:
        # D1 + B10: Multilingual Spanish + tech pronunciation dictionary with persistence
        pdict_path = tmp_path / "pron.json"
        pdict = PronunciationDictionary(prefs_path=pdict_path)
        pdict.set_entry("PyTorch", "Pai-Torch")
        spoken = pdict.apply("JARVIS conecta la API de FastAPI y PyTorch en GitHub")
        assert "Yarvis" in spoken and "A-P-I" in spoken and "Pai-Torch" in spoken and "Guit-Jab" in spoken
        assert PronunciationDictionary(prefs_path=pdict_path).list_entries()["PyTorch"] == "Pai-Torch"

        # D1 + B6: Semantic turn detection distinguishes thinking pauses from finished questions
        det = SemanticTurnDetector(sensitivity="balanced")
        ev_think = det.evaluate("Bueno, quiero que analices eh...", silence_ms=700.0)
        assert ev_think["decision"] == "wait_thinking"
        ev_done = det.evaluate("¿Cuál es el estado del sistema?", silence_ms=520.0)
        assert ev_done["decision"] == "complete"
        det.set_sensitivity("high")
        assert det.evaluate("Muestra consumo de memoria actual", silence_ms=420.0)["decision"] == "complete"

        # B9: AdaptiveVoiceGate non-vocal click suppression + echo reference guard + barge-in
        gate = AdaptiveVoiceGate(base_floor=55.0, min_speech_rms=90.0, barge_in_rms=700.0, tail_seconds=0.25, echo_coupling=0.5)
        impulsive = np.zeros(320, dtype=np.int16)
        # Alternating sharp spike + tiny zero-crossing noise -> high crest & high ZCR non-vocal click
        impulsive[0::2] = 40
        impulsive[1::2] = -45
        impulsive[160] = 6500
        _pcm_i, sp_i, _bi_i = gate.process_frame(impulsive.tobytes(), now=1.0)
        assert sp_i is False
        assert gate.telemetry()["non_vocal_rejected"] >= 1

        # Strong playback echo reference suppresses moderate speaker bleed during playback
        t_arr = np.arange(320, dtype=np.float32) / 16000.0
        loud_speaker = (np.sin(2.0 * np.pi * 240.0 * t_arr) * 2600.0).astype(np.int16).tobytes()
        bleed = (np.sin(2.0 * np.pi * 240.0 * t_arr) * 1100.0).astype(np.int16).tobytes()
        gate.is_speaking = True
        gate.last_tts_ts = 2.0
        gate.feed_playback_reference(loud_speaker, now=2.0)
        _p_b, sp_b, bi_b = gate.process_frame(bleed, now=2.05)
        assert sp_b is False and bi_b is False

        # B7: Deduplicator suppresses repeated greetings/acks within cooldown
        dedup = ConversationDeduplicator(greeting_cooldown_s=120.0)
        assert dedup.is_duplicate("Hola, estoy listo.", now=10.0) is False
        dedup.record("Hola, estoy listo.", now=10.0)
        assert dedup.is_duplicate("Hola de nuevo!", now=35.0) is True

        # D1 + D2 + B4: Barge-in preserves actually spoken context, zeroes queued tail, and stays < 250ms
        sess = LiveVoiceBridge(rt)
        rt.voice.spoken_context.register_utterance("Primero reviso archivos luego ejecuto pruebas finales ahora")
        sess.enqueue_pcm(b"\x20\x00" * 4800)  # 9600 bytes queued
        played = sess.pull_playback_frame(2400)  # 25% played (2400 bytes)
        assert len(played) == 2400 and played != (b"\x00" * 2400)

        bi_res = sess.interrupt_audio(suppress_old_turn_s=0.3)
        assert bi_res["ok"] is True
        assert bi_res["cancel_ms"] < 250.0
        assert bi_res["spoken_context"]["played_ratio"] == 0.25
        assert bi_res["spoken_context"]["actually_spoken"] != ""
        assert bi_res["spoken_context"]["discarded_tail"] != ""
        # Cancelled audio must NOT play afterwards
        after = sess.pull_playback_frame(2400)
        assert after == (b"\x00" * 2400)

        telem = rt.voice.latency_telemetry.summary()
        assert telem["stages"]["barge_in_cancel_ms"]["count"] == 1
        assert telem["targets"]["barge_in_under_250ms"] is True
        # Unmeasured stages stay honestly None rather than fabricated
        assert telem["stages"]["first_audio_ms"]["count"] == 0
        assert telem["targets"]["first_audio_under_1000ms"] is None
    finally:
        rt.shutdown()


def test_d3_d4_multitask_coexisting_states_and_visual_context_honesty(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v6_multitask")
    try:
        sess = LiveVoiceBridge(rt)
        # Listening + executing_tools + speaking can coexist cleanly
        rt.voice.cognitive_state.update(listening=True, executing_tools=True, speaking=True, active_tool_name="deep_self_learn")
        snap1 = rt.voice.cognitive_state.snapshot()
        assert set(["listening", "executing_tools", "speaking"]).issubset(set(snap1["active_states"]))

        # Audio barge-in stops speech WITHOUT cancelling ongoing task execution
        rt.voice.spoken_context.register_utterance("Informando progreso", total_bytes=4800)
        sess.enqueue_pcm(b"\x10\x00" * 2400)
        sess.interrupt_audio()
        snap2 = rt.voice.cognitive_state.snapshot()
        assert snap2["speaking"] is False
        assert snap2["interrupted"] is True
        assert snap2["executing_tools"] is True

        # Explicit cancellation via orchestrator.stop_all verifies cancel state
        stop_out = rt.orchestrator.stop_all("Cancelación manual durante multitarea")
        assert stop_out["stopped"] is True

        # Visual unavailability is explicitly and honestly reported when disabled
        rt.capture.screen_enabled = False
        vis_snap = rt.capture.capture_screen()
        assert vis_snap["ok"] is False
        assert vis_snap["blocked"] is True
        assert vis_snap["reason"] != ""
    finally:
        rt.shutdown()


def test_d5_d6_heldout_cognition_and_memory_error_reduction(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v6_cognition")
    try:
        verifier = MetacognitiveVerifier()
        cog = CognitiveReasoningEngine()

        # D5.1 Contradiction detection & confidence calibration
        audit = verifier.audit_response(
            "La latencia bajó a 42 ms en 2026.",
            evidence_texts=["Medición oficial: la latencia fue 310 ms en 2024."],
            source_timestamps={"medicion_vieja": "2023-01-10"},
            max_age_days=365,
        )
        assert audit["contradiction_count"] >= 1
        assert len(audit["stale_sources"]) == 1
        assert audit["confidence"] < 0.65
        assert audit["requires_clarification"] is True

        # D5.2 Critical cross-check with bias and conflict detection
        cross = verifier.cross_check_sources([
            {"source": "BlogA", "claim": "El sistema siempre funciona y es 100% seguro con costo 12 USD.", "date": "2026-10-01"},
            {"source": "AuditB", "claim": "El sistema tuvo fallos y un costo 95 USD.", "date": "2026-11-15"},
        ])
        assert len(cross["conflicts"]) >= 1
        assert len(cross["bias_warnings"]) >= 1

        # D5.3 Anticipation NEVER auto-authorizes
        ant = cog.anticipate_needs({"active_app": "Code.exe", "active_title": "jarvis-os - VS Code", "cpu_pct": 91.0, "ram_pct": 90.0})
        assert ant["proposal_count"] >= 2
        assert all(p["authorized"] is False and p["auto_execute"] is False and p["requires_explicit_approval"] is True for p in ant["proposals"])

        # D5.4 Monte Carlo scenario simulation & creative alternatives
        sim = cog.simulate_scenario(
            "migrar_audio",
            baseline_metrics={"score": 90.0},
            risk_factors=[{"name": "buffer_underrun", "probability": 0.25, "impact_pct": -20.0, "cost_delta": 5.0}],
            trials=150,
            seed=7,
        )
        assert sim["p10_downside"] <= sim["p50_median"] <= sim["p90_upside"]
        alts = cog.generate_and_compare_alternatives("Reducir latencia de respuesta sin perder verificación", constraints=["seguridad critica"])
        assert len(alts["alternatives"]) == 3

        # D5.5 Cross-domain transfer validation catches unsafe transfers
        ok_tx = cog.validate_knowledge_transfer("redes", "audio_streaming", "cola_acotada + retry", target_constraints=["baja_latencia"])
        bad_tx = cog.validate_knowledge_transfer("trading_sim", "produccion_financiera", "auto_ejecutar orden_real sin_aprobacion", target_constraints=["solo_lectura"])
        assert ok_tx["transfer_valid"] is True
        assert bad_tx["transfer_valid"] is False
        assert len(bad_tx["constraint_conflicts"]) >= 1

        # D6 Memory honesty (experiential != weight training) + error reduction vs baseline + isolation & deletion
        status_learn = rt.learning.status()
        assert status_learn["experiential_memory_not_weight_training"] is True

        rt.learning.record_experience(
            topic="heldout_port_policy",
            summary="Evitar bind en 0.0.0.0; usar siempre 127.0.0.1.",
            outcome="success",
            lesson="Enlazar API exclusivamente en 127.0.0.1",
            confidence=0.95,
        )
        recalled = rt.learning.recall_for_prompt("enlazar API en puerto seguro", limit=3)
        assert any("127.0.0.1" in r for r in recalled)

        # Deletion verification & ACL isolation between private and public scopes
        priv_rec = MemoryRecord(
            layer="episodic",
            key="secret_note_v6",
            content="valor_temporal_v6",
            source="test",
            confidence=0.9,
            acl="private",
        )
        rt.store.put_memory(priv_rec)
        assert len(rt.store.query_memory("valor_temporal_v6", acl="public", limit=5)) == 0
        assert len(rt.store.query_memory("valor_temporal_v6", acl="private", limit=5)) == 1
        assert rt.store.delete_memory(priv_rec.record_id) is True
        assert len(rt.store.query_memory("valor_temporal_v6", acl="private", limit=5)) == 0
    finally:
        rt.shutdown()


def test_d7_d8_d9_tool_contracts_security_api_routes_and_resources(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v6_api")
    try:
        # D7 Strict contract validation & minimum R2 enforcement on new generated tools
        r_bad, _, _ = rt.executor.execute_step(
            task_id="v6_c1",
            step_id="s1",
            correlation_id="c1",
            tool_name="validate_tool_io_contract",
            arguments={
                "tool_name": "mi_adaptador",
                "input_schema": {"count": "int"},
                "output_schema": {"ok": "bool"},
                "sample_input": {"count": True},  # bool is NOT valid int in strict contract
                "sample_output": {"ok": True},
                "requested_risk": "R0",
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_bad.ok is False or r_bad.output["contract_valid"] is False
        assert r_bad.output["effective_risk_level"] == "R2"

        # D8 Security: unauthorized API access rejected, authorized routes work cleanly
        app = create_api_app(rt)
        client = TestClient(app)
        assert client.get("/v1/voice/telemetry").status_code == 401
        hdrs = {"X-Jarvis-Token": rt.api_token}

        rt.voice.latency_telemetry.record("barge_in_cancel_ms", 18.4)
        rt_tel = client.get("/v1/voice/telemetry", headers=hdrs)
        assert rt_tel.status_code == 200
        assert rt_tel.json()["latency_telemetry"]["targets"]["barge_in_under_250ms"] is True

        r_pron = client.post("/v1/voice/pronunciation", headers=hdrs, json={"action": "apply", "term": "JARVIS usa SQLite"})
        assert r_pron.status_code == 200
        assert "Yarvis" in r_pron.json()["spoken_text"]

        r_audit = client.post(
            "/v1/cognition/audit",
            headers=hdrs,
            json={"candidate_text": "La RAM usada es 16 GB.", "evidence_texts": ["Telemetría real: RAM usada 16 GB."]},
        )
        assert r_audit.status_code == 200
        assert r_audit.json()["confidence"] >= 0.70

        r_sim = client.post(
            "/v1/cognition/simulate",
            headers=hdrs,
            json={"action_name": "parche_seguro", "baseline_metrics": {"score": 85.0}, "risk_factors": [{"name": "delay", "probability": 0.2, "impact_pct": -10.0}], "trials": 60},
        )
        assert r_sim.status_code == 200
        assert r_sim.json()["trials"] == 60

        # D9 Real resource telemetry
        hw = rt.perception.telemetry_service.sample_live_telemetry()
        assert "cpu" in hw and "ram" in hw and time.time() > 0
    finally:
        rt.shutdown()
