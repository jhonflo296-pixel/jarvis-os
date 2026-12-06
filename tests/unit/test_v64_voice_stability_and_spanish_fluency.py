from __future__ import annotations

import array
import asyncio
import json
import math
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.voice.live_session import LiveVoiceBridge
from jarvis.voice.speech_engine import SemanticTurnDetector, SpanishTurnComprehensionEngine
from jarvis.voice.vad import AdaptiveVoiceGate


def _make_runtime(tmp_path: Path, name: str = "jarvis_v64") -> Any:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return build_runtime(tmp_repo, offline=True)


def _tone_pcm16(amplitude: int, n_samples: int = 320, step: float = 0.25) -> bytes:
    arr = array.array("h", [int(amplitude * math.sin(i * step)) for i in range(n_samples)])
    return arr.tobytes()


def _impulsive_cough_pcm16(peak: int = 9000, n_samples: int = 320) -> bytes:
    """Synthesizes an impulsive transient spike (high crest factor + zero crossings) mimicking a cough or desk knock."""
    vals: list[int] = []
    for i in range(n_samples):
        if i in (20, 22, 24, 90, 92):
            vals.append(peak if i % 4 == 0 else -peak)
        else:
            vals.append(45 if i % 2 == 0 else -45)
    return array.array("h", vals).tobytes()


