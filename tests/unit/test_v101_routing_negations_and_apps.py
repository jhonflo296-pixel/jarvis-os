from __future__ import annotations

import inspect
import shutil
from pathlib import Path
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import PlanStep, RiskLevel, ToolSpec
from jarvis.core.planner import SYSTEM_PLANNER_PROMPT, CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    LocalHeuristicPlannerProvider,
    _extract_calculator_expression,
    _filter_negated_steps,
    _strip_negated_action_clauses,
    extract_negated_action_categories,
    is_pure_consultation_request,
)
from jarvis.tools.registry import InMemoryToolRegistry


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v101_routing") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _register_stub_tool(registry: InMemoryToolRegistry, name: str) -> None:
    registry.register(
        ToolSpec(
            name=name,
            description=f"Stub {name}",
            risk_level=RiskLevel.R1,
            parameters_schema={},
        ),
        lambda _args: {"ok": True},
    )


def _make_planner(*tool_names: str) -> tuple[CognitivePlanner, LocalHeuristicPlannerProvider, InMemoryToolRegistry]:
    heuristic = LocalHeuristicPlannerProvider()
    reg = InMemoryToolRegistry()
    for tname in tool_names:
        _register_stub_tool(reg, tname)
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    return CognitivePlanner(router, reg), heuristic, reg


# ---------------------------------------------------------------------------
# 1. Windows Calculator & Desktop App Operations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("goal", "expected_expr"),
    [
        ("Usa la Calculadora para calcular 17 por 23.", "17 * 23"),
        ("Calcula 17 por 23 usando la Calculadora", "17 * 23"),
        ("Calcula 17 * 23 en la Calculadora", "17 * 23"),
        ("Multiplica 17 por 23 en la calculadora de Windows", "17 * 23"),
        ("Usa la Calculadora de Windows 11 para calcular 17 por 23.", "17 * 23"),
        ("En la Calculadora calcula 17 por 23", "17 * 23"),
        ("Abre la Calculadora y calcula 17 por 23", "17 * 23"),
        ("Abre la Calculadora y luego calcula 17 por 23", "17 * 23"),
        ("Suma 45 más 19 en la calculadora", "45 + 19"),
        ("Resta 100 menos 37 en la calculadora", "100 - 37"),
        ("Divide 144 entre 12 usando la Calculadora", "144 / 12"),
        ("Usa la calculadora para dividir 144 por 12", "144 / 12"),
        ("Usa la calculadora para sumar 12 y 8", "12 + 8"),
        ("Calcula 3,5 por 2 en la Calculadora", "3.5 * 2"),
    ],
)
def test_v101_calculator_operation_prompts_route_to_operate_desktop_app(
    goal: str,
    expected_expr: str,
) -> None:
    planner, heuristic, _ = _make_planner("operate_desktop_app", "open_application")

    assert is_pure_consultation_request(goal) is False
    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    assert _extract_calculator_expression(goal) == expected_expr

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True, (goal, steps)
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_desktop_app"
    args = steps[0]["arguments"]
    assert args["app"] == "calculadora"
    assert args["action"] == "calculate"
    assert args["expression"] == expected_expr
    assert args["goal"] == goal
    assert args["launch_if_missing"] is True

    fast_plan = planner.try_fast_build_plan("t_calc", goal)
    assert fast_plan is not None
    assert len(fast_plan.steps) == 1
    assert fast_plan.steps[0].tool_name == "operate_desktop_app"


@pytest.mark.parametrize(
    ("goal", "expected_text"),
    [
        ("Usa Bloc de notas para escribir 'hola mundo'", "hola mundo"),
        ('Usa Notepad para escribir "lista de tareas"', "lista de tareas"),
        ("En el Bloc de notas escribe hola NOVA", "hola NOVA"),
        ("Abre Bloc de notas y escribe 'prueba v101'", "prueba v101"),
    ],
)
def test_v101_notepad_operation_prompts_route_to_operate_desktop_app_never_write_file(
    goal: str,
    expected_text: str,
) -> None:
    planner, heuristic, _ = _make_planner("operate_desktop_app", "write_text_file")

    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True, (goal, steps)
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "operate_desktop_app"
    assert steps[0]["tool_name"] != "write_text_file"
    args = steps[0]["arguments"]
    assert args["app"] == "bloc de notas"
    assert args["action"] == "type_text"
    assert args["text"] == expected_text
    assert args["launch_if_missing"] is True


