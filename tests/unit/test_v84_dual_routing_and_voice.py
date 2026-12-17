from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus
from jarvis.core.orchestrator import _format_mission_results
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider, _extract_clean_desktop_app_name
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v84") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


@pytest.mark.parametrize(
    "phrase",
    [
        "Abre la aplicación de escritorio de ChatGPT de manera que se ejecute como ventana independiente y no dentro del navegador Chrome.",
        "Abre la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
        "Abre la aplicación de escritorio de ChatGPT fijada en la barra de tareas de Windows.",
        "Abre la aplicación Codex en el escritorio de Windows.",
        "app de escritorio",
        "aplicativo",
        "menú inicio",
        "menú de inicio",
        "ventana independiente",
        "codex",
    ],
)
def test_planner_classify_intent_recognizes_v84_desktop_phrases(phrase: str) -> None:
    router = ModelRouter({"local_offline": LocalHeuristicPlannerProvider()}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    intent = planner.classify_intent(phrase)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False


@pytest.mark.parametrize(
    ("raw_goal", "expected_app"),
    [
        (
            "Abre la aplicación de escritorio de ChatGPT de manera que se ejecute como ventana independiente y no dentro del navegador Chrome.",
            "ChatGPT",
        ),
        (
            "Abre la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
            "ChatGPT",
        ),
        (
            "Abre la aplicación de escritorio de ChatGPT fijada en la barra de tareas de Windows.",
            "ChatGPT",
        ),
        ("Abre la aplicación Codex en el escritorio de Windows.", "Codex"),
        ("Abre la app de escritorio de Telegram sin abrir Google Chrome", "Telegram"),
        ("Abre el aplicativo Codex", "Codex"),
        ("Abre Brave que aparece en el menú inicio", "Brave"),
        ("Abre TikTok LIVE Studio en el escritorio de Windows", "TikTok LIVE Studio"),
        ("Abre ChatGPT (app de escritorio)", "ChatGPT"),
        ("Abre ChatGPT (ventana independiente)", "ChatGPT"),
        ("Abre Codex (escritorio de Windows)", "Codex"),
        ('Abre "ChatGPT" en el escritorio', "ChatGPT"),
        ("Abre la carpeta Descargas", "Descargas"),
        ("abre la carpeta Documentos", "Documentos"),
        ("Abre el escritorio", "escritorio"),
        ("Abre la carpeta del escritorio", "escritorio"),
        ("Usa tu cursor en la app de escritorio de ChatGPT para escribir un mensaje", "ChatGPT"),
        ("Usa tu cursor para escribir en la aplicación de escritorio de Codex", "Codex"),
        ("Abre la aplicación", ""),
        ("Abre la carpeta", ""),
        ("Abre la app de escritorio", ""),
    ],
)
def test_extract_clean_desktop_app_name_handles_qualifiers_and_folders(raw_goal: str, expected_app: str) -> None:
    assert _extract_clean_desktop_app_name(raw_goal) == expected_app


@pytest.mark.parametrize(
    ("goal", "expected_app"),
    [
        (
            "Abre la aplicación de escritorio de ChatGPT de manera que se ejecute como ventana independiente y no dentro del navegador Chrome.",
            "ChatGPT",
        ),
        (
            "Abre la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
            "ChatGPT",
        ),
        (
            "Abre la aplicación de escritorio de ChatGPT fijada en la barra de tareas de Windows.",
            "ChatGPT",
        ),
        ("Abre la aplicación Codex en el escritorio de Windows.", "Codex"),
        ("Abre Codex en el escritorio de Windows", "Codex"),
        ("Abre ChatGPT sin abrir Google Chrome", "ChatGPT"),
        ("Abre ChatGPT (app de escritorio)", "ChatGPT"),
        ("Abre ChatGPT (ventana independiente)", "ChatGPT"),
        ("Lanza ChatGPT sin abrir Google Chrome", "ChatGPT"),
        ("Lanza la aplicación de escritorio de ChatGPT", "ChatGPT"),
        ("Muéstrame ChatGPT sin abrir Google Chrome", "ChatGPT"),
        ("Muéstrame la app de escritorio de ChatGPT", "ChatGPT"),
        ("Pasa a la app de escritorio de ChatGPT", "ChatGPT"),
        ("Abre ChatGPT, no en Chrome", "ChatGPT"),
        ("Abre Spotify como ventana independiente", "Spotify"),
        ("Abre Discord anclada en la barra de tareas", "Discord"),
        ("Abre la aplicación de escritorio de WhatsApp sin abrir Chrome", "WhatsApp"),
        ("Abre la carpeta Descargas", "Descargas"),
        ("Abre el escritorio", "escritorio"),
    ],
)
def test_heuristic_routes_real_jarvis_db_desktop_queries_to_open_or_focus_app(
    goal: str,
    expected_app: str,
) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_or_focus_app"
    assert steps[0]["arguments"] == {"app_name": expected_app}


def test_heuristic_preserves_chrome_taskbar_and_compound_routing() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    # Chrome / Web routing remains 100% intact
    s_chat_web, ok1 = heuristic._plan_clauses("Abre ChatGPT en Chrome")
    assert ok1 is True and len(s_chat_web) == 1
    assert s_chat_web[0]["tool_name"] == "open_browser_url"
    assert s_chat_web[0]["arguments"] == {"url": "https://chatgpt.com", "profile_hint": ""}

    s_url, ok2 = heuristic._plan_clauses("Abre https://chatgpt.com")
    assert ok2 is True and len(s_url) == 1
    assert s_url[0]["tool_name"] == "open_browser_url"
    assert s_url[0]["arguments"] == {"url": "https://chatgpt.com", "profile_hint": ""}

    s_mix, ok3 = heuristic._plan_clauses("Abre Facebook y abre Calculadora")
    assert ok3 is True and len(s_mix) == 2
    assert s_mix[0]["tool_name"] == "open_browser_url"
    assert s_mix[0]["arguments"]["url"] == "https://www.facebook.com"
    assert s_mix[1]["tool_name"] == "open_application"
    assert s_mix[1]["arguments"]["app"] == "calc"

    s_prof, ok4 = heuristic._plan_clauses("Abre Chrome en mi perfil chanchito")
    assert ok4 is True and len(s_prof) == 1
    assert s_prof[0]["tool_name"] == "open_browser_url"
    assert s_prof[0]["arguments"] == {"url": "https://www.google.com", "profile_hint": "chanchito"}

    # Taskbar settings/inspection remains intact (test_v75)
    s_tb_open, ok5 = heuristic._plan_clauses("Abre ajustes de barra de tareas")
    assert ok5 is True and len(s_tb_open) == 1
    assert s_tb_open[0]["tool_name"] == "manage_background_apps"
    assert s_tb_open[0]["arguments"] == {"action": "open_panel", "target": "taskbar"}

    s_tb_state, ok6 = heuristic._plan_clauses("Inspecciona la barra de tareas")
    assert ok6 is True and len(s_tb_state) == 1
    assert s_tb_state[0]["tool_name"] == "manage_background_apps"
    assert s_tb_state[0]["arguments"] == {"action": "taskbar_state", "target": ""}

    # Negated browser without verb must NEVER trigger open_application(app='chrome') or open_browser_url
    s_no_verb, _ = heuristic._plan_clauses("ChatGPT sin abrir Google Chrome")
    assert all(st.get("tool_name") not in ("open_application", "open_browser_url") for st in s_no_verb)

    # Compound dual sequence: desktop app then Chrome website
    s_dual, ok7 = heuristic._plan_clauses("Abre la aplicación de escritorio de ChatGPT y luego abre Facebook en Chrome")
    assert ok7 is True and len(s_dual) == 2
    assert s_dual[0]["tool_name"] == "open_or_focus_app"
    assert s_dual[0]["arguments"]["app_name"] == "ChatGPT"
    assert s_dual[1]["tool_name"] == "open_browser_url"
    assert s_dual[1]["arguments"]["url"] == "https://www.facebook.com"
    assert s_dual[1]["depends_on"] == [s_dual[0]["step_id"]]


def test_heuristic_visual_cursor_passes_target_app_without_start_url() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    s_vis1, ok1 = heuristic._plan_clauses("Usa tu cursor en la app de escritorio de ChatGPT para preguntarle sobre Python")
    assert ok1 is True and len(s_vis1) == 1
    assert s_vis1[0]["tool_name"] == "operate_screen_and_web"
    assert s_vis1[0]["arguments"]["action"] == "run"
    assert s_vis1[0]["arguments"]["target_app"] == "ChatGPT"
    assert "start_url" not in s_vis1[0]["arguments"]

    s_vis2, ok2 = heuristic._plan_clauses("Usa tu cursor para escribir en la aplicación de escritorio de Codex")
    assert ok2 is True and len(s_vis2) == 1
    assert s_vis2[0]["tool_name"] == "operate_screen_and_web"
    assert s_vis2[0]["arguments"]["target_app"] == "Codex"
    assert "start_url" not in s_vis2[0]["arguments"]

    s_vis_codex, ok_codex = heuristic._plan_clauses("Usa tu cursor en Codex para revisar el código")
    assert ok_codex is True and len(s_vis_codex) == 1
    assert s_vis_codex[0]["tool_name"] == "operate_screen_and_web"
    assert s_vis_codex[0]["arguments"]["target_app"] == "Codex"
    assert "start_url" not in s_vis_codex[0]["arguments"]

    s_click, ok3 = heuristic._plan_clauses("Haz clic en Enviar dentro de la app de escritorio de ChatGPT")
    assert ok3 is True and len(s_click) == 1
    assert s_click[0]["tool_name"] == "interact_with_screen"
    assert s_click[0]["arguments"]["target_app"] == "ChatGPT"
    assert s_click[0]["arguments"]["focus_browser"] is False

    # Web visual automation regression check
    s_web_vis, ok4 = heuristic._plan_clauses("Enlaza mi dominio de Yunamo con Cloudflare")
    assert ok4 is True and len(s_web_vis) == 1
    assert s_web_vis[0]["tool_name"] == "operate_screen_and_web"
    assert s_web_vis[0]["arguments"]["start_url"] == "https://yunamo.com"
    assert "target_app" not in s_web_vis[0]["arguments"]


def test_precompiled_planner_regexes_stay_submillisecond() -> None:
    from jarvis.providers.llm import (
        _DESKTOP_APP_INTENT_RE,
        _EXPLICIT_WEB_INTENT_RE,
        _NEGATED_BROWSER_RE,
    )

    heuristic = LocalHeuristicPlannerProvider()
    sample = "Abre la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome."
    sample_low = sample.lower()
    # Warm-up
    _extract_clean_desktop_app_name(sample)
    heuristic._plan_clauses(sample)

    t0 = time.perf_counter()
    for _ in range(50):
        _NEGATED_BROWSER_RE.subn(" ", sample_low)
        _DESKTOP_APP_INTENT_RE.search(sample_low)
        _EXPLICIT_WEB_INTENT_RE.search(sample_low)
        _extract_clean_desktop_app_name(sample)
    regex_avg_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    assert regex_avg_ms < 1.0

    t1 = time.perf_counter()
    for _ in range(50):
        heuristic._plan_clauses(sample)
    plan_avg_ms = ((time.perf_counter() - t1) * 1000.0) / 50.0
    assert plan_avg_ms < 10.0


def test_orchestrator_formats_open_or_focus_app_modes_in_spanish() -> None:
    cases = [
        (
            {
                "ok": True,
                "mode": "launched_uwp_app",
                "app": "ChatGPT",
                "app_id": "OpenAI.Codex_2p2nqsd0c76g0!App",
                "executable": "shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!App",
            },
            ("ChatGPT", "OpenAI.Codex_2p2nqsd0c76g0!App", "AppID"),
        ),
        (
            {
                "ok": True,
                "mode": "launched_application",
                "app": "Brave",
                "executable": "C:\\Users\\Public\\Desktop\\Brave.lnk",
                "target_kind": "lnk",
            },
            ("Brave", "Brave.lnk"),
        ),
        (
            {
                "ok": True,
                "mode": "focused_existing_window",
                "app": "Codex",
                "window": "Codex - ChatGPT",
                "hwnd": 12345,
            },
            ("Codex", "Codex - ChatGPT"),
        ),
    ]
    for out_payload, expected_tokens in cases:
        t_state = TaskState(
            correlation_id="c_v84",
            source="voice",
            scope="local",
            goal="Abrir app",
            status=TaskStatus.SUCCEEDED,
            mode=OperatingMode.OPERATOR,
            step_results={"s1": {"output": out_payload}},
        )
        summary = _format_mission_results(t_state)
        for tok in expected_tokens:
            assert tok in summary


def test_live_voice_budgets_schema_and_dual_instructions() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    op_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "operate_screen_and_web")
    assert "target_app" in op_decl.parameters.properties
    assert op_decl.parameters.properties["target_app"].type.value == "STRING"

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
        "operate_screen_and_web",
        "no tengo cursor",
    )
    for phrase in mandatory_phrases:
        assert phrase in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing mandatory phrase: {phrase}"

    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "open_or_focus_app" in instr
        assert "target_app" in instr
        assert "start_url" in instr
        assert "control_chrome_tabs" in instr
        assert "es un acceso directo al navegador" in instr


