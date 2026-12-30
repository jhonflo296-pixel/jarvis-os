"""Tests for NOVA v119: floating screen notes only for questions & necessary notices; quiet commands with working pill."""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.contracts import RiskLevel, ToolSpec
from jarvis.tools import visual_agent
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    LiveVoiceBridge,
    classify_screen_note_eligibility,
    is_explicit_screen_text_or_info_request,
    is_necessary_screen_notice,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MONITOR = {"left": 0, "top": 0, "width": 1280, "height": 720}


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    return root


def _attach_capture_tripwire(rt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cap = getattr(rt, "capture", None)
    if cap is None:
        return

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("v119 tests must NEVER trigger new screen capture")

    for name in ("capture_screen", "capture_stream_jpeg", "capture_full_screen"):
        if hasattr(cap, name):
            monkeypatch.setattr(cap, name, _forbid)


def _tone_pcm16(n_samples: int = 320, amp: int = 4000) -> bytes:
    return struct.pack(f"<{n_samples}h", *[int(amp * math.sin(i * 0.2)) for i in range(n_samples)])


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None, thought=False))
    sc = SimpleNamespace(
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        interaction_status=None,
        turn_complete=turn_complete,
        interrupted=interrupted,
    )
    return SimpleNamespace(
        server_content=sc,
        interaction_status=None,
        session_resumption_update=None,
        go_away=None,
        tool_call=SimpleNamespace(function_calls=tool_calls) if tool_calls else None,
    )


def _build_e2e_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    tool_behavior: dict[str, dict[str, Any]] | None = None,
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, name), offline=True)
    rt.capture.screen_enabled = True
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.voice.set_skydive_silent_mode(False, event_bus=None, source="test")
    rt.voice.set_passive_listening(True, event_bus=None, source="test")
    _attach_capture_tripwire(rt, monkeypatch)
    monkeypatch.setattr(visual_agent, "cached_control_bounds", lambda _hwnd: [])

    outcomes = dict(tool_behavior or {"open_or_focus_app": {"ok": True, "verified": True, "app": "Chrome"}})
    reg = InMemoryToolRegistry()
    for tname in outcomes:
        reg.register(
            ToolSpec(
                name=tname,
                description=f"Stub {tname}",
                risk_level=RiskLevel.R0,
                parameters_schema={},
            ),
            lambda _args, _n=tname: dict(outcomes[_n]),
        )
    rt.registry = reg

    class _StubExecutor:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def execute_step(self, *, tool_name: str, arguments: dict[str, Any], **_kw: Any) -> tuple[Any, None, None]:
            self.calls.append((tool_name, dict(arguments or {})))
            out = dict(outcomes.get(tool_name, {"ok": True, "verified": True}))
            return (
                SimpleNamespace(
                    ok=bool(out.get("ok", True)),
                    verified=bool(out.get("verified", True)),
                    output=out,
                    error=out.get("error"),
                ),
                None,
                None,
            )

    executor = _StubExecutor()
    rt.executor = executor

    overlay = ScreenGuidanceOverlayWidget(
        rt,
        backdrop_luminance_probe=lambda _rect=None: 240.0,
        window_probe=lambda _: {"monitor_index": 1, "monitor_bounds": MONITOR, "title": "Escritorio"},
    )
    overlay.resize(1280, 720)
    overlay._monitor_index = 1
    overlay._monitor_bounds = dict(MONITOR)
    overlay._source_window_title = "Escritorio"
    overlay._dpi_scale = 1.0

    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True, suppress_live_stream_card=True)
    bridge = LiveVoiceBridge(rt, model="gemini-live-1")
    bridge.running = True
    monkeypatch.setattr(bridge, "_push_fresh_screen_frame_now", lambda *_a, **_kw: asyncio.sleep(0))

    rt.event_bus.publish(
        "agent.skydive_bar",
        {"action": "show", "status": "Escuchando", "text": "", "user_initiated": True},
    )
    bar.process_pending_events(now=100.0)
    return rt, bridge, overlay, bar, executor


