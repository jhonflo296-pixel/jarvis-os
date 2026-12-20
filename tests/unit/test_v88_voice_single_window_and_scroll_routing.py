from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v88") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


@pytest.mark.asyncio
async def test_live_voice_deduplicates_overlapping_operate_screen_and_web_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v88_dedup"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        executed_calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_exec(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            task_id: str = "",
            step_id: str = "s1",
            sync_fast: bool = False,
        ) -> Any:
            executed_calls.append((tool_name, dict(arguments)))
            if tool_name == "operate_screen_and_web" and str(arguments.get("action") or "run") == "run":
                started.set()
                await release.wait()
            return SimpleNamespace(
                ok=True,
                output={"ok": True, "status": "completed", "summary_es": "Listo."},
                verified=True,
                error=None,
            )

        monkeypatch.setattr(bridge, "_execute_via_executor", _fake_exec)

        t1 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {
                    "action": "run",
                    "mode": "act",
                    "speed": "turbo",
                    "goal": "Abre mi correo y revisa cuántas suscripciones tengo",
                },
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert bridge._visual_op_inflight is True

        # Exact duplicate while inflight -> immediate deduplicated response, NO second execution
        res_dup1 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "mode": "act",
                "speed": "turbo",
                "goal": "abre mi correo y revisa cuantas suscripciones tengo",
            },
        )
        assert res_dup1 == {
            "ok": True,
            "status": "already_running",
            "deduplicated": True,
            "summary_es": "Ya estoy ejecutando esa acción en pantalla en este momento.",
        }

        # Near-duplicate via run_jarvis_tool while inflight -> also deduplicated
        res_dup2 = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "operate_screen_and_web",
                "action": "run",
                "query": "Abre mi correo y revisa suscripciones tengo",
            },
        )
        assert res_dup2["status"] == "already_running"
        assert res_dup2["deduplicated"] is True

        # action="status" MUST pass through without blocking or resetting inflight
        res_status = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "status"},
        )
        assert res_status["ok"] is True
        assert bridge._visual_op_inflight is True

        # Only the original run + status reached executor (neither duplicate did)
        run_calls = [a for n, a in executed_calls if n == "operate_screen_and_web" and a.get("action") == "run"]
        assert len(run_calls) == 1

        release.set()
        res_t1 = await asyncio.wait_for(t1, timeout=2.0)
        assert res_t1["ok"] is True
        assert bridge._visual_op_inflight is False

        # Sequential call after completion executes normally
        res_seq = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Abre mi correo y revisa cuántas suscripciones tengo"},
        )
        assert res_seq["ok"] is True
        assert res_seq.get("deduplicated") is not True
        assert bridge._visual_op_inflight is False
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_live_voice_preempts_inflight_visual_op_on_different_goal_and_cleans_finally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v88_preempt"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        started_first = asyncio.Event()
        stop_triggered = asyncio.Event()
        safety_stops: list[float] = []
        executed_goals: list[str] = []

        def _fake_stop(*_a: Any, **_kw: Any) -> None:
            safety_stops.append(time.monotonic())
            stop_triggered.set()

        monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", _fake_stop)

        async def _fake_exec(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            task_id: str = "",
            step_id: str = "s1",
            sync_fast: bool = False,
        ) -> Any:
            goal = str(arguments.get("goal") or "")
            executed_goals.append(goal)
            if "correo" in goal.lower():
                started_first.set()
                await asyncio.wait_for(stop_triggered.wait(), timeout=2.0)
                return SimpleNamespace(
                    ok=True,
                    output={"ok": True, "status": "stopped_by_user", "summary_es": "Cedido."},
                    verified=True,
                    error=None,
                )
            if "fallo_forzado" in goal.lower():
                raise RuntimeError("boom")
            return SimpleNamespace(
                ok=True,
                output={"ok": True, "status": "completed", "summary_es": "Conté 7 suscripciones."},
                verified=True,
                error=None,
            )

        monkeypatch.setattr(bridge, "_execute_via_executor", _fake_exec)

        t_first = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {"action": "run", "goal": "Abre mi correo y revisa suscripciones"},
            )
        )
        await asyncio.wait_for(started_first.wait(), timeout=2.0)
        assert bridge._visual_op_inflight is True

        # Different goal arrives mid-run -> calls trigger_visual_safety_stop() and takes over cleanly
        t0 = time.monotonic()
        res_new = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "desliza hacia arriba y cuenta las suscripciones"},
        )
        elapsed_s = time.monotonic() - t0
        assert len(safety_stops) == 1
        assert elapsed_s < 1.0
        assert res_new["ok"] is True
        assert res_new["status"] == "completed"
        assert "7 suscripciones" in res_new["summary_es"]

        res_first = await asyncio.wait_for(t_first, timeout=2.0)
        assert res_first["status"] == "stopped_by_user"
        assert bridge._visual_op_inflight is False
        assert len(executed_goals) == 2

        # Exception inside executor STILL resets _visual_op_inflight in finally:
        with pytest.raises(RuntimeError, match="boom"):
            await bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {"action": "run", "goal": "fallo_forzado"},
            )
        assert bridge._visual_op_inflight is False
    finally:
        bridge.stop()
        rt.shutdown()


