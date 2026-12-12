from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskStatus, UserRequest
from jarvis.tools.meetings import detect_active_meeting_window, parse_meeting_target


def test_parse_meeting_targets_across_platforms() -> None:
    # Full Google Meet URL + bare codes (dashed & undashed) + instant new room
    m1 = parse_meeting_target("https://meet.google.com/abc-defg-hij")
    assert m1["platform"] == "google_meet" and m1["meeting_code"] == "abc-defg-hij" and not m1["join_current_screen"]

    m2 = parse_meeting_target("abcdefghij")
    assert m2["platform"] == "google_meet" and m2["url"] == "https://meet.google.com/abc-defg-hij"

    m_new = parse_meeting_target("nueva")
    assert m_new["platform"] == "google_meet" and m_new["url"] == "https://meet.google.com/new"

    # Zoom numeric ID, Teams, Jitsi, Webex, Whereby, and active-screen join
    z1 = parse_meeting_target("812 3456 7890")
    assert z1["platform"] == "zoom" and z1["url"] == "https://app.zoom.us/wc/join/81234567890"

    t1 = parse_meeting_target("https://teams.microsoft.com/l/meetup-join/xyz123")
    assert t1["platform"] == "teams"

    j1 = parse_meeting_target("Reunion Equipo", platform_hint="jitsi")
    assert j1["platform"] == "jitsi" and j1["url"] == "https://meet.jit.si/Reunion-Equipo"

    w1 = parse_meeting_target("https://company.webex.com/meet/jhon")
    assert w1["platform"] == "webex"

    wh1 = parse_meeting_target("https://whereby.com/jarvis-room")
    assert wh1["platform"] == "whereby"

    cur = parse_meeting_target("")
    assert cur["join_current_screen"] is True

    det = detect_active_meeting_window(windows=[{"hwnd": 101, "title": "Meet - abc-defg-hij - Google Chrome"}], foreground_title="Terminal")
    assert det["found"] is True and det["platform"] == "google_meet" and det["hwnd"] == 101


