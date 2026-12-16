from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus
from jarvis.core.orchestrator import _format_flow_eta, _format_mission_results
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v82_vp") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


@pytest.mark.parametrize(
    "phrase",
    [
        "Repara continuidad de mi película",
        "Repara la continuidad del proyecto",
        "Corrige continuidad por favor",
        "Corrige la continuidad en Google Flow",
        "Arregla transiciones del último video",
        "Arregla la continuidad del proyecto",
        "Quiero un video de un minuto sobre volcanes",
        "Hazme un video de 1 minuto sobre Tokio",
        "Crea un video de 60 segundos sobre el océano",
        "Haz un video de 2 minutos sobre Marte",
    ],
)
def test_planner_classify_intent_recognizes_v82_phrases(phrase: str) -> None:
    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    intent = planner.classify_intent(phrase)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"


@pytest.mark.parametrize(
    "goal",
    [
        "Repara continuidad",
        "Repara la continuidad",
        "Corrige continuidad",
        "Corrige la continuidad del proyecto Google Flow",
        "Arregla transiciones de la película",
        "Arregla la continuidad",
    ],
)
def test_llm_routes_continuity_repair_to_project_control(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "google_flow_project_control"
    assert steps[0]["arguments"] == {"action": "repair_continuity"}


def test_llm_preserves_audit_and_supports_repair_delegation() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    steps_aud, ok_aud = heuristic._plan_clauses("Audita la continuidad y transiciones de la película")
    assert ok_aud is True and len(steps_aud) == 1
    assert steps_aud[0]["tool_name"] == "google_flow_project_control"
    assert steps_aud[0]["arguments"] == {"action": "audit_continuity"}

    steps_del, ok_del = heuristic._plan_clauses(
        "Delega al director de cine en Google Flow reparar la continuidad de la película"
    )
    assert ok_del is True and len(steps_del) == 1
    assert steps_del[0]["tool_name"] == "delegate_subagent_task"
    assert steps_del[0]["arguments"]["role"] == "google_flow_director"
    assert steps_del[0]["arguments"]["tool_name"] == "google_flow_project_control"
    assert steps_del[0]["arguments"]["arguments"] == {"action": "repair_continuity"}


@pytest.mark.parametrize(
    ("goal", "expected_dur", "expected_topic_token"),
    [
        ("Quiero un video de un minuto sobre un astronauta en Marte", 60, "astronauta"),
        ("Hazme un video de 1 minuto de cocina callejera en Tokio", 60, "cocina"),
        ("Crea un video de 60 segundos sobre una ciudad futurista", 60, "futurista"),
        ("Haz un video de 2 minutos sobre un explorador en un glaciar", 120, "explorador"),
        ("Quiero un video de minuto y medio sobre volcanes", 90, "volcanes"),
        ("Crea un video de 60 segundos", 60, ""),
        ("Quiero un video de un minuto sobre un robot que explora Marte y luego encuentra agua", 60, "robot"),
    ],
)
def test_llm_routes_natural_short_videos_to_cinema_never_write_file(
    goal: str,
    expected_dur: int,
    expected_topic_token: str,
) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "produce_cinema_film_google_flow"
    assert steps[0]["tool_name"] != "write_text_file"
    args = steps[0]["arguments"]
    assert args["duration_seconds"] == expected_dur
    if expected_topic_token:
        assert expected_topic_token in args["topic"].lower()


def test_llm_preserves_anime_and_non_video_routing_compatibility() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    # v76 anime compatibility preserved
    s_anime, ok_anime = heuristic._plan_clauses("Genera un video de anime de 2 minutos sobre cyberpunk")
    assert ok_anime is True and len(s_anime) == 1
    assert s_anime[0]["tool_name"] == "produce_anime_video_google_flow"
    assert s_anime[0]["arguments"]["duration_seconds"] == 120

    # Web search / deletion mentioning "video de 1 minuto" must NOT be hijacked into cinema production
    s_web, ok_web = heuristic._plan_clauses("Busca en la web un video de 1 minuto sobre ajedrez")
    assert ok_web is True and len(s_web) == 1
    assert s_web[0]["tool_name"] == "web_search"

    s_del, ok_del = heuristic._plan_clauses("Elimina el video de 1 minuto 'borrador.mp4'")
    assert ok_del is True and len(s_del) == 1
    assert s_del[0]["tool_name"] == "delete_file"


def test_orchestrator_formats_repair_continuity_and_realistic_flow_eta() -> None:
    # 1. repair_continuity summary
    t_rep = TaskState(
        correlation_id="c_rep",
        source="cli",
        scope="local",
        goal="Repara la continuidad",
        status=TaskStatus.SUCCEEDED,
        mode=OperatingMode.OPERATOR,
        step_results={
            "s1": {
                "output": {
                    "ok": True,
                    "action": "repair_continuity",
                    "project_slug": "astronauta-europa",
                    "before_score": 68,
                    "after_score": 100,
                    "fixed_count": 3,
                    "fixes_applied": ["Plano 1 forzado a Ingredients to Video", "Eje 180° restaurado en Plano 2"],
                    "continuity_audit": {"continuity_score": 100, "grade": "A+"},
                }
            }
        },
    )
    txt_rep = _format_mission_results(t_rep)
    assert "68/100 -> 100/100" in txt_rep
    assert "(A+)" in txt_rep
    assert "3 correcciones" in txt_rep
    assert "astronauta-europa" in txt_rep

    # 2. Realistic ETA on planned Google Flow cinema project (~35s/clip)
    t_cine = TaskState(
        correlation_id="c_cine",
        source="cli",
        scope="local",
        goal="Video de 1 minuto",
        status=TaskStatus.SUCCEEDED,
        mode=OperatingMode.OPERATOR,
        step_results={
            "s1": {
                "output": {
                    "project_type": "cinema_film",
                    "project_slug": "marte-60s",
                    "total_shots": 4,
                    "duration_seconds": 60,
                    "clip_seconds": 15,
                    "estimated_render_seconds": 140,
                    "style_label": "Sci-Fi",
                    "mode": "plan_only",
                    "storyboard_path": "data/workspace/film_projects/marte-60s/storyboard.md",
                    "continuity_audit": {"continuity_score": 100, "grade": "A+"},
                }
            }
        },
    )
    txt_cine = _format_mission_results(t_cine)
    assert "Google Flow Cine [marte-60s]" in txt_cine
    assert "15s/clip" in txt_cine
    assert "ETA ~2m 20s" in txt_cine

    # 3. Fallback ETA computation (~35s per shot) when estimated_render_seconds is absent
    assert _format_flow_eta({"total_shots": 8}) == "~4m 40s"
    assert _format_flow_eta({"total_shots": 1}) == "~35s"
    assert _format_flow_eta({"total_shots": 4, "completed_shots": 2}) == "~1m 10s"
    assert _format_flow_eta({"total_shots": 4, "completed_shots": 4, "estimated_render_seconds": 140}) == ""

    # 4. Active worker status includes prorated remaining ETA
    t_stat = TaskState(
        correlation_id="c_stat",
        source="cli",
        scope="local",
        goal="Estado Google Flow",
        status=TaskStatus.SUCCEEDED,
        mode=OperatingMode.OPERATOR,
        step_results={
            "s1": {
                "output": {
                    "active_worker": True,
                    "project": {
                        "project_slug": "marte-60s",
                        "completed_shots": 2,
                        "total_shots": 4,
                        "estimated_render_seconds": 140,
                        "production_status": "running",
                    },
                }
            }
        },
    )
    txt_stat = _format_mission_results(t_stat)
    assert "Estado Google Flow: marte-60s (2/4 planos, running, ETA ~1m 10s)" in txt_stat


def test_live_voice_strict_budgets_and_mandatory_phrases() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    mandatory_phrases = (
        "Eres NOVA",
        "EJECUCIÓN SILENCIOSA",
        "CONFIRMACIÓN ÚNICA AL FINAL",
        "VERIFICACIÓN WEB PRIMERO",
        "NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA",
        "control_laptop_system",
        "supervised_self_improve",
        "NO interrogues",
        "como inteligencia artificial no puedo dar opiniones",
        "No tengo la capacidad de reír",
    )
    for phrase in mandatory_phrases:
        assert phrase in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing mandatory phrase: {phrase}"


def test_extract_run_jarvis_tool_args_propagates_flat_flow_params() -> None:
    cinema_args = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "produce_cinema_film_google_flow",
        {
            "tool_name": "produce_cinema_film_google_flow",
            "query": "Astronauta en Marte",
            "duration_seconds": "60",
            "clip_seconds": "15s",
            "arguments": {"mode": "plan_only", "duration_seconds": None},
        },
    )
    assert cinema_args["topic"] == "Astronauta en Marte"
    assert cinema_args["duration_seconds"] == 60
    assert cinema_args["clip_seconds"] == 15
    assert cinema_args["mode"] == "plan_only"

    ctrl_args = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "google_flow_project_control",
        {
            "tool_name": "google_flow_project_control",
            "action": "  repair_continuity ",
            "project": "marte-60s",
            "duration_seconds": 60,
            "clip_seconds": 15,
            "arguments": {"action": ""},
        },
    )
    assert ctrl_args["action"] == "repair_continuity"
    assert ctrl_args["project"] == "marte-60s"
    assert ctrl_args["duration_seconds"] == 60
    assert ctrl_args["clip_seconds"] == 15

    ctrl_from_query = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "google_flow_project_control",
        {"tool_name": "google_flow_project_control", "query": "repair_continuity"},
    )
    assert ctrl_from_query["action"] == "repair_continuity"


@pytest.mark.asyncio
async def test_live_voice_run_jarvis_tool_dispatches_flat_cinema_params(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v82_live_flat"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        out = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "produce_cinema_film_google_flow",
                "query": "Cortometraje sobre un faro costero en tormenta",
                "duration_seconds": "60",
                "clip_seconds": "8",
                "mode": "plan_only",
            },
        )
        assert out["ok"] is True
        assert out["duration_seconds"] == 60
        assert out["total_shots"] == 8
        plan_data = json.loads(Path(out["plan_path"]).read_text(encoding="utf-8"))
        assert plan_data["clip_seconds"] == 8
        assert out["continuity_audit"]["continuity_score"] >= 95
    finally:
        bridge.stop()
        rt.shutdown()