def test_live_voice_prompt_strict_budgets_and_single_window_scroll_rules() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3940
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    mandatory_compact = (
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
        "operate_screen_and_web",
        "no tengo cursor",
        "guide_on_screen",
        'mode="guide"',
        "escalate_last_guide",
        "steer",
        "Esc",
        "open_or_focus_app",
        "target_app",
        "start_url",
        "control_chrome_tabs",
        "es un acceso directo al navegador",
        "Skydive",
        "SkyDrive",
        "OneDrive",
        "web_search",
        "no puedo acceder",
        "suscripciones",
    )
    for tok in mandatory_compact:
        assert tok in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing compact token: {tok}"

    # New v88 single-window Chrome & scroll/count discipline present in both prompts
    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "UNA SOLA VENTANA CHROME" in instr
        assert "open_chrome_profile_url" in instr
        assert "max_steps=12" in instr
        assert "SCROLL / CONTAR LISTAS" in instr
        assert "deslizar" in instr


@pytest.mark.parametrize(
    ("goal", "expected_url", "expected_profile"),
    [
        (
            "Abre mi correo y revisa cuántas suscripciones tengo",
            "https://mail.google.com",
            "",
        ),
        (
            "Abre mi correo y luego revisa cuántas suscripciones tengo",
            "https://mail.google.com",
            "",
        ),
        (
            "Abre Gmail y luego revisa mis suscripciones",
            "https://mail.google.com",
            "",
        ),
        (
            "Abre Chrome en mi perfil chanchito, abre Gmail y luego revisa cuántas suscripciones tengo",
            "https://mail.google.com",
            "chanchito",
        ),
        (
            "Abre Facebook; revisa si tengo una suscripción",
            "https://www.facebook.com",
            "",
        ),
    ],
)
def test_compound_email_and_portal_inspection_collapses_into_single_visual_step(
    goal: str,
    expected_url: str,
    expected_profile: str,
) -> None:
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
    )
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    heuristic = LocalHeuristicPlannerProvider()

    assert planner.classify_intent(goal).requires_tools is True
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    args = steps[0]["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args["max_steps"] == 12
    assert args["start_url"] == expected_url
    assert args["goal"] == goal
    if expected_profile:
        assert args["profile_hint"] == expected_profile


@pytest.mark.parametrize(
    "goal",
    [
        "Desliza hacia abajo en la lista",
        "Haz scroll hacia arriba y cuenta las suscripciones",
        "Desplaza hacia abajo para ver más suscripciones",
        "Baja la lista",
        "Sube la lista y cuenta los elementos",
    ],
)
def test_scroll_and_count_commands_route_to_operate_screen_and_web_turbo(goal: str) -> None:
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
    )
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    heuristic = LocalHeuristicPlannerProvider()

    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"

    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    args = steps[0]["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args["max_steps"] == 12
    assert args["goal"] == goal


def test_v88_routing_preserves_web_search_desktop_and_casual_chat() -> None:
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
    )
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    heuristic = LocalHeuristicPlannerProvider()

    # Web search queries mentioning scroll must NEVER be hijacked by visual operator
    for search_q in (
        "Busca en la web cómo hacer scroll infinito en CSS",
        "Revisa en la web cómo deslizar en Playwright",
    ):
        s_web, ok_w = heuristic._plan_clauses(search_q)
        assert ok_w is True and len(s_web) == 1
        assert s_web[0]["tool_name"] == "web_search"

    # Mixed browser + desktop app stays 2 separate steps
    s_mix, ok_m = heuristic._plan_clauses("Abre Facebook y abre Calculadora")
    assert ok_m is True and len(s_mix) == 2
    assert s_mix[0]["tool_name"] == "open_browser_url"
    assert s_mix[1]["tool_name"] == "open_application"

    # Browser + desktop visual operator (with target_app) must NOT be collapsed into Chrome
    s_desk, ok_d = heuristic._plan_clauses(
        "Abre Facebook y luego usa tu cursor en la app de escritorio de ChatGPT para escribir hola"
    )
    assert ok_d is True and len(s_desk) == 2
    assert s_desk[0]["tool_name"] == "open_browser_url"
    assert s_desk[1]["tool_name"] == "operate_screen_and_web"
    assert s_desk[1]["arguments"]["target_app"] == "ChatGPT"

    # Casual chat stays non-tool
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False
