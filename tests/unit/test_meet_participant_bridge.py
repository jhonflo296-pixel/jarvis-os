from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.voice.live_session import LiveVoiceBridge


def test_isolated_agent_meet_profile_and_account_setup_dry_run(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_part_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        assert len(rt.registry.list_specs()) == 53
        expected_dir = (tmp_repo / "data" / "agent_meet_profile").resolve()
        assert rt.meet_participant.profile_dir.resolve() == expected_dir
        assert expected_dir.exists()

        r_setup, _, _ = rt.executor.execute_step(
            task_id="t_setup",
            step_id="s1",
            correlation_id="c_setup",
            tool_name="setup_agent_meeting_account",
            arguments={"url": "https://accounts.google.com", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_setup.ok and r_setup.verified
        assert Path(r_setup.output["profile_dir"]).resolve() == expected_dir

        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_api = client.post(
            "/v1/meetings/agent-account",
            headers=headers,
            json={"url": "https://accounts.google.com", "dry_run": True},
        )
        assert r_api.status_code == 200 and r_api.json()["ok"] is True

        r_st = client.get("/v1/meetings/participant-status", headers=headers)
        assert r_st.status_code == 200
        assert r_st.json()["as_participant"] is True
        assert r_st.json()["is_active_in_call"] is False
    finally:
        rt.shutdown()


def test_join_as_participant_respects_login_and_captcha_gates(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_part_auth_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        r_block, _, _ = rt.executor.execute_step(
            task_id="t_block",
            step_id="s1",
            correlation_id="c_block",
            tool_name="join_video_meeting",
            arguments={
                "link_or_code": "abc-defg-hij",
                "as_participant": True,
                "cdp_override": {
                    "ok": False,
                    "blocked_by_auth_or_captcha": True,
                    "block_reason": "Se requiere iniciar sesión en accounts.google.com con la cuenta aparte de JARVIS.",
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not r_block.ok
        assert r_block.output["blocked_by_auth_or_captcha"] is True
        assert r_block.output["meeting_status"] == "blocked_by_auth_or_captcha"
        assert rt.meet_participant.is_active_in_call is False
    finally:
        rt.shutdown()


def test_full_duplex_meet_audio_routes_to_meet_mic_and_suppresses_local_speaker(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_part_audio_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        voice = LiveVoiceBridge(rt)
        sent_to_meet: list[bytes] = []
        flushed: list[bool] = []
        monkeypatch.setattr(rt.meet_participant, "push_agent_pcm24k", lambda pcm: sent_to_meet.append(pcm) or True)
        monkeypatch.setattr(rt.meet_participant, "flush_agent_audio", lambda: flushed.append(True))

        # 1. While NOT in Meet call -> audio goes into local speaker buffer
        rt.meet_participant.is_active_in_call = False
        voice.enqueue_pcm(b"\x01\x02" * 600)
        assert len(voice._audio_buf) == 1200
        assert sent_to_meet == []
        voice.interrupt_audio()

        # 2. Join as active participant -> audio routes straight into Meet virtual mic & leaves local buffer empty
        r_join, _, _ = rt.executor.execute_step(
            task_id="t_join_p",
            step_id="s1",
            correlation_id="c_join_p",
            tool_name="join_video_meeting",
            arguments={
                "link_or_code": "https://meet.google.com/abc-defg-hij",
                "as_participant": True,
                "participant_name": "JARVIS",
                "cdp_override": {
                    "ok": True,
                    "blocked_by_auth_or_captcha": False,
                    "meeting_status": "joined",
                    "participants": ["Jhon", "Ana", "JARVIS"],
                    "actions_taken": ["cam_disabled", "clicked:Unirse ahora"],
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_join.ok and r_join.output["as_participant"] is True
        assert rt.meet_participant.is_active_in_call is True

        pcm_chunk = b"\x10\x00" * 2400
        voice.enqueue_pcm(pcm_chunk)
        assert sent_to_meet == [pcm_chunk]
        assert len(voice._audio_buf) == 0

        voice.interrupt_audio()
        assert flushed == [True]

        # 3. Leave Meet -> restores normal local PC speaker playback
        r_leave, _, _ = rt.executor.execute_step(
            task_id="t_leave_p",
            step_id="s1",
            correlation_id="c_leave_p",
            tool_name="control_video_meeting",
            arguments={"action": "leave", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert r_leave.ok and rt.meet_participant.is_active_in_call is False
        voice.enqueue_pcm(b"\x05\x06" * 300)
        assert len(voice._audio_buf) == 600
    finally:
        rt.shutdown()


def test_participant_roster_interaction_and_social_experience_learning(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_part_learn_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        rt.meet_participant.join_as_participant(
            "https://meet.google.com/xyz-abcd-efg",
            platform="google_meet",
            participant_name="JARVIS",
            cdp_override={
                "ok": True,
                "blocked_by_auth_or_captcha": False,
                "meeting_status": "joined",
                "participants": ["Carlos", "María", "JARVIS"],
            },
        )
        r_int, _, _ = rt.executor.execute_step(
            task_id="t_int",
            step_id="s1",
            correlation_id="c_int",
            tool_name="interact_with_meeting_participants",
            arguments={
                "say_text": "Hola Carlos y María, soy JARVIS, listo para colaborar.",
                "notes": "Carlos coordina backend y María lidera diseño UX.",
                "learn_participants": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_int.ok and r_int.verified
        assert "Carlos" in r_int.output["known_participants"]
        assert "María" in r_int.output["known_participants"]
        assert r_int.output["saved_experience"] is True

        recalled = rt.learning.recall("Carlos")
        assert recalled["count"] >= 1
        turns = rt.store.get_recent_conversation_turns(limit=5)
        assert any(t["channel"] == "meet" and "Carlos" in t["content"] for t in turns)
    finally:
        rt.shutdown()