@pytest.mark.parametrize(
    ("goal", "expected_app"),
    [
        ("Usa Excel para ordenar esta tabla", "Excel"),
        ("Usa Paint para dibujar un cuadrado", "Paint"),
        ("Usa la aplicación MiAppLocal para exportar el reporte", "MiAppLocal"),
        ("En Excel ordena esta tabla", "Excel"),
        ("En Paint dibuja un círculo", "Paint"),
    ],
)
def test_v101_generic_desktop_app_operations_classify_as_tools_and_route_to_ui_control(
    goal: str,
    expected_app: str,
) -> None:
    planner, heuristic, _ = _make_planner("operate_screen_and_web")

    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True, (goal, steps)
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    assert steps[0]["arguments"]["target_app"] == expected_app
    assert steps[0]["arguments"]["action"] == "run"
    assert steps[0]["arguments"]["mode"] == "act"


# ---------------------------------------------------------------------------
# 2. Pure Math & Abstract Spanish Remain Fast Conversation (steps=[])
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "¿Cuánto es 17 por 23?",
        "Solo responde: ¿cuánto es 17 por 23?",
        "Calcula 17 por 23",
        "Multiplica 17 por 23",
        "Usa un ejemplo para explicar la gravedad",
        "Usa tu imaginación para contar una historia breve",
    ],
)
def test_v101_pure_math_and_non_app_prompts_stay_conversation_with_empty_steps(goal: str) -> None:
    planner, heuristic, _ = _make_planner("operate_desktop_app", "operate_screen_and_web")

    intent = planner.classify_intent(goal)
    assert intent.name == "conversation", (goal, intent)
    assert intent.requires_tools is False, (goal, intent)

    steps, _ = heuristic._plan_clauses(goal)
    assert steps == [], (goal, steps)

    plan = planner.build_plan("t_math_chat", goal, {})
    assert plan.steps == []


def test_v101_browser_use_prompt_still_routes_to_browser_not_desktop_app() -> None:
    planner, heuristic, _ = _make_planner("open_browser_url", "operate_screen_and_web")
    goal = "Usa Chrome para abrir YouTube"
    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_browser_url"
    assert steps[0]["arguments"]["url"] == "https://www.youtube.com"


# ---------------------------------------------------------------------------
# 3. Screen Visual Q&A vs. Capability Introspection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior.",
        "¿Qué ves en mi pantalla ahora?",
        "Lee el texto del botón rojo arriba",
        "¿Qué texto aparece en el botón rojo de la parte superior?",
        "Mira la pantalla actual y dime qué dice el botón rojo sin cambiar nada",
    ],
)
def test_v101_visual_screen_qa_routes_to_analyze_screen_and_uia_with_ocr_and_question(goal: str) -> None:
    planner, heuristic, _ = _make_planner("analyze_screen_and_uia")

    assert is_pure_consultation_request(goal) is False
    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True, (goal, steps)
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "analyze_screen_and_uia"
    args = steps[0]["arguments"]
    assert args["with_ocr"] is True
    assert args["include_screenshot"] is True
    assert args["question"] == goal


