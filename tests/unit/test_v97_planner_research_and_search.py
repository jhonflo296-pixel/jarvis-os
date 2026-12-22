from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from jarvis.app import build_runtime
from jarvis.core.planner import SYSTEM_PLANNER_PROMPT, CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    _FIND_ON_SCREEN_RE,
    _RESEARCH_THEN_ACT_RE,
    LocalHeuristicPlannerProvider,
)
from jarvis.tools.registry import InMemoryToolRegistry


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v97_planner") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_planner() -> tuple[CognitivePlanner, LocalHeuristicPlannerProvider]:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    return CognitivePlanner(router, InMemoryToolRegistry()), heuristic


def test_v97_vincula_antigravity_plans_research_then_act_without_forced_chrome() -> None:
    planner, heuristic = _make_planner()
    goal = "vincula Antigravity con la aplicación de escritorio de Antigravity"

    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"
    assert _RESEARCH_THEN_ACT_RE.search(goal) is not None

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 2

    s1, s2 = steps
    assert s1["tool_name"] == "research_and_prepare_solution"
    assert s1["arguments"]["return_to_origin"] is True
    assert s1["arguments"]["open_in_chrome"] is False
    assert "Antigravity" in s1["arguments"]["query"]
    assert s1["arguments"].get("target_app") == "Antigravity"

    assert s2["tool_name"] == "operate_screen_and_web"
    assert s2["depends_on"] == [s1["step_id"]]
    assert s2["arguments"]["action"] == "run"
    assert s2["arguments"]["mode"] == "act"
    assert s2["arguments"]["speed"] == "turbo"
    assert s2["arguments"]["goal"] == goal
    assert s2["arguments"].get("target_app") == "Antigravity"
    assert str(s2["arguments"].get("target_app") or "").lower() != "chrome"
    assert "start_url" not in s2["arguments"]


def test_v97_investiga_en_chrome_y_hazlo_sets_open_in_chrome_and_return_to_origin() -> None:
    planner, heuristic = _make_planner()
    goal = "investiga en Chrome cómo configurar webhooks en Cloudflare y hazlo"

    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 2

    s1, s2 = steps
    assert s1["tool_name"] == "research_and_prepare_solution"
    assert s1["arguments"]["open_in_chrome"] is True
    assert s1["arguments"]["return_to_origin"] is True
    assert "webhooks" in s1["arguments"]["query"].lower()
    assert "cloudflare" in s1["arguments"]["query"].lower()
    assert str(s1["arguments"].get("target_app") or "").lower() != "chrome"

    assert s2["tool_name"] == "operate_screen_and_web"
    assert s2["depends_on"] == [s1["step_id"]]
    assert s2["arguments"]["action"] == "run"
    assert s2["arguments"]["mode"] == "act"
    assert s2["arguments"]["speed"] == "turbo"
    assert str(s2["arguments"].get("target_app") or "").lower() != "chrome"


@pytest.mark.parametrize(
    "goal",
    [
        "investiga cómo conectar Obsidian con Notion y aplícalo",
        "averigua cómo resolver este error de dependencias y hazlo",
        "resuelve este error en mi app",
        "conecta Codex con la aplicación de escritorio",
    ],
)
def test_v97_additional_research_first_phrases_emit_two_step_plan_without_chrome(goal: str) -> None:
    planner, heuristic = _make_planner()
    assert planner.classify_intent(goal).requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 2
    assert steps[0]["tool_name"] == "research_and_prepare_solution"
    assert steps[0]["arguments"]["return_to_origin"] is True
    assert steps[0]["arguments"]["open_in_chrome"] is False
    assert steps[1]["tool_name"] == "operate_screen_and_web"
    assert steps[1]["depends_on"] == [steps[0]["step_id"]]
    assert str(steps[1]["arguments"].get("target_app") or "").lower() != "chrome"


def test_v97_find_on_screen_sidebar_scroll_up_and_click() -> None:
    planner, heuristic = _make_planner()
    goal = "sube arriba y busca NOVA AGENT en la barra lateral y haz clic"

    assert planner.classify_intent(goal).requires_tools is True
    assert _FIND_ON_SCREEN_RE.search(goal) is not None

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "find_on_screen"
    args = steps[0]["arguments"]
    assert args["query"] == "NOVA AGENT"
    assert args["direction"] == "up"
    assert args["region"] == "sidebar"
    assert args["click_when_found"] is True
    assert args["highlight"] is True
    assert str(args.get("target_app") or "").lower() != "chrome"


