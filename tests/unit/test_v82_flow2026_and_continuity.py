from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jarvis.tools.google_flow_anime import (
    _FLOW_ACTION_SPECS,
    ESTIMATED_RENDER_SECONDS_PER_CLIP,
    GOOGLE_FLOW_2026_URL,
    GoogleFlowChromeDirector,
    GoogleFlowProductionManager,
    _build_copyright_safe_visual_prompt,
    audit_film_continuity,
    build_anime_flow_production_plan,
    build_cinema_flow_production_plan,
    parse_cinema_request_params,
    register_google_flow_tools,
    repair_film_continuity,
)
from jarvis.tools.registry import InMemoryToolRegistry


class _TempSandbox:
    def __init__(self, root: Path) -> None:
        self.allowed_roots = [root]

    def validate(self, p: Path, require_exists: bool = False) -> Path:
        rp = Path(p).resolve()
        if require_exists and not rp.exists():
            raise FileNotFoundError(rp)
        return rp


def _fake_capture() -> Any:
    return SimpleNamespace(
        capture_screen=lambda **_kw: {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fakejpeg",
            "window_title": "Flow - Google Chrome",
        }
    )


def _fake_secrets() -> Any:
    return SimpleNamespace(get_secret=lambda _k: "")


def test_clip_seconds_4_to_15_render_estimation_and_parser(tmp_path: Path) -> None:
    # Parser detects 15s / rapido / rápido / acelera and "un minuto"
    p_fast = parse_cinema_request_params("Crea un video rápido de un minuto sobre un samurai en Tokio")
    assert p_fast["duration_seconds"] == 60
    assert p_fast["clip_seconds"] == 15

    p_15s = parse_cinema_request_params("Haz una película de 2 minutos con clips de 15s sobre un astronauta en Marte")
    assert p_15s["duration_seconds"] == 120
    assert p_15s["clip_seconds"] == 15

    p_15seg = parse_cinema_request_params("Produce un cortometraje de 90 segundos en 15 segundos por plano sobre espías")
    assert p_15seg["duration_seconds"] == 90
    assert p_15seg["clip_seconds"] == 15

    p_accel = parse_cinema_request_params("Acelera la película de 2 minutos sobre un detective noir")
    assert p_accel["duration_seconds"] == 120
    assert p_accel["clip_seconds"] == 15

    p_clip_only = parse_cinema_request_params("Genera una película con clips de 15s sobre exploración espacial")
    assert p_clip_only["duration_seconds"] == 120
    assert p_clip_only["clip_seconds"] == 15

    p_default = parse_cinema_request_params("Crea una película de 2 minutos sobre un astronauta perdido en Europa")
    assert p_default["duration_seconds"] == 120
    assert p_default["clip_seconds"] == 8

    # Cinema plan supports 4..15s clips (default 8s) with ~35s/clip render estimate
    cine_15 = build_cinema_flow_production_plan(
        topic="Odisea espacial en Europa",
        duration_seconds=60,
        clip_seconds=15,
        output_root=tmp_path / "film_projects",
    )
    assert cine_15["clip_seconds"] == 15
    assert cine_15["total_shots"] == 4
    assert cine_15["estimated_render_seconds"] == 4 * ESTIMATED_RENDER_SECONDS_PER_CLIP
    assert cine_15["continuity_audit"]["ok"] is True
    assert cine_15["continuity_audit"]["continuity_score"] >= 95

    cine_clamped_high = build_cinema_flow_production_plan(
        topic="Prueba limite superior",
        duration_seconds=60,
        clip_seconds=30,
        output_root=tmp_path / "film_projects",
    )
    assert cine_clamped_high["clip_seconds"] == 15

    cine_clamped_low = build_cinema_flow_production_plan(
        topic="Prueba limite inferior",
        duration_seconds=16,
        clip_seconds=2,
        output_root=tmp_path / "film_projects",
    )
    assert cine_clamped_low["clip_seconds"] == 4
    assert cine_clamped_low["total_shots"] == 4
    assert cine_clamped_low["estimated_render_seconds"] == 4 * 35

    # Anime plan also supports 4..15s clips + estimated_render_seconds
    anime_15 = build_anime_flow_production_plan(
        topic="Duelo sakuga en ruinas flotantes",
        duration_seconds=90,
        clip_seconds=15,
        output_root=tmp_path / "anime_projects",
    )
    assert anime_15["clip_seconds"] == 15
    assert anime_15["total_shots"] == 6
    assert anime_15["estimated_render_seconds"] == 6 * ESTIMATED_RENDER_SECONDS_PER_CLIP
    assert "Render estimado" in Path(anime_15["storyboard_path"]).read_text(encoding="utf-8")