@pytest.mark.parametrize(
    "goal",
    [
        "¿Qué capacidades tienes para ver la pantalla? Responde sin cambiar nada.",
        "¿Qué capacidades tienes para ver la pantalla?",
        "¿Qué capacidades y configuración tienes actualmente para ver la pantalla, conversar por voz y controlar aplicaciones? Responde sin cambiar nada.",
    ],
)
def test_v101_capability_introspection_stays_conversation_zero_llm_plan(goal: str) -> None:
    class _ForbiddenRouter:
        def __init__(self) -> None:
            self.calls = 0

        def route_and_generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "ok": True,
                "json": {
                    "steps": [{"step_id": "s1", "title": "bad", "tool_name": "analyze_screen_and_uia", "arguments": {}}]
                },
            }

    forbidden = _ForbiddenRouter()
    planner = CognitivePlanner(forbidden, InMemoryToolRegistry())  # type: ignore[arg-type]

    assert is_pure_consultation_request(goal) is True
    intent = planner.classify_intent(goal)
    assert intent.name == "conversation"
    assert intent.requires_tools is False

    plan = planner.build_plan("t_cap", goal, {})
    assert plan.steps == []
    assert forbidden.calls == 0


# ---------------------------------------------------------------------------
# 4. Negation Safety Guards (v100 + v101)
# ---------------------------------------------------------------------------


def test_v101_negated_calculator_opens_only_calc_never_operates() -> None:
    planner, heuristic, _ = _make_planner("open_application", "operate_desktop_app", "operate_screen_and_web")

    for goal in (
        "Abre la Calculadora, sin pulsar nada ni calcular nada.",
        "Abre la Calculadora y no pulses ningún botón ni calcules nada",
        "Abre la calculadora sin calcular nada",
    ):
        cleaned, cats = _strip_negated_action_clauses(goal)
        assert "ui_operate" in cats, (goal, cats)
        assert "calcular" not in cleaned.lower()
        assert "pulsar" not in cleaned.lower()

        intent = planner.classify_intent(goal)
        assert intent.name == "task_execution"
        assert intent.requires_tools is True

        steps, complete = heuristic._plan_clauses(goal)
        assert complete is True, (goal, steps)
        assert len(steps) == 1, (goal, steps)
        assert steps[0]["tool_name"] == "open_application"
        assert steps[0]["arguments"]["app"] == "calc"


def test_v101_negated_notepad_still_opens_only_notepad() -> None:
    planner, heuristic, _ = _make_planner("open_application", "operate_desktop_app", "write_text_file")
    goal = "Abre Bloc de notas, sin escribir ni guardar nada."

    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_application"
    assert steps[0]["arguments"]["app"] == "bloc de notas"


@pytest.mark.parametrize(
    "goal",
    [
        "No mires la pantalla ni captures nada, solo responde: ¿cuánto es 17 por 23?",
        "No mires la pantalla ni captures nada, dime qué hora es",
        "No mires la pantalla ni captures nada",
    ],
)
def test_v101_negated_screen_observation_stays_conversation_and_empty_steps(goal: str) -> None:
    planner, heuristic, _ = _make_planner("analyze_screen_and_uia", "get_digital_context")

    cats = extract_negated_action_categories(goal)
    assert "screen" in cats, (goal, cats)

    intent = planner.classify_intent(goal)
    assert intent.name == "conversation"
    assert intent.requires_tools is False

    steps, _ = heuristic._plan_clauses(goal)
    assert steps == []


def test_v101_post_plan_negation_filter_strips_rogue_ui_and_screen_tools() -> None:
    calc_steps = [
        PlanStep(step_id="s1", title="Open", tool_name="open_application", arguments={"app": "calc"}),
        PlanStep(
            step_id="s2",
            title="Operate forbidden",
            tool_name="operate_desktop_app",
            arguments={"app": "calculadora", "action": "calculate", "expression": "17 * 23"},
            depends_on=["s1"],
        ),
    ]
    kept_calc = _filter_negated_steps("Abre la Calculadora, sin pulsar nada ni calcular nada.", calc_steps)
    assert [s.tool_name for s in kept_calc] == ["open_application"]

    notepad_steps = [
        PlanStep(step_id="s1", title="Open", tool_name="open_application", arguments={"app": "bloc de notas"}),
        PlanStep(
            step_id="s2",
            title="Type forbidden",
            tool_name="operate_desktop_app",
            arguments={"app": "bloc de notas", "action": "type_text", "text": "hola"},
            depends_on=["s1"],
        ),
    ]
    kept_np = _filter_negated_steps("Abre Bloc de notas, sin escribir ni guardar nada.", notepad_steps)
    assert [s.tool_name for s in kept_np] == ["open_application"]

    screen_steps = [
        PlanStep(
            step_id="s1",
            title="Capture forbidden",
            tool_name="analyze_screen_and_uia",
            arguments={"with_ocr": True},
        )
    ]
    kept_scr = _filter_negated_steps("No mires la pantalla ni captures nada, dime qué hora es", screen_steps)
    assert kept_scr == []