# ---------------------------------------------------------------------------
# 1. Pure classifier tests
# ---------------------------------------------------------------------------


def test_v119_is_necessary_screen_notice_distinguishes_real_notices_from_courtesy() -> None:
    # Real notices -> True
    assert is_necessary_screen_notice("¿Cuál ventana quieres cerrar?") is True
    assert is_necessary_screen_notice("No encontré la pestaña de Maps.") is True
    assert is_necessary_screen_notice("No veo opciones de café en el menú de brunch.") is True
    assert is_necessary_screen_notice("Necesito tu confirmación antes de borrar.") is True
    assert is_necessary_screen_notice("Error al abrir la aplicación.") is True
    assert is_necessary_screen_notice("Pausa: apareció un CAPTCHA en Chrome.") is True
    assert is_necessary_screen_notice("Sin verificar el resultado en Calculadora.") is True
    assert is_necessary_screen_notice("Could not locate the requested tab.") is True
    assert is_necessary_screen_notice("Which file should I open?") is True

    # Routine command narration, greetings, and generic courtesy questions -> False
    assert is_necessary_screen_notice("Claro, abro Chrome.") is False
    assert is_necessary_screen_notice("Ya abrí el Bloc de notas para ti.") is False
    assert is_necessary_screen_notice("Cerrando las ventanas ahora.") is False
    assert is_necessary_screen_notice("Entendido, cambio al otro botón.") is False
    assert is_necessary_screen_notice("Hola, aquí lista.") is False
    assert is_necessary_screen_notice("Listo.") is False
    assert is_necessary_screen_notice("Listo. ¿Algo más?") is False
    assert is_necessary_screen_notice("¿En qué más te puedo ayudar?") is False
    assert is_necessary_screen_notice("Anything else?") is False


def test_v119_is_explicit_screen_text_or_info_request_avoids_app_typing_false_positives() -> None:
    # Explicit info / screen note requests -> True
    assert is_explicit_screen_text_or_info_request("Dime qué aparece arriba") is True
    assert is_explicit_screen_text_or_info_request("Explícame este gráfico") is True
    assert is_explicit_screen_text_or_info_request("Resúmeme esta página") is True
    assert is_explicit_screen_text_or_info_request("Traduce este párrafo") is True
    assert is_explicit_screen_text_or_info_request("Qué ves en la pantalla") is True
    assert is_explicit_screen_text_or_info_request("Escribe eso en la pantalla") is True
    assert is_explicit_screen_text_or_info_request("Anota esto en pantalla") is True
    assert is_explicit_screen_text_or_info_request("Write on screen the summary") is True

    # Commands acting inside apps -> False
    assert is_explicit_screen_text_or_info_request("Abre Chrome") is False
    assert is_explicit_screen_text_or_info_request("Escribe hola en el Bloc de notas") is False
    assert is_explicit_screen_text_or_info_request("Escribe en el chat que llego tarde") is False
    assert is_explicit_screen_text_or_info_request("Cierra esa pestaña") is False
    assert is_explicit_screen_text_or_info_request("Baja un poco") is False