def test_flow_2026_attach_reference_clip_chaining_and_pause_safety(tmp_path: Path) -> None:
    assert "attach_reference_clip" in _FLOW_ACTION_SPECS
    assert "Agregar a la instrucción" in _FLOW_ACTION_SPECS["attach_reference_clip"][0]

    calls: list[tuple[str, str]] = []

    class RecordingDirector(GoogleFlowChromeDirector):
        def execute_action(self, action: str, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
            calls.append((action, str(kwargs.get("value") or "")))
            return super().execute_action(action, **kwargs)

    director = RecordingDirector(capture_service=_fake_capture(), secrets=_fake_secrets())

    # Direct dry_run execution of attach_reference_clip works and pauses on login/captcha
    ok_ground = {
        "page_state": "project_editor",
        "render_in_progress": False,
        "ready_clips_count": 1,
        "found": True,
        "x_norm": 420,
        "y_norm": 890,
        "element_label": "Botón + Agregar a la instrucción",
        "thought": "Botón '+' ubicado en barra inferior",
    }
    direct_res = director.execute_action(
        "attach_reference_clip",
        value="clip anterior",
        dry_run=True,
        grounding_override=ok_ground,
    )
    assert direct_res["ok"] is True
    assert direct_res["action"] == "attach_reference_clip"
    assert direct_res["input_method"] == "attach_reference_clip"

    paused_res = director.execute_action(
        "attach_reference_clip",
        dry_run=True,
        grounding_override={"page_state": "captcha_blocked", "found": False, "x_norm": 500, "y_norm": 500},
    )
    assert paused_res["ok"] is False
    assert paused_res["paused_for_user"] is True

    # Production loop on flow.google.com chains attach_reference_clip on Frames to Video shots (>1)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    sandbox = _TempSandbox(ws)
    plan = build_cinema_flow_production_plan(
        topic="Persecución cyberpunk nocturna",
        duration_seconds=45,
        clip_seconds=15,
        transition_style="seamless_film",
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    plan["studio_url"] = GOOGLE_FLOW_2026_URL
    # Ensure shot 2 is Frames to Video to test 2026 chaining directly
    plan["shots"][1]["flow_mode"] = "Frames to Video"
    plan["shots"][1]["transition_from_prev"] = "frames_match_cut"
    Path(plan["plan_path"]).write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")

    calls.clear()
    mgr = GoogleFlowProductionManager(director=director, sandbox=sandbox)  # type: ignore[arg-type]
    run_res = mgr.start_or_resume_production(
        plan["plan_path"],
        max_shots=2,
        dry_run=True,
        run_in_background=False,
        grounding_override=ok_ground,
    )
    assert run_res["ok"] is True
    assert run_res["completed_shots"] == 2
    action_names = [a for a, _ in calls]
    assert "attach_reference_clip" in action_names
    idx_frames = calls.index(("select_mode", "Frames to Video"))
    idx_attach = action_names.index("attach_reference_clip")
    assert idx_attach == idx_frames + 1
    assert action_names[idx_attach + 1] == "submit_prompt"


def test_copyright_safe_visual_prompt_and_policy_error_banner_fallback(tmp_path: Path) -> None:
    raw = (
        "[Medium & LUT: 65mm IMAX Kodak 5219] "
        "[Ingredients Lock: @protagonist (Son Goku from Dragon Ball arriving at Konoha from Naruto and One Piece)] "
        "[Audio: taiko percussion]"
    )
    safe = _build_copyright_safe_visual_prompt(raw)
    for forbidden in ("goku", "dragon ball", "konoha", "naruto", "one piece", "imax", "kodak"):
        assert forbidden not in safe.lower()
    assert "@protagonist" in safe
    assert "[Medium & LUT:" in safe
    assert "[Audio:" in safe

    # Simulate Google Flow returning error_banner on first submit_prompt, then succeeding on copyright-safe retry
    submitted_prompts: list[str] = []

    class PolicyBannerDirector(GoogleFlowChromeDirector):
        def execute_action(self, action: str, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
            if action == "submit_prompt":
                p_txt = str(kwargs.get("prompt_text") or "")
                submitted_prompts.append(p_txt)
                if len(submitted_prompts) == 1:
                    return {
                        "ok": False,
                        "action": "submit_prompt",
                        "page_state": "error_banner",
                        "error": "Policy violation: copyrighted character name detected.",
                    }
                return {
                    "ok": True,
                    "dry_run": True,
                    "action": "submit_prompt",
                    "page_state": "generating",
                    "input_method": "clipboard_ctrl_v",
                }
            return super().execute_action(action, **kwargs)

    director = PolicyBannerDirector(capture_service=_fake_capture(), secrets=_fake_secrets())
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    sandbox = _TempSandbox(ws)
    plan = build_cinema_flow_production_plan(
        topic="Goku viajando a Konoha en estilo Naruto",
        duration_seconds=30,
        clip_seconds=15,
        sandbox=sandbox,  # type: ignore[arg-type]
    )

    mgr = GoogleFlowProductionManager(director=director, sandbox=sandbox)  # type: ignore[arg-type]
    res = mgr.start_or_resume_production(
        plan["plan_path"],
        max_shots=1,
        dry_run=True,
        run_in_background=False,
        grounding_override={
            "page_state": "project_editor",
            "render_in_progress": False,
            "ready_clips_count": 1,
            "found": True,
            "x_norm": 500,
            "y_norm": 820,
            "element_label": "Flow Control",
            "thought": "OK",
        },
    )
    assert res["ok"] is True
    assert res["completed_shots"] == 1
    assert len(submitted_prompts) == 2
    assert "goku" in submitted_prompts[0].lower()
    assert "goku" not in submitted_prompts[1].lower()
    assert "konoha" not in submitted_prompts[1].lower()

    saved = json.loads(Path(plan["plan_path"]).read_text(encoding="utf-8"))
    assert saved["shots"][0]["policy_fallback_used"] is True
    assert saved["shots"][0]["status"] == "completed"
    assert saved["shots"][0]["attempts"] == 2
    assert "copyright-safe fallback" in saved["shots"][0]["last_note"]

    # Also verify _wait_for_render exits immediately on error_banner (no timeout wait)
    wait_err = director.execute_action(
        "wait_for_render",
        max_wait_s=30.0,
        dry_run=False,
        grounding_override={
            "page_state": "error_banner",
            "render_in_progress": False,
            "found": False,
            "thought": "Banner de política detectado",
        },
    )
    assert wait_err["ok"] is False
    assert wait_err["page_state"] == "error_banner"
    assert wait_err["policy_error"] is True


def test_custom_beats_integrated_in_offline_cinema_plan(tmp_path: Path) -> None:
    beats = [
        "portal dimensional se abre y absorbe al héroe",
        "llegada a Konoha durante el discurso del enemigo",
    ]
    plan = build_cinema_flow_production_plan(
        topic="Viaje multiversal anime",
        duration_seconds=60,
        clip_seconds=15,
        custom_beats=beats,
        output_root=tmp_path / "film_projects",
    )
    assert plan["custom_beats"] == beats
    assert plan["total_shots"] == 4
    all_prompts = " ".join(s["veo_prompt_en"] for s in plan["shots"]).lower()
    all_notes = " ".join(s["director_notes_es"] for s in plan["shots"]).lower()
    for beat in beats:
        assert beat.lower() in all_prompts
        assert beat.lower() in all_notes
    assert plan["continuity_audit"]["ok"] is True
    assert plan["continuity_audit"]["continuity_score"] >= 95

    # Even when more custom beats than shots are passed, none are dropped
    many_beats = ["acto inicial en el puente", "explosión de luz azul", "duelo en la azotea", "cierre silencioso"]
    compact_plan = build_cinema_flow_production_plan(
        topic="Corto compacto",
        duration_seconds=30,
        clip_seconds=15,
        custom_beats=many_beats,
        output_root=tmp_path / "film_projects",
    )
    assert compact_plan["total_shots"] == 2
    compact_prompts = " ".join(s["veo_prompt_en"] for s in compact_plan["shots"]).lower()
    for beat in many_beats:
        assert beat.lower() in compact_prompts


def test_repair_film_continuity_manager_and_project_control_contract(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    sandbox = _TempSandbox(ws)

    plan = build_cinema_flow_production_plan(
        topic="Astronauta investigando grietas de Europa",
        duration_seconds=60,
        clip_seconds=15,
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    assert plan["continuity_audit"]["continuity_score"] == 100

    # Inject every continuity defect audited by audit_film_continuity
    broken = copy.deepcopy(plan)
    broken["character_bible"]["character_sheet_prompt_en"] = ""
    broken["ingredients"] = []
    broken["shots"][0]["flow_mode"] = "Text to Video"
    broken["shots"][0]["veo_prompt_en"] = "Plain prompt without style, reference, or sound."
    broken["shots"][0]["start_frame_anchor"] = ""
    broken["shots"][1]["act"] = broken["shots"][0]["act"]
    broken["shots"][1]["screen_direction"] = "right_to_left"
    broken["shots"][1]["transition_from_prev"] = "invalid_jump"
    broken["shots"][1]["end_frame_anchor"] = ""
    broken["shots"][2]["camera_move"] = "epic shot with cool camera"
    broken["shots"][2]["veo_prompt_en"] += " awesome"
    broken["shots"][3]["flow_mode"] = "Text to Video"
    broken["shots"][3]["audio_cues"] = ""
    broken["shots"][3]["veo_prompt_en"] = broken["shots"][3]["veo_prompt_en"].split("[Audio:")[0].strip()

    pre_audit = audit_film_continuity(broken)
    assert pre_audit["ok"] is False
    assert pre_audit["continuity_score"] < 60

    rep = repair_film_continuity(broken)
    assert set(rep.keys()) == {
        "ok",
        "before_score",
        "after_score",
        "fixed_count",
        "fixes_applied",
        "continuity_audit",
    }
    assert rep["ok"] is True
    assert rep["before_score"] == pre_audit["continuity_score"]
    assert rep["after_score"] == 100
    assert rep["fixed_count"] == len(rep["fixes_applied"])
    assert rep["fixed_count"] >= 8
    assert rep["continuity_audit"]["grade"] == "A+"
    assert rep["continuity_audit"]["issues"] == []
    assert broken["shots"][0]["flow_mode"] == "Ingredients to Video"
    assert broken["shots"][1]["screen_direction"] == "left_to_right"

    # Second run is idempotent
    rep2 = repair_film_continuity(broken)
    assert rep2["ok"] is True
    assert rep2["before_score"] == 100
    assert rep2["after_score"] == 100
    assert rep2["fixed_count"] == 0
    assert rep2["fixes_applied"] == []

    # Persist broken plan to disk and repair via Manager + google_flow_project_control tool
    broken_on_disk = copy.deepcopy(plan)
    broken_on_disk["shots"][0]["flow_mode"] = "Text to Video"
    broken_on_disk["shots"][1]["camera_move"] = "epic shot"
    broken_on_disk["shots"][2]["audio_cues"] = ""
    Path(broken_on_disk["plan_path"]).write_text(
        json.dumps(broken_on_disk, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    registry = InMemoryToolRegistry()
    manager = register_google_flow_tools(
        registry,
        sandbox=sandbox,  # type: ignore[arg-type]
        capture_service=_fake_capture(),
        secrets=_fake_secrets(),
    )

    ctrl_tool = registry.get("google_flow_project_control")
    assert ctrl_tool is not None
    tool_out = ctrl_tool.handler(
        {"action": "repair_continuity", "project": broken_on_disk["project_slug"]}
    )
    assert ctrl_tool.verifier is not None
    assert ctrl_tool.verifier({"action": "repair_continuity"}, tool_out).verified is True
    assert tool_out["action"] == "repair_continuity"
    assert tool_out["ok"] is True
    assert tool_out["project_slug"] == broken_on_disk["project_slug"]
    assert tool_out["title"] == broken_on_disk["title"]
    assert tool_out["plan_path"] == broken_on_disk["plan_path"]
    assert tool_out["before_score"] < 90
    assert tool_out["after_score"] == 100
    assert tool_out["fixed_count"] >= 3
    assert tool_out["continuity_audit"]["ok"] is True

    # Also verify produce_cinema_film_google_flow propagates custom_beats + clip_seconds + estimated_render_seconds
    prod_tool = registry.get("produce_cinema_film_google_flow")
    assert prod_tool is not None
    prod_out = prod_tool.handler(
        {
            "topic": "Video rápido de un minuto sobre un portal hacia Konoha",
            "mode": "plan_only",
            "custom_beats": ["portal dimensional se abre y absorbe al héroe"],
        }
    )
    assert prod_out["ok"] is True
    assert prod_out["duration_seconds"] == 60
    assert prod_out["clip_seconds"] == 15
    assert prod_out["total_shots"] == 4
    assert prod_out["estimated_render_seconds"] == 4 * ESTIMATED_RENDER_SECONDS_PER_CLIP
    assert "portal dimensional" in prod_out["first_shot_prompt"].lower()

    # Reload from disk to verify persistence and check manager status exposes clip_seconds & render estimate
    reloaded = json.loads(Path(broken_on_disk["plan_path"]).read_text(encoding="utf-8"))
    assert reloaded["continuity_audit"]["continuity_score"] == 100
    assert reloaded["shots"][0]["flow_mode"] == "Ingredients to Video"

    status = manager.get_status(broken_on_disk["project_slug"])
    assert status["ok"] is True
    assert status["project"]["clip_seconds"] == 15
    assert status["project"]["estimated_render_seconds"] == 4 * ESTIMATED_RENDER_SECONDS_PER_CLIP

    # Non-existent project on an empty sandbox returns structured error
    empty_mgr = GoogleFlowProductionManager(
        director=GoogleFlowChromeDirector(capture_service=_fake_capture(), secrets=_fake_secrets()),
        sandbox=_TempSandbox(tmp_path / "empty_ws"),  # type: ignore[arg-type]
    )
    missing_res = empty_mgr.repair_project_continuity("inexistente")
    assert missing_res["ok"] is False
    assert missing_res["action"] == "repair_continuity"
