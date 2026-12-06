from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis.app import build_runtime
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v67"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_compact_live_tools_and_prompt_reduce_handshake_payload() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 4000
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert "como inteligencia artificial no puedo dar opiniones" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "No tengo la capacidad de reír" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "run_jarvis_tool" in [t.name for t in LIVE_FAST_TOOLS]
    assert "manage_owner_voiceprint" not in [t.name for t in VOICE_TOOLS]


def test_voiceprint_system_fully_removed_from_subsystem_and_status(tmp_path: Path) -> None:
    vs = VoiceSubsystem(language="es")
    assert not hasattr(vs, "owner_voiceprint")
    st = vs.status()
    assert "owner_voiceprint" not in st
    assert not (Path(__file__).resolve().parents[2] / "src" / "jarvis" / "voice" / "speaker_id.py").exists()


@pytest.mark.asyncio
async def test_run_jarvis_tool_dispatcher_invokes_specialized_tools(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        res_meta = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "reflective_meta_evaluate_and_decide",
                "arguments": {
                    "topic_or_question": "¿Conviene usar compact tools para reducir latencia?",
                    "options": ["Sí, reducir payload de arranque", "No, enviar 69 esquemas siempre"],
                },
            },
        )
        assert res_meta["ok"] is True
        assert res_meta["autonomous_stance"] is True
        assert "chosen_position" in res_meta

        res_bad = await bridge._run_voice_tool_body("run_jarvis_tool", {"tool_name": ""})
        assert res_bad["ok"] is False

        res_voice = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "change_jarvis_voice", "arguments": {"action": "list"}},
        )
        assert res_voice["ok"] is True and len(res_voice["available_voices"]) >= 6
    finally:
        bridge.stop()
        rt.shutdown()


def test_adaptive_jitter_buffer_recovers_from_mid_turn_underrun() -> None:
    vs = VoiceSubsystem(language="es")
    bridge = LiveVoiceBridge(SimpleNamespace(voice=vs))  # type: ignore[arg-type]
    try:
        assert bridge._prebuffer_bytes == 2400
        assert bridge._active_prebuffer_bytes == 2400

        # Active model turn hits a network underrun -> jitter buffer rises cleanly to absorb chunk gaps
        bridge._model_turn_active = True
        bridge.enqueue_pcm(b"\x10\x20" * 1300)  # 2600 bytes (> 2400) -> exits prebuffering
        chunk1 = bridge.pull_playback_frame(3840)  # consumes 2600, underruns by 1240 bytes
        assert len(chunk1) == 3840
        assert bridge._underrun_count == 1
        assert bridge._active_prebuffer_bytes == 7200

        # Subsequent flush/interrupt restores aggressive 50 ms initial threshold
        bridge.flush_turn_audio()
        assert bridge._active_prebuffer_bytes == 2400

        bridge._active_prebuffer_bytes = 7200
        bridge.interrupt_audio()
        assert bridge._active_prebuffer_bytes == 2400
    finally:
        bridge.stop()