def test_extract_run_jarvis_tool_args_maps_open_or_focus_and_target_app() -> None:
    for key in ("query", "app", "name", "target"):
        mapped = LiveVoiceBridge._extract_run_jarvis_tool_args(
            "open_or_focus_app",
            {"tool_name": "open_or_focus_app", key: "ChatGPT"},
        )
        assert mapped["app_name"] == "ChatGPT"

    cleaned = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "open_or_focus_app",
        {
            "tool_name": "open_or_focus_app",
            "query": "Abre la aplicación de escritorio de ChatGPT sin abrir Google Chrome",
        },
    )
    assert cleaned["app_name"] == "ChatGPT"

    op_flat = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_screen_and_web",
        {
            "tool_name": "operate_screen_and_web",
            "query": "Escribe un saludo",
            "target_app": "la app de escritorio de Codex",
            "arguments": {},
        },
    )
    assert op_flat["goal"] == "Escribe un saludo"
    assert op_flat["target_app"] == "Codex"

    op_nested = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_screen_and_web",
        {
            "tool_name": "operate_screen_and_web",
            "arguments": {"goal": "Enviar prompt", "target_app": "ChatGPT"},
        },
    )
    assert op_nested["target_app"] == "ChatGPT"


@pytest.mark.asyncio
async def test_live_voice_run_jarvis_tool_dispatches_query_to_open_or_focus_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v84_live"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        seen_args: list[dict[str, Any]] = []
        spec = rt.registry.get("open_or_focus_app")
        assert spec is not None

        def _fake_open_app(args: dict[str, Any]) -> dict[str, Any]:
            seen_args.append(dict(args))
            return {
                "ok": True,
                "mode": "launched_uwp_app",
                "app": str(args.get("app_name") or ""),
                "app_id": "OpenAI.Codex_2p2nqsd0c76g0!App",
                "dry_run": True,
            }

        monkeypatch.setattr(spec, "handler", _fake_open_app)
        # Verify try_fast_build_plan resolves real desktop queries against live registry
        for q, exp_app in (
            (
                "Abre la aplicación de escritorio de ChatGPT de manera que se ejecute como ventana independiente y no dentro del navegador Chrome.",
                "ChatGPT",
            ),
            (
                "Abre la aplicación de escritorio de ChatGPT desde el menú de inicio de Windows, sin abrir Google Chrome.",
                "ChatGPT",
            ),
            (
                "Abre la aplicación de escritorio de ChatGPT fijada en la barra de tareas de Windows.",
                "ChatGPT",
            ),
            ("Abre la aplicación Codex en el escritorio de Windows.", "Codex"),
        ):
            plan = rt.planner.try_fast_build_plan("t_fast_v84", q)
            assert plan is not None and len(plan.steps) == 1
            assert plan.steps[0].tool_name == "open_or_focus_app"
            assert plan.steps[0].arguments == {"app_name": exp_app}

        res = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "open_or_focus_app", "query": "ChatGPT"},
        )
        assert res["ok"] is True
        assert res["mode"] == "launched_uwp_app"
        assert res["app"] == "ChatGPT"
        assert seen_args and seen_args[0]["app_name"] == "ChatGPT"

        latest = rt.voice.command_ledger.latest_actionable()
        assert latest is not None
        assert latest["status"] == "completed"
        assert latest["target"] == "ChatGPT"

        seen_op: list[dict[str, Any]] = []
        op_spec = rt.registry.get("operate_screen_and_web")
        assert op_spec is not None
        monkeypatch.setattr(
            op_spec,
            "handler",
            lambda a: seen_op.append(dict(a)) or {"ok": True, "status": "completed", "steps_completed": 1, "can_resume": False},
        )
        op_res = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "operate_screen_and_web",
                "query": "Escribe un mensaje",
                "target_app": "la app de escritorio de ChatGPT",
            },
        )
        assert op_res["ok"] is True
        assert seen_op and seen_op[0]["goal"] == "Escribe un mensaje"
        assert seen_op[0]["target_app"] == "ChatGPT"
    finally:
        bridge.stop()
        rt.shutdown()