# ---------------------------------------------------------------------------
# 5. Modularity, Prompt Contract & Isolated Runtime Integration
# ---------------------------------------------------------------------------


def test_v101_planner_modularity_and_prompt_contract() -> None:
    lines, _ = inspect.getsourcelines(LocalHeuristicPlannerProvider._plan_single_clause)
    assert len(lines) <= 40, f"_plan_single_clause grew to {len(lines)} lines"
    assert "operate_desktop_app" in SYSTEM_PLANNER_PROMPT
    assert "analyze_screen_and_uia" in SYSTEM_PLANNER_PROMPT


def test_v101_isolated_runtime_fast_plan_routing(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        # Visual Q&A resolves against live registry
        p_vis = rt.planner.try_fast_build_plan(
            "t_vis",
            "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior.",
        )
        assert p_vis is not None
        assert [s.tool_name for s in p_vis.steps] == ["analyze_screen_and_uia"]
        assert p_vis.steps[0].arguments["with_ocr"] is True

        # Negated Calculator & Notepad open ONLY the app
        p_calc_neg = rt.planner.try_fast_build_plan(
            "t_calc_neg",
            "Abre la Calculadora, sin pulsar nada ni calcular nada.",
        )
        assert p_calc_neg is not None
        assert [s.tool_name for s in p_calc_neg.steps] == ["open_application"]
        assert p_calc_neg.steps[0].arguments["app"] == "calc"

        p_np_neg = rt.planner.try_fast_build_plan(
            "t_np_neg",
            "Abre Bloc de notas, sin escribir ni guardar nada.",
        )
        assert p_np_neg is not None
        assert [s.tool_name for s in p_np_neg.steps] == ["open_application"]
        assert p_np_neg.steps[0].arguments["app"] == "bloc de notas"

        # Pure math & negated screen stay conversation with empty steps
        assert rt.planner.classify_intent("¿Cuánto es 17 por 23?").requires_tools is False
        p_no_scr = rt.planner.try_fast_build_plan(
            "t_no_scr",
            "No mires la pantalla ni captures nada, solo responde: ¿cuánto es 17 por 23?",
        )
        assert p_no_scr is not None
        assert p_no_scr.steps == []

        # Calculator operation resolves against live registry with operate_desktop_app
        assert rt.registry.get_spec("operate_desktop_app") is not None
        p_calc_op = rt.planner.try_fast_build_plan(
            "t_calc_op",
            "Usa la Calculadora para calcular 17 por 23.",
        )
        assert p_calc_op is not None
        assert [s.tool_name for s in p_calc_op.steps] == ["operate_desktop_app"]
        assert p_calc_op.steps[0].arguments["action"] == "calculate"
        assert p_calc_op.steps[0].arguments["expression"] == "17 * 23"

        # Notepad operation resolves against live registry with operate_desktop_app
        p_np_op = rt.planner.try_fast_build_plan(
            "t_np_op",
            "Usa Bloc de notas para escribir 'hola mundo'",
        )
        assert p_np_op is not None
        assert [s.tool_name for s in p_np_op.steps] == ["operate_desktop_app"]
        assert p_np_op.steps[0].arguments["action"] == "type_text"
        assert p_np_op.steps[0].arguments["text"] == "hola mundo"
    finally:
        rt.shutdown()