def test_voice_timbre_persistence_on_reconnect_configurable_fallback_and_chat_tag(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v64_timbre")
    try:
        # 1. Configure primary (female Kore) and explicit fallback voice via API & verify persistence
        app = create_api_app(rt)
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {rt.api_token}"}

        resp = client.post(
            "/v1/voice/config",
            headers=headers,
            json={
                "voice_name": "Kore",
                "fallback_voice_name": "es-MX-DaliaNeural",
                "turn_sensitivity": "balanced",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["voice"]["voice_name"] == "Kore"
        assert resp.json()["voice"]["fallback_voice_name"] == "es-MX-DaliaNeural"

        # 2. Reproduce timbre drift bug scenario: stale session handle saved with male 'Orus' must NOT load when active voice is 'Kore'
        bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
        try:
            handle_path = rt.data_dir / "live_session_handle.json"
            handle_path.write_text(
                json.dumps(
                    {
                        "handle": "stale_male_handle_orus",
                        "model": "gemini-3.8-live",
                        "voice_name": "Orus",
                        "updated_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            assert bridge._load_persisted_resume_handle() is None

            # Matching voice 'Kore' handle MUST restore cleanly on reconnect
            bridge._save_persisted_resume_handle("stable_kore_handle_01")
            assert bridge._load_persisted_resume_handle() == "stable_kore_handle_01"

            # 3. Verify chat transcript event carries active voice label
            transcript_events: list[dict[str, Any]] = []
            rt.event_bus.subscribe("voice.transcript", lambda _t, p: transcript_events.append(p))
            bridge._persist_voice_buffers(["Hola"], ["Estoy lista para ayudarte."])
            jarvis_evts = [e for e in transcript_events if e.get("speaker") == "JARVIS"]
            assert len(jarvis_evts) == 1
            assert jarvis_evts[0]["voice_label"] == "Voz en vivo · Kore"
        finally:
            bridge.stop()

        # 4. Verify GUI renders fallback voice selector & active voice label in offscreen mode
        from PySide6.QtWidgets import QApplication

        from jarvis.ui.desktop import JarvisMainWindow

        qapp = QApplication.instance() or QApplication([])
        win = JarvisMainWindow(rt)
        assert win.fallback_voice_combo.currentData() == "es-MX-DaliaNeural"
        assert "Kore" in win.lbl_active_voice.text()
        win.tray.hide()
        win.compact_orb.close()
        win.close()
        qapp.processEvents()
    finally:
        rt.shutdown()


def test_single_voice_coordinator_prevents_overlap_and_duplicate_replay_on_reconnect(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v64_single_voice")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        coord = rt.voice.output_coordinator
        dedup = rt.voice.deduplicator
        terminated = {"called": 0}

        class _FakeProc:
            def terminate(self) -> None:
                terminated["called"] += 1

        # Simulate fallback TTS actively speaking while Live reconnects
        fb_phrase = "Abriendo tus documentos ahora mismo"
        bridge.speak_local_fallback(fb_phrase) if os.name != "nt" else None
        coord.begin_fallback_output("fallback_sapi", "Microsoft Sabina Desktop", fb_phrase)
        dedup.record(fb_phrase)
        bridge._local_tts_proc = _FakeProc()  # type: ignore[assignment]

        # Another fallback attempt with repeated phrase must be blocked
        ok_dup, reason_dup = coord.can_start_fallback(fb_phrase, live_connected=False, deduplicator=dedup)
        assert ok_dup is False and reason_dup == "duplicate_phrase"

        # Fallback blocked whenever Live session is connected
        bridge._session = object()
        ok_live, reason_live = coord.can_start_fallback("Frase distinta", live_connected=True, deduplicator=dedup)
        assert ok_live is False and reason_live == "live_connected"

        # When Live reconnects & starts emitting PCM, fallback process MUST terminate immediately with zero overlap
        bridge.enqueue_pcm(_tone_pcm16(1800, n_samples=2500))
        assert terminated["called"] == 1
        assert coord.overlap_prevented_count >= 1
        assert coord.fallback_speaking is False and coord.live_speaking is True

        # If reconnected Live tries to repeat what fallback already spoke, coordinator flags repetition cleanly
        assert coord.is_live_repeating_fallback("Abriendo tus documentos ahora mismo por ti", deduplicator=dedup) is True
        assert coord.duplicate_suppressed_count >= 2
    finally:
        bridge._session = None
        bridge.stop()
        rt.shutdown()


def test_vad_cough_rejection_echo_suppression_and_first_word_preroll(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v64_vad_preroll")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        gate = AdaptiveVoiceGate(
            base_floor=65.0,
            min_speech_rms=90.0,
            barge_in_rms=360.0,
            tail_seconds=0.18,
            barge_in_frames_required=2,
            echo_coupling=0.07,
            max_echo_barge_in_rms=560.0,
        )
        gate.is_speaking = True
        gate.last_tts_ts = 10.0

        # 1. Impulsive cough or desk knock during JARVIS speech must NOT cut audio
        cough = _impulsive_cough_pcm16(peak=9500)
        for idx in range(3):
            out_c, sp_c, bi_c = gate.process_frame(cough, now=10.02 + idx * 0.02)
            assert sp_c is False and bi_c is False
            assert out_c == b"\x00" * len(cough)
        assert gate.is_speaking is True
        assert gate.telemetry()["non_vocal_rejected"] >= 1

        # 2. Loud speaker bleed stays suppressed; real conversational onset preserves frame 1 in pre-roll & interrupts on frame 2
        human_f1 = _tone_pcm16(850, n_samples=320)
        human_f2 = _tone_pcm16(880, n_samples=320)
        _, sp1, bi1 = gate.process_frame(human_f1, now=10.10)
        assert sp1 is False and bi1 is False
        assert gate.telemetry()["preroll_frames_buffered"] >= 1

        filt2, sp2, bi2 = gate.process_frame(human_f2, now=10.12)
        assert sp2 is True and bi2 is True and gate.is_speaking is False
        recovered = gate.drain_preroll()
        assert len(recovered) >= 1 and len(filt2) == len(human_f2)

        # Verify AdaptiveVoiceGate default live_vad_parameters for balanced pauses
        vad_cfg = SemanticTurnDetector(sensitivity="balanced").live_vad_parameters()
        assert vad_cfg["end_sensitivity"] == "LOW"
        assert vad_cfg["silence_duration_ms"] >= 520
    finally:
        bridge.stop()
        rt.shutdown()


def test_spanish_pauses_colloquial_comprehension_and_single_datum_question(tmp_path: Path) -> None:
    det = SemanticTurnDetector(sensitivity="balanced")
    # Brief pause mid-sentence after connector/repair cue MUST wait instead of jumping ahead
    mid_pause = det.evaluate("Espera, quiero abrir la carpeta de", silence_ms=520.0)
    assert mid_pause["decision"] == "wait_thinking"

    mid_repair_pause = det.evaluate("Espera...", silence_ms=480.0)
    assert mid_repair_pause["decision"] == "wait_thinking"

    # Full sentence + sufficient natural pause finishes turn cleanly
    done_turn = det.evaluate("Abre la carpeta Documentos por favor.", silence_ms=760.0)
    assert done_turn["decision"] == "complete"

    # Colloquial / phonetic normalization
    assert SpanishTurnComprehensionEngine.normalize_spanish_utterance("abre blog de notas") == "abre bloc de notas"
    assert "WhatsApp" in SpanishTurnComprehensionEngine.normalize_spanish_utterance("manda un guasap al toque")

    # Single-datum clarification: missing target asks ONE clear question and executes ZERO tools
    rt = _make_runtime(tmp_path, "v64_clarify")
    try:
        task = rt.orchestrator.run_mission(UserRequest(text="abre la carpeta", source="voice", mode=OperatingMode.OPERATOR))
        assert task.response_text == "¿Qué carpeta quieres que abra?"
        assert len(task.completed_steps) == 0
    finally:
        rt.shutdown()


def test_acceptance_descargas_interrupted_by_espera_mejor_documentos(tmp_path: Path) -> None:
    """
    Exact user acceptance test:
    - Subcase A: 'abre la carpeta Descargas' interrupted BEFORE opening -> cancelled -> 'espera, mejor Documentos' opens ONLY Documentos.
    - Subcase B: 'abre la carpeta Descargas' ALREADY opened -> 'espera, mejor Documentos' informs Descargas already opened & opens Documentos.
    """
    rt = _make_runtime(tmp_path, "v64_accept")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        # Subcase A: pending Downloads command gets interrupted BEFORE execution
        pending_entry = rt.voice.command_ledger.register_command(
            raw_text="abre la carpeta Descargas",
            verb="abre la carpeta",
            target="Descargas",
            tool_name="open_or_focus_app",
            status="pending",
        )
        rt.voice.gate.is_speaking = True
        rt.voice.command_ledger.mark_interrupted_on_barge_in()
        assert rt.voice.command_ledger.latest_actionable()["command_id"] == pending_entry["command_id"]

        # Repair utterance arrives
        rep_a = rt.voice.comprehension.resolve_repair_or_ambiguity(
            "espera, mejor Documentos",
            rt.voice.command_ledger,
        )
        assert rep_a["repaired"] is True
        assert rep_a["effective_text"] == "abre la carpeta Documentos"
        assert rep_a["previous_already_executed"] is False

        # Direct tool execution on dry_run / windows_override resolves Descargas and Documentos folders accurately
        doc_res = rt.registry.get("open_or_focus_app").handler(
            {"app_name": "la carpeta Documentos", "dry_run": True, "windows_override": []}
        )
        assert doc_res["ok"] is True
        assert doc_res["mode"] == "opened_folder"
        assert doc_res["app"] == "Documentos"

        # Subcase B: Downloads already finished executing before user interrupted
        dl_res, _, _ = rt.executor.execute_step(
            task_id="accept_dl_done",
            step_id="s1",
            correlation_id="test",
            tool_name="open_or_focus_app",
            arguments={"app_name": "la carpeta Descargas", "dry_run": True, "windows_override": []},
            mode=OperatingMode.OPERATOR,
        )
        assert dl_res.ok and dl_res.output["app"] == "Descargas"
        comp_entry = rt.voice.command_ledger.register_command(
            raw_text="abre la carpeta Descargas",
            verb="abre la carpeta",
            target="Descargas",
            tool_name="open_or_focus_app",
            status="completed",
        )
        assert comp_entry["status"] == "completed"

        # Orchestrator receives repair 'espera, mejor Documentos' -> reports Descargas already opened AND opens Documentos
        task_b = rt.orchestrator.run_mission(
            UserRequest(text="espera, mejor Documentos", source="voice", mode=OperatingMode.OPERATOR)
        )
        assert task_b.goal == "abre la carpeta Documentos"
        assert "Descargas" in task_b.response_text and "Documentos" in task_b.response_text
        assert task_b.step_results and any(
            isinstance(sr.get("output"), dict) and sr["output"].get("app") == "Documentos"
            for sr in task_b.step_results.values()
        )
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_all_day_watchdog_recovers_jammed_turn_and_proactive_idle_rotation(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, "v641_allday")
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    bridge.running = True
    try:
        # 1. Watchdog detects jammed turn via _first_unanswered_speech_ts even if _last_user_audio_ts keeps refreshing ("Hola...")
        bridge._stall_timeout_s = 10.0
        bridge._hard_stall_timeout_s = 0.12
        bridge._first_unanswered_speech_ts = time.monotonic() - 0.10
        bridge._pending_user_speech_since = time.monotonic()
        bridge._last_user_audio_ts = time.monotonic()
        bridge._stop_evt = asyncio.Event()

        async def _keep_talking() -> None:
            for _ in range(4):
                await asyncio.sleep(0.03)
                bridge._last_user_audio_ts = time.monotonic()
                bridge._pending_user_speech_since = time.monotonic()

        await asyncio.wait_for(
            asyncio.gather(bridge._stall_watchdog(None, asyncio.Lock()), _keep_talking()),
            timeout=1.5,
        )
        assert bridge._stall_detected is True

        # 2. Disconnecting with unanswered user input clears resume handle so next startup does NOT inherit jammed session
        bridge._save_persisted_resume_handle("jammed_hdl_xyz")
        bridge._resume_handle = "jammed_hdl_xyz"
        assert (rt.data_dir / "live_session_handle.json").exists()

        class _UnansweredSess:
            async def receive(self):
                yield SimpleNamespace(
                    interaction_status=None,
                    session_resumption_update=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False,
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="Hola Jarvis, ¿me escuchas?"),
                        output_transcription=None,
                        turn_complete=False,
                    ),
                )
                bridge.running = False

        await bridge._receive_loop(_UnansweredSess(), asyncio.Lock())
        assert bridge._resume_handle is None
        assert not (rt.data_dir / "live_session_handle.json").exists()

        # 3. Seamless all-day idle rotation triggers _proactive_rotate without disturbing voice_name
        bridge.running = True
        bridge._stall_detected = False
        bridge._proactive_rotate = False
        bridge._proactive_refresh_after_s = 0.05
        bridge._session_connected_at = time.monotonic() - 10.0
        bridge._last_user_audio_ts = time.monotonic() - 10.0
        bridge._first_unanswered_speech_ts = None
        bridge._pending_user_speech_since = None
        bridge._stop_evt = asyncio.Event()
        await asyncio.wait_for(bridge._stall_watchdog(None, asyncio.Lock()), timeout=1.5)
        assert bridge._proactive_rotate is True
    finally:
        bridge.stop()
        rt.shutdown()
