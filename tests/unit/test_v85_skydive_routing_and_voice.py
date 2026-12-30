from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, TaskState, TaskStatus
from jarvis.core.orchestrator import _format_mission_results
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    _SKYDIVE_CLEAR_GUIDE_RE,
    _SKYDIVE_ESCALATE_RE,
    _SKYDIVE_GUIDE_RE,
    _SKYDIVE_RELEASE_MOUSE_RE,
    _SKYDIVE_STEER_RE,
    LocalHeuristicPlannerProvider,
)
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v85") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


@pytest.mark.parametrize(
    "phrase",
    [
        "muéstrame dónde está el botón Guardar",
        "dónde hago clic para exportar",
        "señala en pantalla el campo de correo",
        "resalta el botón Enviar",
        "guíame en pantalla para configurar",
        "hazlo por mí",
        "hazlo tú",
        "clícalo tú",
        "borra las guías",
        "limpia las guías",
        "limpia la pantalla",
        "cambia el objetivo a revisar correo",
        "suelta el mouse",
        "activa modo skydive",
    ],
)
def test_planner_classify_intent_recognizes_v85_skydive_phrases(phrase: str) -> None:
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
    )
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    intent = planner.classify_intent(phrase)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False


@pytest.mark.parametrize(
    "goal",
    [
        "Limpia las guías",
        "Borra las guías",
        "Borra las flechas",
        "Limpia la pantalla",
        "Quita las anotaciones",
    ],
)
def test_heuristic_routes_clear_guide_to_guide_on_screen_clear(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "guide_on_screen"
    assert steps[0]["arguments"] == {"action": "clear"}


@pytest.mark.parametrize(
    "goal",
    [
        "Suelta el mouse",
        "Detén el cursor",
        "Para el cursor",
        "Libera el ratón",
    ],
)
def test_heuristic_routes_release_mouse_to_cancel(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    assert steps[0]["arguments"] == {"action": "cancel"}


@pytest.mark.parametrize(
    "goal",
    [
        "Hazlo por mí",
        "Hazlo tú por mí",
        "Clícalo tú",
        "Hazlo tú",
    ],
)
def test_heuristic_routes_escalate_do_it_for_me(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    assert steps[0]["arguments"] == {
        "action": "escalate_last_guide",
        "mode": "act",
        "goal": goal,
    }


@pytest.mark.parametrize(
    "goal",
    [
        "Cambia el objetivo a pulsar Enviar",
        "Mejor haz en pantalla abrir Configuración",
    ],
)
def test_heuristic_routes_steer_mid_run(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    assert steps[0]["arguments"] == {
        "action": "steer",
        "goal": goal,
        "resume_note": goal,
    }


@pytest.mark.parametrize(
    "goal",
    [
        "Muéstrame dónde está el botón de publicar",
        "Dónde hago clic para guardar el archivo",
        "Señala en pantalla la barra de búsqueda",
        "Guíame en pantalla para crear una cuenta",
        "Resalta el botón Continuar",
        "Usa modo skydive para ubicar el menú",
    ],
)
def test_heuristic_routes_show_me_to_guide_on_screen(goal: str) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    steps, complete = heuristic._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "guide_on_screen"
    assert steps[0]["arguments"] == {"action": "show", "goal": goal, "preferred_shape": "circle"}


def test_heuristic_preserves_v84_v83_and_web_non_regressions() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    # v84 critical non-regression: "Muéstrame ..." desktop app MUST NOT go to guide_on_screen
    for desktop_goal in (
        "Muéstrame la app de escritorio de ChatGPT",
        "Muéstrame ChatGPT sin abrir Google Chrome",
    ):
        steps, ok = heuristic._plan_clauses(desktop_goal)
        assert ok is True and len(steps) == 1
        assert steps[0]["tool_name"] == "open_or_focus_app"
        assert steps[0]["arguments"] == {"app_name": "ChatGPT"}

    # Web search and direct URL must not be hijacked by guide_on_screen
    s_web, ok_w = heuristic._plan_clauses("Busca en la web dónde hago clic en Cloudflare")
    assert ok_w is True and len(s_web) == 1
    assert s_web[0]["tool_name"] == "web_search"

    s_url, ok_u = heuristic._plan_clauses("Abre https://chatgpt.com")
    assert ok_u is True and len(s_url) == 1
    assert s_url[0]["tool_name"] == "open_browser_url"

    # File deletion must not trigger guide clear
    s_del, _ = heuristic._plan_clauses("Borra el archivo notas.txt")
    assert all(st.get("tool_name") != "guide_on_screen" for st in s_del)

    # Single click / resume / web automation preserved
    s_clk, ok_c = heuristic._plan_clauses("Haz clic en el botón Enviar")
    assert ok_c is True and s_clk[0]["tool_name"] == "interact_with_screen"

    s_res, ok_r = heuristic._plan_clauses("Ya inicié sesión, continúa con la tarea")
    assert ok_r is True and s_res[0]["tool_name"] == "operate_screen_and_web"
    assert s_res[0]["arguments"]["action"] == "resume"

    s_link, ok_l = heuristic._plan_clauses("Enlaza mi dominio de Yunamo con Cloudflare")
    assert ok_l is True and s_link[0]["tool_name"] == "operate_screen_and_web"
    assert s_link[0]["arguments"]["start_url"] == "https://yunamo.com"


def test_skydive_precompiled_regexes_stay_submillisecond() -> None:
    samples = (
        "limpia las guias y flechas",
        "muestrame donde hago clic en el boton enviar",
        "hazlo tu por mi ahora",
        "cambia el objetivo a buscar facturas",
        "suelta el mouse inmediatamente",
    )
    # Warm-up
    for s in samples:
        _SKYDIVE_CLEAR_GUIDE_RE.search(s)
        _SKYDIVE_GUIDE_RE.search(s)
        _SKYDIVE_ESCALATE_RE.search(s)
        _SKYDIVE_STEER_RE.search(s)
        _SKYDIVE_RELEASE_MOUSE_RE.search(s)

    t0 = time.perf_counter()
    for _ in range(50):
        for s in samples:
            _SKYDIVE_CLEAR_GUIDE_RE.search(s)
            _SKYDIVE_GUIDE_RE.search(s)
            _SKYDIVE_ESCALATE_RE.search(s)
            _SKYDIVE_STEER_RE.search(s)
            _SKYDIVE_RELEASE_MOUSE_RE.search(s)
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    assert avg_ms < 1.0


def test_orchestrator_formats_skydive_guide_yield_and_safety_stop() -> None:
    cases = [
        (
            {
                "ok": True,
                "mode": "guide",
                "annotations": [
                    {"kind": "circle", "label": "Enviar"},
                    {"kind": "note", "label": "Paso 2"},
                ],
                "summary_es": "Señalé el botón Enviar en la esquina inferior.",
            },
            ("Señalé", "«Enviar»", "«Paso 2»", "círculo", "quita las marcas"),
        ),
        (
            {"ok": True, "mode": "guide_cleared", "cleared": True},
            ("quité las marcas de la pantalla",),
        ),
        (
            {
                "ok": True,
                "status": "yielded_to_user",
                "can_resume": True,
                "steps_completed": 2,
                "summary_es": "Detecté que moviste el mouse; te cedí el control al instante.",
            },
            ("Control cedido al usuario", "moviste el mouse"),
        ),
        (
            {
                "ok": True,
                "status": "stopped_by_user",
                "can_resume": True,
                "summary_es": "Detuve el control visual al instante por tu señal de seguridad.",
            },
            ("Control visual detenido", "señal de seguridad"),
        ),
        (
            {
                "ok": True,
                "status": "awaiting_user_input",
                "blocker_type": "login_required",
                "user_action_prompt": "Ingresa tu clave.",
                "steps_completed": 1,
                "can_resume": True,
            },
            ("Pausa visual (login_required)", "Ingresa tu clave."),
        ),
        (
            {
                "ok": True,
                "status": "completed",
                "summary_es": "Flujo terminado.",
                "steps_completed": 3,
                "can_resume": False,
            },
            ("Operador visual [completed, 3 pasos]", "Flujo terminado."),
        ),
    ]
    for out_payload, expected_tokens in cases:
        t_state = TaskState(
            correlation_id="c_v85",
            source="voice",
            scope="local",
            goal="Skydive",
            status=TaskStatus.SUCCEEDED,
            mode=OperatingMode.OPERATOR,
            step_results={"s1": {"output": out_payload}},
        )
        summary = _format_mission_results(t_state)
        for tok in expected_tokens:
            assert tok in summary


def test_live_voice_skydive_budgets_schemas_and_instructions() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) < 3960
    assert len(raw_compact) * 4 < len(raw_legacy)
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
        "operate_screen_and_web",
        "no oficial ni paridad probada",
        "Sólo confirma capacidades y acciones verificadas",
    )
    for phrase in mandatory_phrases:
        assert phrase in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing mandatory phrase: {phrase}"

    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "guide_on_screen" in instr
        assert 'mode="guide"' in instr
        assert "escalate_last_guide" in instr
        assert "steer" in instr
        assert "Esc" in instr

    # guide_on_screen registered across VOICE_TOOLS, run_jarvis_tool, immediate & delegated sets
    assert "guide_on_screen" in [t.name for t in VOICE_TOOLS]
    run_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "run_jarvis_tool")
    assert "guide_on_screen" in (run_decl.description or "")
    assert "guide_on_screen" in LiveVoiceBridge._IMMEDIATE_RESPONSE_TOOLS
    assert "guide_on_screen" in LiveVoiceBridge._DELEGATED_EXECUTOR_TOOLS

    # operate_screen_and_web schema in LIVE_FAST_TOOLS includes full Skydive action/mode/speed enums
    op_decl = next(t for t in LIVE_FAST_TOOLS if t.name == "operate_screen_and_web")
    props = op_decl.parameters.properties
    assert props["action"].enum == [
        "run",
        "resume",
        "pause",
        "escalate_last_guide",
        "steer",
        "clear_guide",
        "status",
        "cancel",
    ]
    assert props["mode"].enum == ["act", "guide"]
    assert props["speed"].enum == ["turbo", "fast", "normal"]
    assert props["target_app"].type.value == "STRING"


def test_extract_run_jarvis_tool_args_handles_skydive_flat_args() -> None:
    op_args = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "operate_screen_and_web",
        {
            "tool_name": "operate_screen_and_web",
            "query": "Clica en Enviar",
            "action": "escalate_last_guide",
            "mode": "ACT",
            "speed": "TURBO",
            "target_app": "la app de escritorio de ChatGPT",
            "arguments": {},
        },
    )
    assert op_args["goal"] == "Clica en Enviar"
    assert op_args["action"] == "escalate_last_guide"
    assert op_args["mode"] == "act"
    assert op_args["speed"] == "turbo"
    assert op_args["target_app"] == "ChatGPT"

    g_from_query = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "guide_on_screen",
        {
            "tool_name": "guide_on_screen",
            "query": "Señala el botón Publicar",
            "action": "show",
            "target_app": "la aplicación de escritorio de Codex",
        },
    )
    assert g_from_query["goal"] == "Señala el botón Publicar"
    assert g_from_query["action"] == "show"
    assert g_from_query["target_app"] == "Codex"

    g_from_instr = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "guide_on_screen",
        {
            "tool_name": "guide_on_screen",
            "instruction": "Resalta el menú Archivo",
        },
    )
    assert g_from_instr["goal"] == "Resalta el menú Archivo"


