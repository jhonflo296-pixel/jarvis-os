from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import PlanStep, RiskLevel, ToolSpec
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    LocalHeuristicPlannerProvider,
    _filter_negated_steps,
    _strip_negated_action_clauses,
    extract_negated_action_categories,
    is_pure_consultation_request,
)
from jarvis.tools.registry import InMemoryToolRegistry


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v100_neg") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_planner() -> tuple[CognitivePlanner, LocalHeuristicPlannerProvider]:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    return CognitivePlanner(router, InMemoryToolRegistry()), heuristic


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


def test_v100_notepad_exact_production_bug_sin_escribir_ni_guardar_nada() -> None:
    planner, heuristic = _make_planner()
    goal = "Abre Bloc de notas, sin escribir ni guardar nada."

    cleaned, cats = _strip_negated_action_clauses(goal)
    assert "escribir" not in cleaned.lower()
    assert "guardar" not in cleaned.lower()
    assert "write" in cats

    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_application"
    assert steps[0]["arguments"]["app"] == "bloc de notas"
    assert all(
        st["tool_name"] not in ("write_text_file", "open_workspace_document", "delete_file", "generate_document")
        for st in steps
    )


def test_v100_notepad_exact_production_bug_no_escribas_ningun_archivo() -> None:
    planner, heuristic = _make_planner()
    goal = "Abre Bloc de notas, no escribas ningún archivo"

    cleaned, cats = _strip_negated_action_clauses(goal)
    assert "archivo" not in cleaned.lower()
    assert "write" in cats

    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_application"
    assert steps[0]["arguments"]["app"] == "bloc de notas"


@pytest.mark.parametrize(
    ("goal", "expected_tool", "expected_arg_key", "expected_arg_val"),
    [
        ("Abre la calculadora sin guardar nada", "open_application", "app", "calc"),
        ("Abre Calculadora y no crees ni guardes ningún archivo", "open_application", "app", "calc"),
        ("Abre Word pero no crees ni modifiques ningún archivo", "open_or_focus_app", "app_name", "Word"),
        ("Abre Bloc de notas sin modificar ni borrar notas", "open_application", "app", "bloc de notas"),
        ("Abre Paint, no guardes nada ni abras Chrome", "open_or_focus_app", "app_name", "Paint"),
        ("Solo abre Excel, no escribas nada", "open_or_focus_app", "app_name", "Excel"),
        ("Abre Bloc de notas; no escribas nada", "open_application", "app", "bloc de notas"),
    ],
)
def test_v100_negated_app_open_variants_open_only_requested_app(
    goal: str,
    expected_tool: str,
    expected_arg_key: str,
    expected_arg_val: str,
) -> None:
    planner, heuristic = _make_planner()
    assert is_pure_consultation_request(goal) is False
    assert planner.classify_intent(goal).requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True, (goal, steps)
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == expected_tool
    assert steps[0]["arguments"][expected_arg_key] == expected_arg_val
    assert all(
        st["tool_name"]
        not in (
            "write_text_file",
            "open_workspace_document",
            "delete_file",
            "generate_document",
            "organize_directory",
            "open_browser_url",
        )
        for st in steps
    )


@pytest.mark.parametrize(
    ("goal", "expected_cat"),
    [
        ("No borres el archivo test.txt", "delete"),
        ("No escribas ningún archivo", "write"),
        ("No guardes ni modifiques ningún documento", "write"),
        ("No abras Chrome", "browser"),
    ],
)
def test_v100_pure_negation_commands_emit_zero_tools(goal: str, expected_cat: str) -> None:
    planner, heuristic = _make_planner()
    cats = extract_negated_action_categories(goal)
    assert expected_cat in cats

    intent = planner.classify_intent(goal)
    assert intent.requires_tools is False
    assert intent.name == "conversation"
    assert heuristic._plan_single_clause(goal) == []

    fast_plan = planner.try_fast_build_plan("t_pure_neg", goal)
    assert fast_plan is not None
    assert fast_plan.steps == []


@pytest.mark.parametrize(
    "goal",
    [
        (
            "¿Qué capacidades y configuración tienes actualmente para ver la pantalla, "
            "conversar por voz y controlar aplicaciones? ¿Qué falta o se puede mejorar "
            "para acercarte a un asistente como Skydive? Responde sin cambiar nada."
        ),
        (
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y "
            "tu control del escritorio? No ejecutes acciones ni cambies nada."
        ),
        "¿Cómo funciona tu modo de ver la pantalla y hablar por voz?",
        "Explica cómo funcionas para ver la pantalla y controlar aplicaciones.",
        "¿Qué falta o se puede mejorar en tu configuración actual?",
    ],
)
def test_v100_consultation_and_advisory_questions_require_no_tools_and_skip_llm_plan(goal: str) -> None:
    class _ForbiddenPlanRouter:
        def __init__(self) -> None:
            self.calls = 0

        def route_and_generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "ok": True,
                "json": {
                    "steps": [
                        {"step_id": "s1", "title": "bad", "tool_name": "analyze_screen_and_uia", "arguments": {}}
                    ]
                },
            }

    forbidden_router = _ForbiddenPlanRouter()
    planner = CognitivePlanner(forbidden_router, InMemoryToolRegistry())  # type: ignore[arg-type]
    heuristic = LocalHeuristicPlannerProvider()

    assert is_pure_consultation_request(goal) is True
    intent = planner.classify_intent(goal)
    assert intent.name == "conversation"
    assert intent.requires_tools is False
    assert heuristic._plan_single_clause(goal) == []

    plan = planner.build_plan("t_consult", goal, {})
    assert plan.steps == []
    assert forbidden_router.calls == 0


