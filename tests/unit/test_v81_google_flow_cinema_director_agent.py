from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from jarvis.api.routes import create_api_app
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, UserRequest
from jarvis.core.router import ModelRouter
from jarvis.tools.google_flow_anime import (
    GOOGLE_FLOW_CINEMA_SKILL_SLUG,
    GoogleFlowChromeDirector,
    GoogleFlowProductionManager,
    audit_film_continuity,
    build_anime_flow_production_plan,
    build_cinema_flow_production_plan,
    infer_cinema_style,
    install_google_flow_cinema_skill,
    parse_cinema_request_params,
)
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v81") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_infer_and_parse_cinema_request_params() -> None:
    assert infer_cinema_style("Astronauta perdido en Europa explorando un monolito orbital") == "sci_fi_epic"
    assert infer_cinema_style("Detective en un thriller neo-noir bajo lluvia nocturna") == "neo_noir_thriller"
    assert infer_cinema_style("Documental de naturaleza en un glaciar andino") == "documentary_cinematic"
    assert infer_cinema_style("Animación 3D estilo Pixar sobre un relojero inventor") == "animation_3d_cinema"
    assert infer_cinema_style("Historia anime cyberpunk en Tokio") == "cyberpunk_trigger"
    assert infer_cinema_style("Drama íntimo en estación ferroviaria") == "cinematic_live_action"

    p_sci = parse_cinema_request_params(
        "Crea una película consistente de 2 minutos en Google Flow con transiciones impecables sobre un astronauta perdido en Europa"
    )
    assert p_sci["duration_seconds"] == 120
    assert p_sci["aspect_ratio"] == "16:9"
    assert p_sci["style"] == "sci_fi_epic"
    assert p_sci["transition_style"] == "seamless_film"
    assert p_sci["mode"] == "automate"
    assert "astronauta" in p_sci["topic"].lower()

    p_plan = parse_cinema_request_params(
        "Planifica en borrador un cortometraje vertical neo-noir frenetico de 90 segundos sobre espías"
    )
    assert p_plan["duration_seconds"] == 90
    assert p_plan["aspect_ratio"] == "9:16"
    assert p_plan["style"] == "neo_noir_thriller"
    assert p_plan["transition_style"] == "kinetic_whip"
    assert p_plan["mode"] == "plan_only"