def test_v119_classify_screen_note_eligibility_matrix() -> None:
    # Questions -> show
    assert classify_screen_note_eligibility("¿Ya terminaste?", "Sí, ya terminé.")["show"] is True
    assert classify_screen_note_eligibility("¿Me escuchas?", "Sí, te escucho.")["show"] is True
    assert classify_screen_note_eligibility("What is the price?", "It is 25 dollars.")["show"] is True

    # Explicit screen note -> show
    assert classify_screen_note_eligibility("Abre Chrome", "Ok", explicit_screen_note=True)["show"] is True

    # Commands & redirections with clean tool outcome and routine narration -> suppress
    res_cmd = classify_screen_note_eligibility(
        "Abre Chrome",
        "Claro, ya abrí Chrome para ti.",
        utterance_kind="command",
        had_tool_call=True,
        all_tools_ok=True,
    )
    assert res_cmd == {"show": False, "reason": "command_quiet_working_pill"}

    res_cmd_courtesy = classify_screen_note_eligibility(
        "Abre Chrome",
        "Listo. ¿Algo más?",
        utterance_kind="command",
        had_tool_call=True,
        all_tools_ok=True,
    )
    assert res_cmd_courtesy == {"show": False, "reason": "command_quiet_working_pill"}

    res_redir = classify_screen_note_eligibility(
        "No, mejor en el otro botón",
        "Entendido, cambio al otro botón.",
        utterance_kind="redirection",
    )
    assert res_redir == {"show": False, "reason": "command_quiet_working_pill"}

    # Failed tool / blocker / clarification -> show
    assert (
        classify_screen_note_eligibility(
            "Abre Chrome",
            "No pude abrir Chrome.",
            utterance_kind="command",
            had_tool_call=True,
            all_tools_ok=False,
        )["show"]
        is True
    )
    assert (
        classify_screen_note_eligibility(
            "Cierra la pestaña",
            "¿Cuál ventana quieres cerrar?",
            utterance_kind="command",
        )["show"]
        is True
    )

    # Casual commentary & proactive greeting -> suppress
    assert classify_screen_note_eligibility("Qué bien se ve esto", "Sí, quedó genial.")["show"] is False
    assert classify_screen_note_eligibility("", "Hola, aquí lista.")["show"] is False