def test_join_video_meeting_lobby_grounding_privacy_and_captcha_guard(tmp_path: Path) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_meet_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(tmp_repo, offline=True)
    try:
        # 1. Join with default privacy: auto-mutes mic when detected ON and clicks "Unirse ahora" -> joined
        r_join, _, _ = rt.executor.execute_step(
            task_id="t_meet_join",
            step_id="s1",
            correlation_id="c_meet",
            tool_name="join_video_meeting",
            arguments={
                "link_or_code": "abc-defg-hij",
                "profile_hint": "chanchito",
                "mute_mic_on_join": True,
                "disable_cam_on_join": True,
                "dry_run": True,
                "lobby_override": {
                    "blocked_by_captcha_or_login": False,
                    "mic_is_on": True,
                    "mic_x_norm": 420,
                    "mic_y_norm": 720,
                    "cam_is_on": False,
                    "cam_x_norm": 480,
                    "cam_y_norm": 720,
                    "join_found": True,
                    "join_label": "Unirse ahora",
                    "join_x_norm": 710,
                    "join_y_norm": 540,
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_join.ok and r_join.verified
        assert r_join.output["meeting_status"] == "joined"
        assert r_join.output["profile_directory"] == "Profile 1"
        assert "mic_muted" in r_join.output["actions_taken"]

        # 2. Honest waiting-room status when button is "Solicitar unirse"
        r_ask, _, _ = rt.executor.execute_step(
            task_id="t_meet_ask",
            step_id="s1",
            correlation_id="c_meet",
            tool_name="join_video_meeting",
            arguments={
                "link_or_code": "https://meet.google.com/xyz-abcd-efg",
                "dry_run": True,
                "lobby_override": {
                    "blocked_by_captcha_or_login": False,
                    "mic_is_on": False,
                    "cam_is_on": False,
                    "join_found": True,
                    "join_label": "Solicitar unirse",
                    "join_x_norm": 710,
                    "join_y_norm": 540,
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert r_ask.ok and r_ask.output["meeting_status"] == "asked_to_join"

        # 3. Strict stop & report on CAPTCHA / login gate (NEVER bypasses)
        r_cap, _, _ = rt.executor.execute_step(
            task_id="t_meet_cap",
            step_id="s1",
            correlation_id="c_meet",
            tool_name="join_video_meeting",
            arguments={
                "link_or_code": "https://zoom.us/j/1234567890",
                "dry_run": True,
                "lobby_override": {
                    "blocked_by_captcha_or_login": True,
                    "block_reason": "Verifica que no eres un robot (reCAPTCHA)",
                    "join_found": False,
                },
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not r_cap.ok and not r_cap.output["ok"]
        assert r_cap.output["meeting_status"] == "blocked_by_auth_or_captcha"
        assert r_cap.output["blocked_by_auth_or_captcha"] is True
    finally:
        rt.shutdown()


def test_meeting_controls_summarize_api_ui_and_fast_path(tmp_path: Path, monkeypatch: Any) -> None:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_meet_ui_repo"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from jarvis.ui.desktop import JarvisMainWindow

    rt = build_runtime(tmp_repo, offline=True)
    _app = QApplication.instance() or QApplication([])
    try:
        # 1. In-call controls (dry_run)
        for act in ("toggle_mic", "raise_hand", "send_chat", "leave"):
            args = {"action": act, "platform_hint": "google_meet", "dry_run": True}
            if act == "send_chat":
                args["chat_message"] = "Hola equipo, ya estoy conectado"
            if act == "leave":
                args["grounding_override"] = {"thought": "Salir", "found": True, "x_norm": 600, "y_norm": 920}
            rc, _, _ = rt.executor.execute_step(
                task_id=f"t_ctrl_{act}",
                step_id="s1",
                correlation_id="c_ctrl",
                tool_name="control_video_meeting",
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            assert rc.ok and rc.verified and rc.output["meeting_action"] == act

        # 2. Summarize live meeting & verify note saved into ContinuousLearningEngine
        monkeypatch.setattr(rt.capture, "capture_stream_jpeg", lambda *_a, **_kw: {"ok": False})
        rt.capture.capture_screen = lambda with_local_ocr=True: {  # type: ignore[method-assign]
            "ok": True,
            "window_title": "Meet - abc-defg-hij - Google Chrome",
            "ocr_text": "Acuerdo: entregar reporte financiero el lunes a las 9am.",
            "width": 1280,
            "height": 720,
        }
        rs, _, _ = rt.executor.execute_step(
            task_id="t_sum",
            step_id="s1",
            correlation_id="c_sum",
            tool_name="summarize_live_meeting",
            arguments={"focus_topic": "acuerdos", "save_to_memory": True},
            mode=OperatingMode.OPERATOR,
        )
        assert rs.ok and rs.verified and rs.output["saved_to_memory"] is True
        assert rt.learning.recall("reporte financiero")["count"] >= 1

        # 3. API endpoints /v1/meetings/join & /v1/meetings/control
        client = TestClient(create_api_app(rt))
        headers = {"X-Jarvis-Token": rt.api_token}
        r_api_j = client.post(
            "/v1/meetings/join",
            headers=headers,
            json={
                "link_or_code": "abc-defg-hij",
                "dry_run": True,
                "lobby_override": {"blocked_by_captcha_or_login": False, "join_found": True, "join_label": "Unirse ahora", "join_x_norm": 700, "join_y_norm": 500},
            },
        )
        assert r_api_j.status_code == 200 and r_api_j.json()["meeting_status"] == "joined"

        r_api_c = client.post(
            "/v1/meetings/control",
            headers=headers,
            json={"action": "toggle_mic", "platform_hint": "zoom", "dry_run": True},
        )
        assert r_api_c.status_code == 200 and r_api_c.json()["method"] == "hotkey:alt+a"

        # 4. Fast-Path offline mission: Join Meet with Chrome profile (mocked process launch)
        import jarvis.tools.meetings as meet_mod

        monkeypatch.setattr(meet_mod.subprocess, "Popen", lambda *_a, **_kw: SimpleNamespace(pid=99999))
        monkeypatch.setattr(meet_mod, "focus_chrome_foreground", lambda: True)
        monkeypatch.setattr(
            meet_mod,
            "detect_active_meeting_window",
            lambda *_a, **_kw: {"found": True, "platform": "google_meet", "title": "Meet - abc-defg-hij", "hwnd": 0},
        )
        rt.capture.capture_screen = lambda with_local_ocr=False: {"ok": True, "jpeg_bytes": b"", "width": 1920, "height": 1080}  # type: ignore[method-assign]
        t_fp = rt.orchestrator.run_mission(
            UserRequest(text="Únete al Google Meet abc-defg-hij con mi perfil chanchito")
        )
        assert t_fp.status == TaskStatus.SUCCEEDED
        assert "Videollamada [google_meet]" in t_fp.response_text

        # 5. Offscreen UI quick meeting controls present on Tab 8
        win = JarvisMainWindow(rt)
        try:
            assert hasattr(win, "meet_link_in")
            win.meet_link_in.setText("abc-defg-hij")
            assert win.meet_link_in.text() == "abc-defg-hij"
        finally:
            win._voice_timer.stop()
            rt.event_bus.unsubscribe(win._voice_sub_id)
            if win.indicator is not None:
                win.indicator.close()
            win.agent_cursor.close()
            win.compact_orb.close()
            win.tray.hide()
    finally:
        rt.shutdown()
