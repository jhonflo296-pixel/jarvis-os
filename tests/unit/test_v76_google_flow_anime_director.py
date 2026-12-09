from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.tools.browser import PLATFORM_SHORTCUTS
from jarvis.tools.google_flow_anime import (
    GOOGLE_FLOW_STUDIO_URL,
    GoogleFlowChromeDirector,
    GoogleFlowProductionManager,
    analyze_google_flow_screen,
    build_anime_flow_production_plan,
    install_google_flow_anime_skill,
    parse_anime_request_params,
)
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v76") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_parse_anime_request_params_and_shortcuts() -> None:
    assert PLATFORM_SHORTCUTS["google flow"] == GOOGLE_FLOW_STUDIO_URL

    p2 = parse_anime_request_params("Genera un video de anime de 2 minutos sobre una batalla cyberpunk en Tokio")
    assert p2["duration_seconds"] == 120
    assert p2["aspect_ratio"] == "16:9"
    assert p2["style"] == "cyberpunk_trigger"
    assert p2["mode"] == "automate"

    p3 = parse_anime_request_params("Piensa cómo podría ser un corto anime vertical de 3.5 minutos bajo lluvia al atardecer")
    assert p3["duration_seconds"] == 210
    assert p3["aspect_ratio"] == "9:16"
    assert p3["style"] == "cinematic_shinkai"
    assert p3["mode"] == "plan_only"

    p90 = parse_anime_request_params("Haz un video de anime de 90 segundos sobre espadachines")
    assert p90["duration_seconds"] == 90
    assert p90["style"] == "shonen_action"


def test_build_2min_and_3min_creative_anime_plans_on_disk(tmp_path: Path) -> None:
    out_root = tmp_path / "anime_projects"
    plan_2m = build_anime_flow_production_plan(
        topic="Duelo de espadachines sobre ruinas flotantes bajo tormenta",
        duration_seconds=120,
        clip_seconds=8,
        style="auto",
        aspect_ratio="16:9",
        output_root=out_root,
    )
    assert plan_2m["duration_seconds"] == 120
    assert plan_2m["total_shots"] == 15
    assert plan_2m["style"] == "shonen_action"
    assert plan_2m["creative_vision"]["premisa_es"]
    assert plan_2m["creative_vision"]["giro_narrativo"]
    assert plan_2m["creative_vision"]["propuesta_creativa_alternativa"]
    assert "@protagonist" in plan_2m["character_bible"]["character_sheet_prompt_en"] or "turnaround" in plan_2m["character_bible"]["character_sheet_prompt_en"]

    shots = plan_2m["shots"]
    assert len(shots) == 15
    assert shots[0]["flow_mode"] == "Ingredients to Video"
    assert any(s["flow_mode"] == "Extend" for s in shots[1:])
    assert any(s["flow_mode"] == "Jump to" for s in shots[1:])
    for sh in shots:
        assert "[Style:" in sh["veo_prompt_en"]
        assert "[Camera:" in sh["veo_prompt_en"]
        assert "[Audio:" in sh["veo_prompt_en"]

    assert Path(plan_2m["plan_path"]).is_file()
    assert Path(plan_2m["storyboard_path"]).is_file()
    sb_txt = Path(plan_2m["storyboard_path"]).read_text(encoding="utf-8")
    assert "Ingredients to Video" in sb_txt
    assert "Visión Creativa de Directora" in sb_txt

    plan_3m = build_anime_flow_production_plan(
        topic="Viaje mágico por islas sobre nubes",
        duration_seconds=180,
        clip_seconds=8,
        output_root=out_root,
    )
    assert plan_3m["total_shots"] == 23
    assert plan_3m["style"] == "ghibli_painterly"