def test_build_cinema_plan_chained_transitions_and_audit(tmp_path: Path) -> None:
    out_root = tmp_path / "film_projects"
    plan = build_cinema_flow_production_plan(
        topic="Astronauta perdido en las grietas heladas de Europa",
        duration_seconds=120,
        clip_seconds=8,
        style="auto",
        aspect_ratio="16:9",
        transition_style="seamless_film",
        output_root=out_root,
    )
    assert plan["schema_version"] == "2.0"
    assert plan["project_type"] == "cinema_film"
    assert plan["director_agent"] == "google_flow_director"
    assert plan["style"] == "sci_fi_epic"
    assert plan["total_shots"] == 15

    # Triple ingredient lock & continuity bible
    ing_handles = {item["handle"] for item in plan["ingredients"]}
    assert ing_handles == {"@protagonist", "@location", "@style_lut"}
    assert plan["continuity_bible"]["screen_direction_axis"] == "left_to_right"

    shots = plan["shots"]
    assert len(shots) == 15
    assert shots[0]["flow_mode"] == "Ingredients to Video"
    assert shots[0]["transition_from_prev"] == "opening_poster_frame"
    assert any(s["flow_mode"] == "Frames to Video" for s in shots[1:])
    assert any(s["flow_mode"] == "Extend" for s in shots[1:])
    assert any(s["flow_mode"] == "Jump to" for s in shots[1:])

    # Verify strict end_frame -> start_frame chaining & LUT/audio blocks
    for i in range(1, len(shots)):
        assert shots[i]["start_frame_anchor"] == shots[i - 1]["end_frame_anchor"]
        assert shots[i - 1]["transition_to_next"] == shots[i]["transition_from_prev"]
        assert "@protagonist" in shots[i]["veo_prompt_en"]
        assert "[Medium & LUT:" in shots[i]["veo_prompt_en"]
        assert "[Audio:" in shots[i]["veo_prompt_en"]

    audit = plan["continuity_audit"]
    assert audit["ok"] is True
    assert audit["continuity_score"] >= 95
    assert audit["grade"] == "A+"
    assert audit["issues"] == []

    # Storyboard markdown persisted with cinema continuity sections
    assert Path(plan["plan_path"]).is_file()
    sb_text = Path(plan["storyboard_path"]).read_text(encoding="utf-8")
    assert "Biblia de Continuidad Cinematográfica" in sb_text
    assert "Frames to Video" in sb_text
    assert "Ingredients to Video" in sb_text

    # Negative tests for audit_film_continuity
    broken_mode = copy.deepcopy(plan)
    broken_mode["shots"][0]["flow_mode"] = "Text to Video"
    res_mode = audit_film_continuity(broken_mode)
    assert any("Plano 1" in iss for iss in res_mode["issues"])

    broken_axis = copy.deepcopy(plan)
    broken_axis["shots"][1]["act"] = broken_axis["shots"][0]["act"]
    broken_axis["shots"][1]["screen_direction"] = "right_to_left"
    broken_axis["shots"][1]["transition_from_prev"] = "frames_match_cut"
    res_axis = audit_film_continuity(broken_axis)
    assert any("180" in iss for iss in res_axis["issues"])

    broken_cam = copy.deepcopy(plan)
    broken_cam["shots"][2]["camera_move"] = "epic shot with cool camera vibe"
    res_cam = audit_film_continuity(broken_cam)
    assert any("vago" in iss.lower() for iss in res_cam["issues"])

    broken_aud = copy.deepcopy(plan)
    broken_aud["shots"][3]["audio_cues"] = ""
    res_aud = audit_film_continuity(broken_aud)
    assert any("audio" in iss.lower() for iss in res_aud["issues"])