def test_v97_find_on_screen_highlight_only_dominios_and_variants() -> None:
    planner, heuristic = _make_planner()

    goal1 = "busca en la pantalla la opción Dominios"
    assert planner.classify_intent(goal1).requires_tools is True
    steps1, ok1 = heuristic._plan_clauses(goal1)
    assert ok1 is True and len(steps1) == 1
    assert steps1[0]["tool_name"] == "find_on_screen"
    args1 = steps1[0]["arguments"]
    assert args1["query"] == "Dominios"
    assert args1["highlight"] is True
    assert args1["click_when_found"] is False
    assert args1["direction"] == "auto"
    assert args1["region"] == "auto"
    assert "target_app" not in args1

    goal2 = "encuentra la opción Dominios en la barra lateral"
    assert planner.classify_intent(goal2).requires_tools is True
    steps2, ok2 = heuristic._plan_clauses(goal2)
    assert ok2 is True and len(steps2) == 1
    assert steps2[0]["tool_name"] == "find_on_screen"
    assert steps2[0]["arguments"]["query"] == "Dominios"
    assert steps2[0]["arguments"]["region"] == "sidebar"
    assert steps2[0]["arguments"]["click_when_found"] is False

    goal3 = "sube arriba y busca el chat NOVA AGENT"
    steps3, ok3 = heuristic._plan_clauses(goal3)
    assert ok3 is True and len(steps3) == 1
    assert steps3[0]["tool_name"] == "find_on_screen"
    assert steps3[0]["arguments"]["query"] == "NOVA AGENT"
    assert steps3[0]["arguments"]["direction"] == "up"
    assert steps3[0]["arguments"]["click_when_found"] is False

    goal4 = "baja y busca Configuración y selecciónala"
    steps4, ok4 = heuristic._plan_clauses(goal4)
    assert ok4 is True and len(steps4) == 1
    assert steps4[0]["tool_name"] == "find_on_screen"
    assert steps4[0]["arguments"]["query"] == "Configuración"
    assert steps4[0]["arguments"]["direction"] == "down"
    assert steps4[0]["arguments"]["click_when_found"] is True


def test_v97_non_regressions_and_planner_prompt_documentation() -> None:
    planner, heuristic = _make_planner()

    # Pure web search still routes to web_search
    for web_q in (
        "busca en internet precio del dólar",
        "busca en internet noticias de IA",
        "Busca en la web cómo enlazar Yunamo con Cloudflare",
    ):
        s_web, ok_w = heuristic._plan_clauses(web_q)
        assert ok_w is True and len(s_web) == 1
        assert s_web[0]["tool_name"] == "web_search", (web_q, s_web)

    # Support claims still route to single-step operate_screen_and_web
    s_sup, ok_sup = heuristic._plan_clauses("haz una reclamación en Mercado Libre")
    assert ok_sup is True and len(s_sup) == 1
    assert s_sup[0]["tool_name"] == "operate_screen_and_web"
    assert "mercadolibre.com/ayuda" in str(s_sup[0]["arguments"].get("start_url") or "")

    # File search is NOT hijacked into find_on_screen or research_and_prepare_solution
    s_file, _ = heuristic._plan_clauses("busca archivos pdf")
    assert all(st.get("tool_name") not in ("find_on_screen", "research_and_prepare_solution") for st in s_file)

    # Casual chat remains non-tool
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False

    # SYSTEM_PLANNER_PROMPT documents both tools and forbids forcing target_app="Chrome"
    assert "research_and_prepare_solution" in SYSTEM_PLANNER_PROMPT
    assert "find_on_screen" in SYSTEM_PLANNER_PROMPT
    assert 'target_app="Chrome"' in SYSTEM_PLANNER_PROMPT


def test_v97_build_runtime_registers_research_and_find_on_screen_tools(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v97_rt"), offline=True)
    try:
        spec_research = rt.registry.get_spec("research_and_prepare_solution")
        spec_find = rt.registry.get_spec("find_on_screen")
        assert spec_research is not None
        assert spec_find is not None

        # Fast-path planner resolves both new workflows end-to-end against live registry
        plan_res = rt.planner.try_fast_build_plan(
            "t_v97_res",
            "vincula Antigravity con la aplicación de escritorio de Antigravity",
        )
        assert plan_res is not None
        assert [s.tool_name for s in plan_res.steps] == [
            "research_and_prepare_solution",
            "operate_screen_and_web",
        ]

        plan_find = rt.planner.try_fast_build_plan(
            "t_v97_find",
            "sube arriba y busca NOVA AGENT en la barra lateral y haz clic",
        )
        assert plan_find is not None
        assert [s.tool_name for s in plan_find.steps] == ["find_on_screen"]
        assert plan_find.steps[0].arguments["query"] == "NOVA AGENT"
    finally:
        rt.shutdown()