# ---------------------------------------------------------------------------
# 2. E2E LiveVoiceBridge + ScreenGuidanceOverlayWidget + SkydiveFloatingBarWidget
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v119_e2e_questions_show_floating_note_without_bar_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar, _exec = _build_e2e_env(tmp_path, monkeypatch, "v119_q")
    try:
        for idx, (q, a) in enumerate(
            [
                ("¿Qué ves en la pantalla?", "Veo tu escritorio de Windows."),
                ("¿Ya terminaste?", "Sí, ya terminé todo."),
                ("¿Me escuchas?", "Sí, te escucho claro."),
            ],
            1,
        ):
            bridge.running = True
            t0 = 10.0 + idx * 10.0

            class _QSession:
                async def receive(self):
                    yield _mk_server_msg(in_text=q)
                    yield _mk_server_msg(model_audio=_tone_pcm16(), out_text=a, turn_complete=True)
                    bridge.running = False

            await bridge._receive_loop(_QSession(), asyncio.Lock())
            overlay.process_pending_events(now=t0)
            bar.process_pending_events(now=t0)
            assert overlay.has_active_annotations is True, q
            assert len(overlay._annotations) == 1, f"Expected single live reply for {q}"
            assert a in str(overlay._annotations[0].get("text") or overlay._annotations[0].get("note") or "")
            assert bar.reply_card_visible is False, f"Duplicate bar card appeared for {q}"
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v119_e2e_command_executes_shows_cloud_pill_and_no_unnecessary_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar, executor = _build_e2e_env(
        tmp_path,
        monkeypatch,
        "v119_cmd_ok",
        tool_behavior={"open_or_focus_app": {"ok": True, "verified": True, "app": "Chrome"}},
    )
    pill_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.task_pill", lambda _t, p: pill_events.append(dict(p)))
    try:
        fc = SimpleNamespace(id="c1", name="run_jarvis_tool", args={"tool_name": "open_or_focus_app", "query": "Chrome"})
        tool_done = asyncio.Event()
        saw_running_pill = False

        class _CmdSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                assert function_responses
                tool_done.set()

            async def receive(self):
                nonlocal saw_running_pill
                yield _mk_server_msg(in_text="Abre Chrome")
                bar.process_pending_events(now=20.0)
                saw_running_pill = any(e.get("phase") == "running" for e in pill_events) and bar.task_pill_visible
                yield _mk_server_msg(tool_calls=[fc])
                await asyncio.wait_for(tool_done.wait(), timeout=2.0)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="Claro, ya abrí Chrome para ti.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_CmdSession(), asyncio.Lock())
        overlay.process_pending_events(now=20.5)
        bar.process_pending_events(now=20.5)

        assert executor.calls == [("open_or_focus_app", {"query": "Chrome", "app_name": "Chrome"})]
        assert saw_running_pill is True
        assert bar.is_collapsed is True
        assert bar.task_pill_visible is True
        assert any(e.get("phase") == "done" and e.get("status") == "succeeded" for e in pill_events)
        assert overlay.has_active_annotations is False
        assert bar.reply_card_visible is False
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v119_e2e_command_error_or_clarification_shows_notice_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar, _exec = _build_e2e_env(
        tmp_path,
        monkeypatch,
        "v119_cmd_err",
        tool_behavior={"control_chrome_tabs": {"ok": False, "verified": False, "error": "tab_not_found"}},
    )
    try:
        # 1) Tool error -> floating notice MUST appear
        fc = SimpleNamespace(
            id="c_err",
            name="run_jarvis_tool",
            args={"tool_name": "control_chrome_tabs", "arguments": {"action": "close", "tab_hint": "Maps"}},
        )
        tool_done = asyncio.Event()

        class _ErrSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                assert function_responses
                tool_done.set()

            async def receive(self):
                yield _mk_server_msg(in_text="Cierra la pestaña de Maps")
                yield _mk_server_msg(tool_calls=[fc])
                await asyncio.wait_for(tool_done.wait(), timeout=2.0)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="No encontré la pestaña de Maps.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_ErrSession(), asyncio.Lock())
        overlay.process_pending_events(now=30.0)
        bar.process_pending_events(now=30.0)
        assert overlay.has_active_annotations is True
        assert "Maps" in str(overlay._annotations[0].get("text") or "")
        assert bar.reply_card_visible is False

        # 2) Real clarification question after command -> floating notice MUST appear
        overlay.clear_guidance(reason="reset")
        bridge.running = True

        class _ClarifySession:
            async def receive(self):
                yield _mk_server_msg(in_text="Cierra la ventana")
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="¿Cuál ventana quieres cerrar?",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_ClarifySession(), asyncio.Lock())
        overlay.process_pending_events(now=40.0)
        bar.process_pending_events(now=40.0)
        assert overlay.has_active_annotations is True
        assert "Cuál ventana" in str(overlay._annotations[0].get("text") or "")
        assert bar.reply_card_visible is False
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v119_e2e_mid_task_redirection_updates_pill_without_unnecessary_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar, _exec = _build_e2e_env(tmp_path, monkeypatch, "v119_redirect")
    redirects: list[dict[str, Any]] = []
    pill_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.redirecting", lambda _t, p: redirects.append(dict(p)))
    rt.event_bus.subscribe("agent.task_pill", lambda _t, p: pill_events.append(dict(p)))
    try:
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_started_ts = 1.0

        class _RedirSession:
            async def receive(self):
                yield _mk_server_msg(in_text="No, mejor en el otro botón")
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(),
                    out_text="Entendido, cambio al otro botón.",
                    turn_complete=True,
                )
                bridge.running = False

        await bridge._receive_loop(_RedirSession(), asyncio.Lock())
        overlay.process_pending_events(now=50.0)
        bar.process_pending_events(now=50.0)

        assert redirects, "Expected mid-task redirection event"
        assert any(e.get("phase") == "running" for e in pill_events)
        assert overlay.has_active_annotations is False
        assert bar.reply_card_visible is False
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v119_e2e_casual_commentary_and_proactive_greeting_stay_clean_and_listen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt, bridge, overlay, bar, _exec = _build_e2e_env(tmp_path, monkeypatch, "v119_casual")
    try:
        # 1) Proactive greeting without question/notice -> no floating note
        class _GreetSession:
            async def receive(self):
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Hola, aquí lista.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_GreetSession(), asyncio.Lock())
        overlay.process_pending_events(now=60.0)
        bar.process_pending_events(now=60.0)
        assert overlay.has_active_annotations is False
        assert bar.reply_card_visible is False

        # 2) Casual commentary -> suppressed, still listening
        bridge.running = True

        class _CasualSession:
            async def receive(self):
                yield _mk_server_msg(in_text="Qué bien se ve esto")
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Sí, quedó genial.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_CasualSession(), asyncio.Lock())
        overlay.process_pending_events(now=65.0)
        bar.process_pending_events(now=65.0)
        assert overlay.has_active_annotations is False
        assert bridge.voice_control_state == "listening"

        # 3) Follow-up real question right after -> immediately answered on floating note!
        bridge.running = True

        class _FollowupQSession:
            async def receive(self):
                yield _mk_server_msg(in_text="¿Qué hora es?")
                yield _mk_server_msg(model_audio=_tone_pcm16(), out_text="Son las seis.", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_FollowupQSession(), asyncio.Lock())
        overlay.process_pending_events(now=70.0)
        bar.process_pending_events(now=70.0)
        assert overlay.has_active_annotations is True
        assert "seis" in str(overlay._annotations[0].get("text") or "")
    finally:
        bridge.stop()
        bar.close()
        overlay.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Desktop typed fallback & strict budgets