def test_production_manager_executes_frames_extend_jump_and_lists_both_roots(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    class RecordingDirector(GoogleFlowChromeDirector):
        def execute_action(self, action: str, **kwargs):  # type: ignore[override]
            calls.append((action, str(kwargs.get("value") or "")))
            return super().execute_action(action, **kwargs)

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
    director = RecordingDirector(capture_service=fake_capture, secrets=fake_secrets)

    class DualSandbox:
        def __init__(self, ws: Path) -> None:
            self.allowed_roots = [ws]

        def validate(self, p: Path, require_exists: bool = False) -> Path:
            rp = Path(p).resolve()
            if require_exists and not rp.exists():
                raise FileNotFoundError(rp)
            return rp

    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    sandbox = DualSandbox(ws)

    cine_plan = build_cinema_flow_production_plan(
        topic="Persecución nocturna en viaducto",
        duration_seconds=32,
        clip_seconds=8,
        transition_style="seamless_film",
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    anime_plan = build_anime_flow_production_plan(
        topic="Duelo sakuga bajo tormenta",
        duration_seconds=16,
        clip_seconds=8,
        sandbox=sandbox,  # type: ignore[arg-type]
    )

    mgr = GoogleFlowProductionManager(director=director, sandbox=sandbox)  # type: ignore[arg-type]
    listed = mgr.list_projects()
    assert listed["ok"] is True
    assert listed["count"] >= 2
    slugs = {p["project_slug"] for p in listed["projects"]}
    assert {cine_plan["project_slug"], anime_plan["project_slug"]}.issubset(slugs)

    ok_ground = {
        "page_state": "scenebuilder",
        "render_in_progress": False,
        "ready_clips_count": 1,
        "found": True,
        "x_norm": 500,
        "y_norm": 820,
        "element_label": "Flow Control",
        "thought": "Control listo",
    }
    res_run = mgr.start_or_resume_production(
        cine_plan["plan_path"],
        max_shots=4,
        dry_run=True,
        run_in_background=False,
        grounding_override=ok_ground,
    )
    assert res_run["ok"] is True
    assert res_run["completed_shots"] == 4
    assert ("select_mode", "Ingredients to Video") in calls
    assert ("select_mode", "Frames to Video") in calls
    assert any(act == "extend_clip" for act, _ in calls)
    assert any(act == "add_to_scene" for act, _ in calls)

    audit_res = mgr.audit_project_continuity(cine_plan["project_slug"])
    assert audit_res["ok"] is True
    assert audit_res["continuity_score"] >= 95

    # Must still pause safely if login appears on Chrome screen
    paused = director.execute_action(
        "select_mode",
        value="Frames to Video",
        dry_run=False,
        grounding_override={"page_state": "login_required", "found": False, "x_norm": 500, "y_norm": 500},
    )
    assert paused["ok"] is False
    assert paused["paused_for_user"] is True


@pytest.mark.asyncio
async def test_supervisor_planner_api_and_voice_cinema_agent(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v81_rt"), offline=True)
    try:
        # 1. Clean boot invariant (12 Hermes skills), then install cinema skill + 5 lessons
        assert len(rt.hermes.list_skills()) == 12
        inst = install_google_flow_cinema_skill(rt.hermes, rt.learning)
        assert inst["ok"] is True
        assert inst["lessons_saved"] == 5
        viewed = rt.hermes.view_skill(GOOGLE_FLOW_CINEMA_SKILL_SLUG)
        assert viewed["ok"] is True
        assert "Frames to Video" in viewed["instructions"]

        # 2. Dedicated SpecialistAgent Perimeter in SupervisorAgent
        roles = {r["role"]: r for r in rt.supervisor.list_roles()}
        assert "google_flow_director" in roles
        spec_tools = set(roles["google_flow_director"]["allowed_tools"])
        assert {"produce_cinema_film_google_flow", "google_flow_chrome_action", "google_flow_project_control"}.issubset(spec_tools)
        assert "run_approved_shell" not in spec_tools

        res_ok, _, _ = rt.supervisor.delegate_action(
            role="google_flow_director",
            task_id="t_sup_ok",
            step_id="s1",
            correlation_id="test",
            tool_name="produce_cinema_film_google_flow",
            arguments={"topic": "Explorador en cúpula glacial", "duration_seconds": 32, "mode": "plan_only"},
            mode=OperatingMode.OPERATOR,
        )
        assert res_ok.ok is True
        assert res_ok.output["continuity_audit"]["continuity_score"] >= 95

        with pytest.raises(PermissionError):
            rt.supervisor.delegate_action(
                role="google_flow_director",
                task_id="t_sup_deny",
                step_id="s1",
                correlation_id="test",
                tool_name="run_approved_shell",
                arguments={"command": "dir"},
                mode=OperatingMode.OPERATOR,
            )

        # 3. Planner & Orchestrator routing for cinema vs audit vs delegation vs anime
        p_del = rt.planner.build_plan(
            "t_del",
            "Delega al director de cine en Google Flow planificar un cortometraje neo-noir sobre lluvia en París",
            {},
        )
        assert len(p_del.steps) == 1
        assert p_del.steps[0].tool_name == "delegate_subagent_task"
        assert p_del.steps[0].arguments["role"] == "google_flow_director"

        t_cine = rt.orchestrator.run_mission(
            UserRequest(
                text="Planifica en borrador una película consistente de 2 minutos en Google Flow con transiciones impecables sobre un astronauta perdido en Europa",
                source="cli",
                mode=OperatingMode.OPERATOR,
            )
        )
        assert t_cine.status.value == "succeeded"
        cine_out = next(iter(t_cine.step_results.values()))["output"]
        assert cine_out["project_type"] == "cinema_film"
        assert cine_out["continuity_audit"]["continuity_score"] >= 95
        assert "Google Flow Cine" in (t_cine.response_text or "")

        t_aud = rt.orchestrator.run_mission(
            UserRequest(
                text="Audita la continuidad y transiciones de la película en Google Flow",
                source="cli",
                mode=OperatingMode.OPERATOR,
            )
        )
        assert t_aud.status.value == "succeeded"
        aud_out = next(iter(t_aud.step_results.values()))["output"]
        assert aud_out["action"] == "audit_continuity"
        assert aud_out["continuity_score"] >= 95
        assert "Auditoría Continuidad Google Flow" in (t_aud.response_text or "")

        p_anime = rt.planner.build_plan("t_ani", "Genera un video de anime de 2 minutos sobre cyberpunk", {})
        assert p_anime.steps[0].tool_name == "produce_anime_video_google_flow"

        p_goku_1 = rt.planner.build_plan("t_gk1", "Crea un anime estilo anime de Goku viajando por todos los animes", {})
        assert len(p_goku_1.steps) == 1
        assert p_goku_1.steps[0].tool_name == "produce_cinema_film_google_flow"
        assert p_goku_1.steps[0].arguments["style"] == "shonen_action"

        p_goku_3m = rt.planner.build_plan(
            "t_gk2",
            "Haz una película estilo anime de 3 minutos de Goku viajando por todos los animes",
            {},
        )
        assert len(p_goku_3m.steps) == 1
        assert p_goku_3m.steps[0].tool_name == "produce_cinema_film_google_flow"
        assert p_goku_3m.steps[0].arguments["duration_seconds"] == 180
        assert p_goku_3m.steps[0].arguments["style"] == "shonen_action"

        # 4. FastAPI Studio endpoints enforce auth and return expected payloads
        app = create_api_app(rt)
        client = TestClient(app)
        headers = {"Authorization": f"Bearer {rt.api_token}"}

        assert client.get("/v1/studio/google-flow/projects").status_code == 401
        resp_prod = client.post(
            "/v1/studio/google-flow/produce",
            headers=headers,
            json={"topic": "Misión documental en el Ártico", "duration_seconds": 32, "mode": "plan_only"},
        )
        assert resp_prod.status_code == 200
        assert resp_prod.json()["continuity_audit"]["continuity_score"] >= 95

        resp_aud = client.post(
            "/v1/studio/google-flow/audit-continuity",
            headers=headers,
            json={"project": resp_prod.json()["project_slug"]},
        )
        assert resp_aud.status_code == 200
        assert resp_aud.json()["ok"] is True

        resp_list = client.get("/v1/studio/google-flow/projects", headers=headers)
        assert resp_list.status_code == 200
        assert resp_list.json()["count"] >= 2

        # 5. Live Voice handshake budgets and direct run_jarvis_tool dispatch
        assert len(LIVE_FAST_TOOLS) <= 8
        raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
        assert len(raw_compact) < 4000
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
        assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
        assert "NO interrogues" in VOICE_LIVE_COMPACT_INSTRUCTION
        assert "produce_cinema_film_google_flow" in {t.name for t in VOICE_TOOLS}

        bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
        try:
            voice_out = await bridge._run_voice_tool_body(
                "run_jarvis_tool",
                {
                    "tool_name": "produce_cinema_film_google_flow",
                    "query": "Película corta en Tokio bajo lluvia neón",
                    "arguments": {"duration_seconds": 24, "mode": "plan_only"},
                },
            )
            assert voice_out["ok"] is True
            assert voice_out["continuity_audit"]["continuity_score"] >= 95
        finally:
            bridge.stop()
    finally:
        rt.shutdown()


def test_live_llm_creative_screenplay_sanitization_and_router_timeout(tmp_path: Path) -> None:
    seen_timeouts: list[float | None] = []

    class FakeLLMWithTimeout:
        name = "fake_cloud"
        kind = "cloud"
        supports_web_search = False

        def is_available(self) -> bool:
            return True

        def generate(self, prompt: str, *, system: str = "", json_schema=None, timeout_s: float = 12.0):
            seen_timeouts.append(timeout_s)
            payload = {
                "creative_vision": {
                    "titulo_sugerido": "Goku: Odisea Multiversal Sakuga",
                    "premisa_es": "Goku salta por portales dimensionales visitando aldeas ninja, mares pirata y la Sociedad de Almas.",
                    "tema_emocional": "Alegría de superarse frente a cada nuevo mundo anime",
                    "simbolismo_visual": "Esfera dorada fractal que abre brechas entre universos",
                    "giro_narrativo": "Cada combate despierta un eco cromático distinto sin perder la forma base de Goku.",
                    "propuesta_creativa_alternativa": "Narrar cada portal como un whip-pan continuo de 8s.",
                },
                "protagonist_visual_es": "Son Goku en gi naranja e índigo con cabello negro en puntas icónico",
                "protagonist_visual_en": "Son Goku in iconic vibrant orange and indigo martial arts gi with spiky jet-black hair",
                "wardrobe_en": "orange martial arts gi with indigo undershirt, blue sash and weighted boots",
                "environment_en": "dimensional rift sky bridging Konoha rooftops, Grand Line ocean and Soul Society roofs",
                "beats": [
                    {
                        "act": "Acto 1 · Apertura y Escala" if i < 6 else ("Acto 2 · Tensión y Travesía" if i < 13 else ("Acto 3 · Clímax y Puente Lumínico" if i < 19 else "Acto 4 · Epílogo Inolvidable")),
                        "title_es": f"Salto dimensional mundo {i + 1}",
                        "action_en": f"crosses glowing dimensional gate into anime world sector {i + 1}",
                        "camera_move": "epic shot" if i == 2 else "40mm anamorphic dolly track at 1.4 m/s left-to-right",
                        "lighting_palette": "vibrant anime sunset amber and cyan portal highlights",
                        "audio_cues": "ki aura hum, wind rush, taiko percussion hit",
                        "director_notes_es": "Mantener gi naranja idéntico en todo el cruce.",
                        "lens_mm": "40mm anamorphic",
                        "framing": "Medium wide action",
                        "depth_layers": "FG drifting portal sparks / MG @protagonist / BG anime horizon",
                        "end_frame_anchor": f"@protagonist stabilized after leap into anime sector {i + 1}",
                    }
                    for i in range(23)
                ],
            }
            return {"ok": True, "text": f"```json\n{json.dumps(payload)}\n```", "json": None}

    router = ModelRouter(providers={"fake_cloud": FakeLLMWithTimeout()}, priority=["fake_cloud"], offline_only=False)  # type: ignore[dict-item]
    plan_3m = build_cinema_flow_production_plan(
        topic="Goku viajando por todos los animes",
        duration_seconds=180,
        clip_seconds=8,
        style="shonen_action",
        router=router,
        output_root=tmp_path / "film_projects",
    )
    assert seen_timeouts == [35.0]
    assert plan_3m["duration_seconds"] == 180
    assert plan_3m["total_shots"] == 23
    assert "Son Goku" in plan_3m["character_bible"]["protagonist_es"]
    assert "epic shot" not in plan_3m["shots"][2]["camera_move"].lower()
    assert "@protagonist" in plan_3m["shots"][2]["veo_prompt_en"]
    assert plan_3m["continuity_audit"]["ok"] is True
    assert plan_3m["continuity_audit"]["continuity_score"] >= 95

    # Legacy mock without `timeout_s` parameter also works cleanly via router
    class LegacyNoTimeoutMock:
        name = "legacy"
        kind = "cloud"

        def is_available(self) -> bool:
            return True

        def generate(self, prompt: str, *, system: str = "", json_schema=None):
            return {"ok": True, "text": "ok"}

    legacy_router = ModelRouter(providers={"legacy": LegacyNoTimeoutMock()}, priority=["legacy"], offline_only=False)  # type: ignore[dict-item]
    leg_res = legacy_router.route_and_generate("hola", timeout_s=10.0)
    assert leg_res["ok"] is True