@pytest.mark.asyncio
async def test_live_voice_boost_window_and_guide_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v85_boost"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        assert bridge.SCREEN_IDLE_INTERVAL_S == 3.5
        assert bridge.SCREEN_BOOST_INTERVAL_S == 0.85
        assert bridge.SCREEN_BOOST_WINDOW_S == 12.0
        assert bridge._active_visual_boost_until == 0.0

        calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_exec(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            task_id: str = "",
            step_id: str = "s1",
            sync_fast: bool = False,
        ) -> Any:
            calls.append((tool_name, dict(arguments)))
            return SimpleNamespace(
                ok=True,
                output={"ok": True, "mode": "guide", "annotations": [], "summary_es": "ok"},
                verified=True,
                error=None,
            )

        monkeypatch.setattr(bridge, "_execute_via_executor", _fake_exec)

        before = time.monotonic()
        res = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "guide_on_screen",
                "query": "Señala el botón Enviar",
                "action": "show",
                "target_app": "la app de escritorio de Codex",
            },
        )
        assert res["ok"] is True
        assert calls[-1][0] == "guide_on_screen"
        assert calls[-1][1]["goal"] == "Señala el botón Enviar"
        assert calls[-1][1]["target_app"] == "Codex"
        assert bridge._active_visual_boost_until >= before + bridge.SCREEN_BOOST_WINDOW_S - 0.5

        for visual_tool in (
            "operate_screen_and_web",
            "interact_with_screen",
            "control_chrome_tabs",
            "open_or_focus_app",
        ):
            bridge._active_visual_boost_until = 0.0
            t0 = time.monotonic()
            await bridge._run_voice_tool_body(visual_tool, {"action": "status"})
            assert bridge._active_visual_boost_until >= t0 + bridge.SCREEN_BOOST_WINDOW_S - 0.5
    finally:
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_stream_screen_adaptive_skydive_boost_vs_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jarvis.voice.live_session as live_mod

    rt = build_runtime(_isolated_repo(tmp_path, "v85_stream"), offline=True)
    rt.router.offline_only = False
    rt.screen_consent.grant()  # mock transport only; generic private data remains blocked
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        cap_calls: list[tuple[int, int, int]] = []
        sent_frames: list[Any] = []

        def _fake_capture(max_w: int, max_h: int, quality: int) -> dict[str, Any]:
            cap_calls.append((max_w, max_h, quality))
            return {
                "ok": True,
                "jpeg_bytes": b"\xff\xd8" + b"x" * 600,
                "screen_changed": True,
                "width": max_w,
                "height": max_h,
            }

        class _FakeSession:
            async def send_realtime_input(self, *, video: Any = None, **_: Any) -> None:
                if video is not None:
                    sent_frames.append(video)

        rt.capture.screen_enabled = True
        monkeypatch.setattr(rt.capture, "capture_stream_jpeg", _fake_capture)
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "Chrome")
        monkeypatch.setattr(rt.capture, "is_window_excluded", lambda _t: False)

        # Boost mode: should emit 800x450 q55 every ~0.85s (well before 3.5s idle cadence)
        bridge.running = True
        bridge._greeting_spoken = True
        bridge._active_visual_boost_until = time.monotonic() + 12.0
        lock = asyncio.Lock()
        task_boost = asyncio.create_task(bridge._stream_screen(_FakeSession(), lock))
        await asyncio.sleep(1.35)
        bridge.running = False
        await asyncio.wait_for(task_boost, timeout=2.0)

        assert (800, 450, 55) in cap_calls
        assert len(sent_frames) >= 2

        # Idle mode: should NOT capture 800x450 or emit periodic frame within 1.2s after initial frame
        cap_calls.clear()
        sent_frames.clear()
        bridge.running = True
        bridge._active_visual_boost_until = 0.0
        task_idle = asyncio.create_task(bridge._stream_screen(_FakeSession(), lock))
        await asyncio.sleep(1.2)
        bridge.running = False
        await asyncio.wait_for(task_idle, timeout=2.0)

        assert (800, 450, 55) not in cap_calls
        assert len(sent_frames) == 1
    finally:
        bridge.stop()
        rt.shutdown()