@pytest.mark.parametrize(
    ("goal", "expected_tool", "expected_arg_subset"),
    [
        ("¿Qué ves en mi pantalla?", "analyze_screen_and_uia", {"with_ocr": True}),
        ("¿Qué estás viendo en mi pantalla?", "analyze_screen_and_uia", {"with_ocr": True}),
        ("¿Qué tengo en la pantalla?", "get_digital_context", {"refresh_vision": True}),
        ("Analiza mi pantalla", "analyze_screen_and_uia", {"with_ocr": True}),
        ("Crea un archivo 'nota.txt' con hola", "write_text_file", {"path": "nota.txt"}),
        ("Abre el archivo 'informe.pdf'", "open_workspace_document", {"path_or_query": "informe.pdf", "format_hint": "pdf"}),
        ("Abre Blender en mi escritorio", "open_or_focus_app", {"app_name": "Blender"}),
        ("Abre ChatGPT sin abrir Google Chrome", "open_or_focus_app", {"app_name": "ChatGPT"}),
        ("¿Qué sabes sobre arquitectura?", "recall_learned_knowledge", {}),
        ("¿Qué aprendiste ayer?", "recall_learned_knowledge", {}),
        ("Busca en internet noticias de IA", "web_search", {}),
    ],
)
def test_v100_positive_non_regressions(
    goal: str,
    expected_tool: str,
    expected_arg_subset: dict[str, Any],
) -> None:
    planner, heuristic = _make_planner()
    assert is_pure_consultation_request(goal) is False
    assert planner.classify_intent(goal).requires_tools is True

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) >= 1
    assert steps[0]["tool_name"] == expected_tool
    for k, v in expected_arg_subset.items():
        assert steps[0]["arguments"].get(k) == v


def test_v100_quoted_negation_literal_does_not_block_file_write() -> None:
    planner, heuristic = _make_planner()
    goal = "Crea un archivo 'nota.txt' con 'no escribas nada'"
    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "write_text_file"
    assert steps[0]["arguments"]["path"] == "nota.txt"


def test_v100_post_plan_negation_filter_blocks_mocked_llm_mutating_steps() -> None:
    reg = InMemoryToolRegistry()
    for tname in (
        "open_or_focus_app",
        "write_text_file",
        "delete_file",
        "open_workspace_document",
        "generate_document",
        "organize_directory",
    ):
        _register_stub_tool(reg, tname)

    class _RogueLLMRouter:
        def __init__(self) -> None:
            self.calls = 0

        def route_and_generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "ok": True,
                "json": {
                    "steps": [
                        {
                            "step_id": "s1",
                            "title": "Abrir app",
                            "tool_name": "open_or_focus_app",
                            "arguments": {"app_name": "MiAppEspecial"},
                        },
                        {
                            "step_id": "s2",
                            "title": "Escribir archivo prohibido",
                            "tool_name": "write_text_file",
                            "arguments": {"path": "data/workspace/nota.txt", "content": "x"},
                            "depends_on": ["s1"],
                        },
                        {
                            "step_id": "s3",
                            "title": "Abrir doc prohibido",
                            "tool_name": "open_workspace_document",
                            "arguments": {"path_or_query": "nota.txt"},
                            "depends_on": ["s2"],
                        },
                    ]
                },
            }

    rogue = _RogueLLMRouter()
    planner = CognitivePlanner(rogue, reg)  # type: ignore[arg-type]

    # Prompt falls through to LLM (not matched by fast heuristic), then filter strips forbidden tools
    goal = "Prepara la sesión de trabajo con calma, pero no escribas ni guardes ningún archivo"
    plan = planner.build_plan("t_rogue", goal, {})
    assert rogue.calls == 1
    assert [s.tool_name for s in plan.steps] == ["open_or_focus_app"]

    # Direct helper check on PlanStep objects with delete negation + dependency cleanup
    raw_steps = [
        PlanStep(step_id="s1", title="Delete", tool_name="delete_file", arguments={"path": "a.txt"}),
        PlanStep(step_id="s2", title="Open", tool_name="open_application", arguments={"app": "calc"}, depends_on=["s1"]),
    ]
    filtered = _filter_negated_steps("Abre calculadora sin borrar nada", raw_steps)
    assert [s.tool_name for s in filtered] == ["open_application"]
    assert filtered[0].depends_on == []


def test_v100_end_to_end_runtime_fast_plan_for_production_bugs(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    try:
        p1 = rt.planner.try_fast_build_plan("t1", "Abre Bloc de notas, sin escribir ni guardar nada.")
        assert p1 is not None
        assert [s.tool_name for s in p1.steps] == ["open_application"]
        assert p1.steps[0].arguments["app"] == "bloc de notas"

        p2 = rt.planner.try_fast_build_plan("t2", "Abre Bloc de notas, no escribas ningún archivo")
        assert p2 is not None
        assert [s.tool_name for s in p2.steps] == ["open_application"]
        assert p2.steps[0].arguments["app"] == "bloc de notas"

        p3 = rt.planner.try_fast_build_plan(
            "t3",
            "¿Qué capacidades y configuración tienes actualmente para ver la pantalla, conversar por voz y controlar aplicaciones? ¿Qué falta o se puede mejorar para acercarte a un asistente como Skydive? Responde sin cambiar nada.",
        )
        assert p3 is not None
        assert p3.steps == []

        p4 = rt.planner.try_fast_build_plan(
            "t4",
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y tu control del escritorio? No ejecutes acciones ni cambies nada.",
        )
        assert p4 is not None
        assert p4.steps == []
    finally:
        rt.shutdown()