def test_google_flow_chrome_director_actions_and_auth_captcha_pause(tmp_path: Path) -> None:
    fake_capture = SimpleNamespace(
        capture_screen=lambda **_kw: {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fakejpeg",
            "window_title": "Flow - Google Chrome",
        }
    )
    fake_secrets = SimpleNamespace(get_secret=lambda _k: "")
    director = GoogleFlowChromeDirector(capture_service=fake_capture, secrets=fake_secrets)

    # Interactive actions work cleanly in dry_run with grounding_override
    for act in ("inspect_state", "new_project", "select_mode", "submit_prompt", "add_to_scene", "open_scenebuilder", "extend_clip", "jump_to_scene", "download_or_export"):
        res = director.execute_action(
            act,
            prompt_text="2D anime shot",
            value="Ingredients to Video",
            dry_run=True,
            grounding_override={
                "page_state": "scenebuilder",
                "render_in_progress": False,
                "ready_clips_count": 1,
                "found": True,
                "x_norm": 500,
                "y_norm": 820,
                "element_label": f"Control {act}",
                "thought": "Control ubicado correctamente",
            },
        )
        assert res["ok"] is True
        assert res["page_state"] == "scenebuilder"

    # Never bypass Google Login or CAPTCHA
    for blocked_state in ("login_required", "captcha_blocked"):
        paused = director.execute_action(
            "submit_prompt",
            prompt_text="test",
            dry_run=False,
            grounding_override={
                "page_state": blocked_state,
                "found": True,
                "x_norm": 500,
                "y_norm": 500,
                "thought": "Pantalla bloqueada",
            },
        )
        assert paused["ok"] is False
        assert paused["paused_for_user"] is True
        assert paused["page_state"] == blocked_state

    vis_parsed = analyze_google_flow_screen(
        b"",
        1280,
        720,
        goal="check",
        target_description="button",
        api_key="",
        override_result='{"page_state": "clip_ready", "render_in_progress": false, "ready_clips_count": 2, "found": true, "x_norm": 250, "y_norm": 500}',
    )
    assert vis_parsed["page_state"] == "clip_ready"
    assert vis_parsed["px"] == 320 and vis_parsed["py"] == 360

    # ProductionManager saves checkpoints per shot and stops cleanly if login appears
    plan = build_anime_flow_production_plan(
        topic="Misterio en el tren nocturno",
        duration_seconds=24,
        clip_seconds=8,
        output_root=tmp_path / "anime_projects",
    )
    mgr = GoogleFlowProductionManager(director=director)
    sync_res = mgr.start_or_resume_production(
        plan["plan_path"],
        max_shots=2,
        dry_run=True,
        run_in_background=False,
        grounding_override={
            "page_state": "project_editor",
            "render_in_progress": False,
            "ready_clips_count": 1,
            "found": True,
            "x_norm": 520,
            "y_norm": 780,
            "element_label": "Prompt/Extend",
            "thought": "Listo en editor",
        },
    )
    assert sync_res["ok"] is True
    assert sync_res["processed_now"] == 2
    saved = json.loads(Path(plan["plan_path"]).read_text(encoding="utf-8"))
    assert saved["completed_shots"] == 2
    assert saved["shots"][0]["status"] == "completed"
    assert saved["shots"][1]["status"] == "completed"
    assert saved["shots"][2]["status"] == "pending"


@pytest.mark.asyncio
async def test_runtime_planner_skill_install_and_voice_integration(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v76_rt"), offline=True)
    try:
        # Clean boot preserves exactly 12 default Hermes practical skills (test_v62 invariant)
        assert len(rt.hermes.list_skills()) == 12

        # Installing the Google Flow anime skill persists SKILL.md + 5 ContinuousLearning lessons
        inst = install_google_flow_anime_skill(rt.hermes, rt.learning)
        assert inst["ok"] is True
        assert inst["lessons_saved"] == 5
        viewed = rt.hermes.view_skill("experto-google-flow-director-anime")
        assert viewed["ok"] is True
        assert "Scenebuilder" in viewed["instructions"]
        recalled = rt.learning.recall("google flow anime")
        assert recalled["count"] >= 5

        # End-to-end creative planning mission via Orchestrator
        t_plan = rt.orchestrator.run_mission(
            UserRequest(
                text="Piensa cómo podría ser un video de anime de 2 minutos sobre una hacker cyberpunk bajo lluvia neón",
                source="cli",
                mode=OperatingMode.OPERATOR,
            )
        )
        assert t_plan.status.value == "succeeded"
        out_plan = next(iter(t_plan.step_results.values()))["output"]
        assert out_plan["mode"] == "plan_only"
        assert out_plan["total_shots"] == 15
        assert out_plan["duration_seconds"] == 120
        assert Path(out_plan["plan_path"]).is_file()

        # Check project status and edit a specific shot
        t_stat = rt.orchestrator.run_mission(
            UserRequest(text="Cómo va el progreso del proyecto anime en Google Flow", source="cli", mode=OperatingMode.OPERATOR)
        )
        assert t_stat.status.value == "succeeded"
        stat_out = next(iter(t_stat.step_results.values()))["output"]
        assert stat_out["project"]["total_shots"] == 15

        t_edit = rt.orchestrator.run_mission(
            UserRequest(
                text="Edita el plano 3 del proyecto anime en Google Flow con giro orbital en cámara lenta",
                source="cli",
                mode=OperatingMode.OPERATOR,
            )
        )
        assert t_edit.status.value == "succeeded"
        edit_out = next(iter(t_edit.step_results.values()))["output"]
        assert edit_out["shot_number"] == 3
        assert "giro orbital" in edit_out["updated_shot"]["veo_prompt_en"].lower()

        # CognitivePlanner maps Google Flow extend command deterministically
        p_ext = rt.planner.build_plan("t_ext", "Extiende la escena en Google Flow", {})
        assert len(p_ext.steps) == 1
        assert p_ext.steps[0].tool_name == "google_flow_chrome_action"
        assert p_ext.steps[0].arguments["action"] == "extend_clip"

        # Live Voice invariants + direct dispatcher invocation
        assert len(LIVE_FAST_TOOLS) <= 8
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
        voice_names = {t.name for t in VOICE_TOOLS}
        assert {"produce_anime_video_google_flow", "google_flow_chrome_action", "google_flow_project_control"}.issubset(voice_names)

        bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
        try:
            pb_res = await bridge._run_voice_tool_body(
                "run_jarvis_tool",
                {"tool_name": "google_flow_project_control", "arguments": {"action": "playbook"}},
            )
            assert pb_res["ok"] is True
            assert pb_res["studio_url"] == GOOGLE_FLOW_STUDIO_URL
            assert "Ingredients to Video" in pb_res["playbook"]
        finally:
            bridge.stop()
    finally:
        rt.shutdown()
