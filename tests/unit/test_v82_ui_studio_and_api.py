from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PySide6.QtWidgets import QApplication

from jarvis.api.routes import ALLOWED_GOOGLE_FLOW_CONTROL_ACTIONS, create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.ui.desktop import (
    JarvisMainWindow,
    _compute_continuity_badge,
    _format_eta_seconds,
)
from jarvis.ui.minimal_orb import (
    _STATE_LABELS,
    _STATE_PALETTES,
    MinimalistOrbWidget,
    render_minimal_orb_pixmap,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v82_ui") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _seed_cinema_project(rt: Any, *, topic: str = "Expedición lunar en Europa") -> dict[str, Any]:
    res, _, _ = rt.executor.execute_step(
        task_id="seed_v82_flow",
        step_id="s1",
        correlation_id="test_v82",
        tool_name="produce_cinema_film_google_flow",
        arguments={
            "topic": topic,
            "duration_seconds": 32,
            "clip_seconds": 8,
            "style": "sci_fi_epic",
            "mode": "plan_only",
            "dry_run": True,
        },
        mode=OperatingMode.OPERATOR,
    )
    assert res.ok is True
    assert isinstance(res.output, dict) and res.output.get("ok") is True
    return res.output


def test_minimal_orb_v82_states_pulse_rendering_and_cleanup(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v82_orb"), offline=True)
    orb = MinimalistOrbWidget(rt, on_expand=lambda: None)
    try:
        # Palette & labels cover all required states including directing_flow
        for key in ("idle", "listening", "thinking", "speaking", "directing_flow", "muted"):
            assert key in _STATE_PALETTES
            assert key in _STATE_LABELS
            pm_orb = render_minimal_orb_pixmap(128, style="orb", state=key, energy=0.55, show_status_indicator=True)
            pm_crest = render_minimal_orb_pixmap(128, style="crest", state=key, energy=0.55, show_status_indicator=True)
            assert not pm_orb.isNull() and pm_orb.width() == 128
            assert not pm_crest.isNull() and pm_crest.width() == 128

        # Strict idle/active throttling contracts preserved
        assert MinimalistOrbWidget.IDLE_TICK_MS == 85
        assert MinimalistOrbWidget.ACTIVE_TICK_MS == 50
        assert orb._timer.isActive() is False

        orb.show()
        assert orb._timer.isActive() is True

        # Idle state
        rt.voice.gate.muted = False
        rt.voice.gate.is_speaking = False
        rt.voice.gate.level = 0.0
        rt.voice.gate.last_user_ts = 0.0
        orb._tick()
        assert orb.current_visual_state() == ("idle", "En espera")
        assert orb._cur_interval_ms == MinimalistOrbWidget.IDLE_TICK_MS

        # Listening state (audio-reactive)
        rt.voice.gate.level = 0.55
        rt.voice.gate.last_user_ts = time.monotonic()
        orb._tick()
        assert orb.current_visual_state() == ("listening", "Escuchando")
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS
        assert orb._smooth_energy > 0.0

        # Thinking state via event bus
        rt.voice.gate.level = 0.0
        rt.voice.gate.last_user_ts = 0.0
        rt.event_bus.publish("agent.thinking", {"active": True})
        orb._tick()
        assert orb.current_visual_state() == ("thinking", "Pensando")
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS
        rt.event_bus.publish("agent.thinking", {"active": False})

        # Directing Google Flow state via event bus
        rt.event_bus.publish("google_flow.progress", {"status": "generating", "project_slug": "europa_demo"})
        orb._tick()
        assert orb.current_visual_state() == ("directing_flow", "Dirigiendo Google Flow")
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS
        assert "Google Flow" in orb.toolTip()

        # Paint offscreen grab renders cleanly in directing_flow state
        pm_live = orb.grab()
        assert not pm_live.isNull() and pm_live.width() >= 84

        # Completed flow progress returns orb to idle throttling
        rt.event_bus.publish("google_flow.progress", {"status": "completed", "project_slug": "europa_demo"})
        orb._tick()
        assert orb.current_visual_state() == ("idle", "En espera")
        assert orb._cur_interval_ms == MinimalistOrbWidget.IDLE_TICK_MS

        # Speaking state takes priority over idle and uses active FPS
        rt.voice.gate.is_speaking = True
        rt.voice.gate.output_level = 0.82
        orb._tick()
        assert orb.current_visual_state() == ("speaking", "Hablando")
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS
        rt.voice.gate.is_speaking = False

        # Hide stops timer; close unsubscribes both thinking and flow handlers
        orb.hide()
        assert orb._timer.isActive() is False
        orb.close()
        app.processEvents()
        assert orb._think_sub_id is None
        assert orb._flow_sub_id is None
        assert orb._timer.isActive() is False
    finally:
        orb.close()
        rt.shutdown()


def test_desktop_studio_flow_tab_metrics_buttons_and_defensive_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v82_desktop"), offline=True)

    # Pure helper formatting checks
    assert _compute_continuity_badge(98)[:2] == ("A+", "A+ · 98/100")
    assert _compute_continuity_badge(88)[:2] == ("A-", "A- · 88/100")
    assert _compute_continuity_badge(None)[:2] == ("—", "Sin auditar")
    assert _format_eta_seconds(35) == "~35 s"
    assert _format_eta_seconds(140) == "~2 min 20 s"

    proj = _seed_cinema_project(rt, topic="Odisea espacial en la luna helada de Europa")
    slug = proj["project_slug"]

    win = JarvisMainWindow(rt)
    try:
        # Preserves exact 8 top-level tabs while exposing dedicated "Estudio Flow" tab
        assert win.tabs.count() == 8
        tab_titles = [win.tabs.tabText(i) for i in range(win.tabs.count())]
        assert "Estudio Flow" in tab_titles
        win.tabs.setCurrentWidget(win._tab_flow_studio)
        assert win.tabs.currentWidget() is win._tab_flow_studio

        # Active project metadata reflected cleanly in cards and pills
        assert proj["title"] in win.flow_title_lbl.text()
        assert f"0 / {proj['total_shots']}" in win.flow_progress_lbl.text()
        assert "A+" in win.flow_continuity_pill.text()
        assert "labs.google" in win.flow_url_lbl.text()
        assert "~" in win.flow_eta_lbl.text()
        assert win.flow_projects_list.count() >= 1

        # Quick buttons have exact expected labels
        assert "Actualizar Estado" in win.btn_flow_refresh.text()
        assert "Auditar Continuidad" in win.btn_flow_audit.text()
        assert "Reparar Continuidad" in win.btn_flow_repair.text()
        assert "Reanudar Producción" in win.btn_flow_resume.text()
        assert "Pausar Producción" in win.btn_flow_pause.text()

        # 1. Audit Continuity button handler
        aud_out = win._flow_audit_continuity_from_ui()
        assert aud_out["ok"] is True
        assert aud_out["continuity_score"] >= 95
        assert "Auditoría completada" in win.flow_detail_view.toPlainText()

        # 2. Repair Continuity button handler: verify real or stubbed execution + defensive fallback
        if callable(getattr(rt.google_flow_manager, "repair_project_continuity", None)):
            rep_out = win._flow_repair_continuity_from_ui()
            assert rep_out["ok"] is True
            assert "Continuidad reparada" in win.flow_detail_view.toPlainText()
        else:
            # Defensive fallback when method is not yet present
            fallback_out = win._flow_repair_continuity_from_ui()
            assert fallback_out["ok"] is False
            assert fallback_out["error"] == "repair_project_continuity_unavailable"

            # When repair_project_continuity is present, UI displays before -> after summary
            monkeypatch.setattr(
                rt.google_flow_manager,
                "repair_project_continuity",
                lambda p="": {
                    "ok": True,
                    "action": "repair_continuity",
                    "project_slug": p or slug,
                    "before_score": 82,
                    "after_score": 98,
                    "fixed_count": 2,
                    "fixes_applied": ["Plano 1 anclado en Ingredients to Video", "Eje 180° restaurado"],
                },
                raising=False,
            )
            rep_stub = win._flow_repair_continuity_from_ui()
            assert rep_stub["ok"] is True
            assert "82/100 → 98/100" in win.flow_detail_view.toPlainText()

        # 3. Pause button handler
        pause_out = win._flow_pause_production_from_ui()
        assert pause_out["ok"] is True
        assert pause_out["action"] == "cancel"

        # 4. Resume button handler (dry_run + sync in test, never opens Chrome)
        monkeypatch.setattr(
            rt.google_flow_manager,
            "start_or_resume_production",
            lambda p="", **_kw: {
                "ok": True,
                "status": "starting",
                "project_slug": p or slug,
            },
        )
        res_out = win._flow_resume_production_from_ui(dry_run=True, run_in_background=False)
        assert res_out["ok"] is True
        assert "Producción Google Flow" in win.flow_detail_view.toPlainText()

        # 5. Live flow progress event triggers UI refresh and cleans up subscription on close
        rt.event_bus.publish("google_flow.progress", {"status": "generating", "project_slug": slug})
        win._poll_voice_events()
        win.close()
        app.processEvents()
        assert win._flow_sub_id is None
    finally:
        win.close()
        app.processEvents()
        rt.shutdown()


def test_api_studio_google_flow_control_and_repair_endpoints(
    tmp_path: Path,
    monkeypatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v82_api_flow"), offline=True)
    try:
        proj = _seed_cinema_project(rt, topic="Documental cinematográfico sobre glaciares andinos")
        slug = proj["project_slug"]

        app = create_api_app(rt)
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {rt.api_token}"}

        # 1. Auth strictly enforced (401 without token or wrong token, 403 foreign origin)
        assert client.post("/v1/studio/google-flow/repair-continuity", json={"project": slug}).status_code == 401
        assert client.post("/v1/studio/google-flow/control", json={"action": "status"}).status_code == 401
        assert (
            client.post(
                "/v1/studio/google-flow/control",
                headers={"Authorization": "Bearer wrong-token"},
                json={"action": "status"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/v1/studio/google-flow/control",
                headers={**headers, "Origin": "https://evil.example.com"},
                json={"action": "status"},
            ).status_code
            == 403
        )

        # 2. Input validation returns HTTP 400 cleanly
        r_bad_act = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "delete_everything"},
        )
        assert r_bad_act.status_code == 400
        assert "no soportada" in r_bad_act.json()["detail"].lower()

        r_bad_edit = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "edit_shot", "project": slug, "shot_number": 1},
        )
        assert r_bad_edit.status_code == 400

        r_bad_shot = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "edit_shot", "project": slug, "shot_number": 0, "new_direction": "Close-up"},
        )
        assert r_bad_shot.status_code == 400

        r_bad_max = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "resume", "project": slug, "max_shots": 0},
        )
        assert r_bad_max.status_code == 400

        # 3. Valid control actions succeed with HTTP 200
        assert ALLOWED_GOOGLE_FLOW_CONTROL_ACTIONS == frozenset({
            "status",
            "pause",
            "resume",
            "list",
            "audit_continuity",
            "repair_continuity",
            "edit_shot",
        })

        r_list = client.post("/v1/studio/google-flow/control", headers=headers, json={"action": "list"})
        assert r_list.status_code == 200 and r_list.json()["count"] >= 1

        r_status = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "status", "project": slug},
        )
        assert r_status.status_code == 200
        assert r_status.json()["project"]["project_slug"] == slug

        r_audit = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "audit_continuity", "project": slug},
        )
        assert r_audit.status_code == 200
        assert r_audit.json()["continuity_score"] >= 95

        r_edit = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={
                "action": "edit_shot",
                "project": slug,
                "shot_number": 2,
                "new_direction": "Plano medio con brisa helada cruzando el glaciar",
                "new_flow_mode": "Frames to Video",
            },
        )
        assert r_edit.status_code == 200
        assert r_edit.json()["action"] == "edit_shot"
        assert r_edit.json()["shot_number"] == 2

        r_pause = client.post(
            "/v1/studio/google-flow/control",
            headers=headers,
            json={"action": "pause", "project": slug},
        )
        assert r_pause.status_code == 200
        assert r_pause.json()["ok"] is True

        # 4. POST /v1/studio/google-flow/repair-continuity & control(action="repair_continuity")
        if callable(getattr(rt.google_flow_manager, "repair_project_continuity", None)):
            r_rep = client.post(
                "/v1/studio/google-flow/repair-continuity",
                headers=headers,
                json={"project": slug},
            )
            assert r_rep.status_code == 200
            rep_body = r_rep.json()
            assert rep_body["ok"] is True
            assert rep_body["action"] == "repair_continuity"
            assert rep_body["after_score"] >= rep_body["before_score"]

            r_ctrl_rep = client.post(
                "/v1/studio/google-flow/control",
                headers=headers,
                json={"action": "repair_continuity", "project": slug},
            )
            assert r_ctrl_rep.status_code == 200
            assert r_ctrl_rep.json()["action"] == "repair_continuity"
        else:
            # Verify exact route -> tool dispatch contract even before backend repair_continuity lands
            captured_calls: list[dict[str, Any]] = []
            orig_exec = rt.executor.execute_step

            def _spy_exec(**kwargs: Any):
                if kwargs.get("tool_name") == "google_flow_project_control" and (
                    kwargs.get("arguments") or {}
                ).get("action") == "repair_continuity":
                    captured_calls.append(dict(kwargs["arguments"]))
                    from jarvis.core.contracts import StepResult

                    return (
                        StepResult(
                            step_id="s1",
                            tool_name="google_flow_project_control",
                            ok=True,
                            verified=True,
                            output={
                                "ok": True,
                                "action": "repair_continuity",
                                "project_slug": slug,
                                "before_score": 84,
                                "after_score": 99,
                                "fixed_count": 2,
                                "fixes_applied": ["Anclado Plano 1", "Restaurado @protagonist"],
                            },
                        ),
                        None,
                        None,
                    )
                return orig_exec(**kwargs)

            monkeypatch.setattr(rt.executor, "execute_step", _spy_exec)
            r_rep = client.post(
                "/v1/studio/google-flow/repair-continuity",
                headers=headers,
                json={"project": slug},
            )
            assert r_rep.status_code == 200
            assert r_rep.json()["after_score"] == 99
            assert captured_calls[-1] == {"action": "repair_continuity", "project": slug}

            r_ctrl_rep = client.post(
                "/v1/studio/google-flow/control",
                headers=headers,
                json={"action": "repair_continuity", "project": slug},
            )
            assert r_ctrl_rep.status_code == 200
            assert captured_calls[-1] == {"action": "repair_continuity", "project": slug}
    finally:
        rt.shutdown()