# ---------------------------------------------------------------------------


def test_v119_desktop_apply_chat_task_result_gates_floating_notes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v119_desktop"), offline=True)
    rt.live_voice = None
    guidance_events: list[dict[str, Any]] = []
    bar_events: list[dict[str, Any]] = []
    rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
    rt.event_bus.subscribe("agent.skydive_bar", lambda _t, p: bar_events.append(dict(p)))

    class _FakeLog:
        def __init__(self) -> None:
            self.items: list[str] = []

        def append(self, s: str) -> None:
            self.items.append(s)

    fake = SimpleNamespace(
        runtime=rt,
        chat_log=_FakeLog(),
        _render_task_evidence=lambda _t: None,
        _refresh_approvals=lambda: None,
        _refresh_audit=lambda: None,
    )
    try:
        # Successful command -> NO floating note, history only
        JarvisMainWindow._apply_chat_task_result(
            fake,  # type: ignore[arg-type]
            SimpleNamespace(
                source="skydive_bar",
                user_text="Abre Chrome",
                response_text="Abrí Chrome correctamente.",
                status=SimpleNamespace(value="succeeded"),
            ),
        )
        assert guidance_events == []
        assert len(bar_events) == 1
        assert bar_events[-1]["show_card"] is False
        assert bar_events[-1]["suppress_card"] is True

        # Question -> SHOW floating note
        JarvisMainWindow._apply_chat_task_result(
            fake,  # type: ignore[arg-type]
            SimpleNamespace(
                source="skydive_bar",
                user_text="¿Qué hora es?",
                response_text="Son las seis y media.",
                status=SimpleNamespace(value="succeeded"),
            ),
        )
        assert len(guidance_events) == 1
        assert guidance_events[-1]["action"] == "show"
        assert guidance_events[-1]["keep_visible"] is False

        # Failed task -> SHOW floating notice
        JarvisMainWindow._apply_chat_task_result(
            fake,  # type: ignore[arg-type]
            SimpleNamespace(
                source="skydive_bar",
                user_text="Abre Photoshop",
                response_text="No encontré Photoshop instalado.",
                status=SimpleNamespace(value="failed"),
            ),
        )
        assert len(guidance_events) == 2
        assert guidance_events[-1]["action"] == "show"
    finally:
        rt.shutdown()


def test_v119_strict_prompt_tool_budgets_and_no_drag_drop() -> None:
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION.encode("utf-8")) < 3940
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_tools = json.dumps(
        [t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS],
        ensure_ascii=False,
    )
    assert len(raw_tools.encode("utf-8")) < 3940
    assert "drag_drop" not in VOICE_LIVE_COMPACT_INSTRUCTION
