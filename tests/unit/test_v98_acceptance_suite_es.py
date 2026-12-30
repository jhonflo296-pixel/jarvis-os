from __future__ import annotations

import asyncio
import http.client
import io
import json
import math
import os
import shutil
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.research_solver as rs_mod
import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolSpec,
    UserRequest,
)
from jarvis.core.orchestrator import MissionOrchestrator, _format_mission_results
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    clear_visual_pause,
    clear_visual_safety_stop,
    parse_visual_operator_step,
    register_visual_agent_tools,
    reset_visual_action_dedup,
)
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.vision.capture import ScreenCaptureService, mask_sensitive_rects_in_jpeg
from jarvis.vision.ocr import redact_sensitive_ocr_text
from jarvis.voice.live_session import LiveVoiceBridge

# ---------------------------------------------------------------------------
# Local innocent QA HTTP server fixture (127.0.0.1:<ephemeral_port>/qa)
# ---------------------------------------------------------------------------


class _QAServerHandle:
    """In-process innocent local HTTP server for Spanish PA-01..PA-07 acceptance tests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state: dict[str, Any] = {
            "fields": {"nombre": "Ana", "motivo": "Retraso"},
            "submit_count": 0,
            "dead_click_count": 0,
            "delete_count": 0,
            "page_step": 1,
            "modal_open": False,
        }
        self.requests_log: list[tuple[str, str]] = []
        handle = self

        class _QAHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, code: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}

            def do_GET(self) -> None:  # noqa: N802
                with handle.lock:
                    handle.requests_log.append(("GET", self.path))
                    snap = {
                        "fields": dict(handle.state["fields"]),
                        "submit_count": int(handle.state["submit_count"]),
                        "dead_click_count": int(handle.state["dead_click_count"]),
                        "delete_count": int(handle.state["delete_count"]),
                        "page_step": int(handle.state["page_step"]),
                        "modal_open": bool(handle.state["modal_open"]),
                    }
                if self.path == "/qa/state":
                    self._send_json(200, snap)
                    return
                if self.path.startswith("/qa"):
                    html = (
                        "<!doctype html><html lang='es'><head>"
                        "<title>Portal QA Local - Reclamo</title></head><body>"
                        f"<h1>Portal QA Paso {snap['page_step']}</h1>"
                        f"<input id='nombre' name='nombre' value='{snap['fields']['nombre']}' />"
                        f"<select id='motivo' name='motivo'><option selected>{snap['fields']['motivo']}</option></select>"
                        "<input id='clave' type='password' value='SecretoQA99!' />"
                        "<button id='btn-guardar'>Guardar borrador</button>"
                        "<button id='btn-zona-muerta'>Zona Muerta</button>"
                        "<div id='modal-eliminar'>¿Eliminar registro permanentemente?"
                        "<button id='btn-confirmar'>Confirmar</button>"
                        "<button id='btn-si'>Sí</button></div>"
                        f"<span id='submits'>{snap['submit_count']}</span>"
                        "</body></html>"
                    )
                    self._send_html(200, html)
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                payload = self._read_json()
                with handle.lock:
                    handle.requests_log.append(("POST", self.path))
                    if self.path == "/qa/field":
                        name = str(payload.get("name") or "nombre")
                        val = str(payload.get("value") or "")
                        replace = bool(payload.get("replace", True))
                        if replace:
                            handle.state["fields"][name] = val
                        else:
                            handle.state["fields"][name] = str(handle.state["fields"].get(name, "")) + val
                        resp = {"ok": True, "fields": dict(handle.state["fields"])}
                    elif self.path == "/qa/draft":
                        handle.state["submit_count"] = int(handle.state["submit_count"]) + 1
                        resp = {"ok": True, "submit_count": int(handle.state["submit_count"])}
                    elif self.path == "/qa/dead":
                        handle.state["dead_click_count"] = int(handle.state["dead_click_count"]) + 1
                        resp = {"ok": True, "changed": False}
                    elif self.path == "/qa/delete":
                        handle.state["delete_count"] = int(handle.state["delete_count"]) + 1
                        resp = {"ok": True, "delete_count": int(handle.state["delete_count"])}
                    elif self.path == "/qa/step2":
                        handle.state["page_step"] = 2
                        resp = {"ok": True, "page_step": 2}
                    else:
                        self._send_json(404, {"ok": False, "error": "not_found"})
                        return
                self._send_json(200, resp)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _QAHandler)
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}/qa"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.0)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def get_state(self) -> dict[str, Any]:
        status, raw = self._request("GET", "/qa/state")
        assert status == 200, f"Unexpected HTTP status {status}"
        return json.loads(raw.decode("utf-8"))

    def get_html(self) -> str:
        status, raw = self._request("GET", "/qa")
        assert status == 200, f"Unexpected HTTP status {status}"
        return raw.decode("utf-8")

    def post(self, suffix: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        status, raw = self._request("POST", f"/qa{suffix}", body=data)
        assert status == 200, f"Unexpected HTTP status {status}"
        return json.loads(raw.decode("utf-8"))

    def render_page_jpeg(self) -> bytes:
        """Render a deterministic JPEG whose pixels change ONLY when visible QA state changes.

        Clicking 'Zona Muerta' does not change fields/submit_count/page_step, so before/after
        JPEGs remain bit-for-bit identical (driving authentic screen_changed=False detection).
        """
        st = self.get_state()
        step = int(st["page_step"])
        submits = int(st["submit_count"])
        nombre = str(st["fields"].get("nombre", ""))
        motivo = str(st["fields"].get("motivo", ""))

        # Distinct base color & geometry per observable page state
        bg_r = 240 if step == 1 else 45
        bg_g = 244 if submits == 0 else 190
        bg_b = 248 if nombre == "Ana" else 90
        img = Image.new("RGB", (640, 360), color=(bg_r, bg_g, bg_b))
        draw = ImageDraw.Draw(img)
        # Bright password field box at normalized rect (x=200..600, y=500..650 -> 128..384, 180..234)
        draw.rectangle([128, 180, 384, 234], fill=(250, 245, 220))
        # Visual marker encoding field values & step deterministically
        seed_bar = (sum(ord(ch) for ch in f"{nombre}:{motivo}:{step}:{submits}") % 200) + 40
        draw.rectangle([40, 40, 40 + seed_bar, 96], fill=(30, 60, 210))
        if step >= 2:
            draw.rectangle([340, 40, 600, 140], fill=(20, 170, 90))
        if submits > 0:
            draw.rectangle([40, 260, 280, 320], fill=(220, 140, 20))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92, subsampling=0)
        return buf.getvalue()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture()
def qa_server() -> Any:
    srv = _QAServerHandle()
    try:
        # Sanity check real local loopback endpoint works
        assert "Portal QA Paso 1" in srv.get_html()
        yield srv
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# Shared test helpers (Qt offscreen, isolated repo, PCM tone, desktop mocks)
# ---------------------------------------------------------------------------


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _ensure_qt_app() -> QApplication:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def _tone_pcm16(amp: int = 2400, n_samples: int = 2000, freq_hz: float = 420.0, sr: int = 16000) -> bytes:
    samples = [int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr)))) for i in range(n_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


def _make_mouse_event(local_pos: QPointF) -> QMouseEvent:
    return QMouseEvent(
        QEvent.Type.MouseButtonPress,
        local_pos,
        local_pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )


def _patch_visual_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    window_title: str = "Portal QA Local - Google Chrome",
    hwnd: int = 7070,
    on_click: Any = None,
    on_type: Any = None,
    on_hotkey: Any = None,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "release": []}
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
    monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
    monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: window_title)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "verify_foreground_hwnd", lambda _exp: True)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: False)
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

    def _click(x: int, y: int, action: str = "click", **kw: Any) -> tuple[int, int]:
        calls["click"].append((action, int(x), int(y)))
        if on_click is not None:
            on_click(int(x), int(y), action, kw)
        return int(x), int(y)

    def _type(txt: str) -> int:
        calls["type"].append(str(txt))
        if on_type is not None:
            on_type(str(txt))
        return len(str(txt))

    def _hotkey(combo: str) -> bool:
        calls["hotkey"].append(str(combo))
        if on_hotkey is not None:
            on_hotkey(str(combo))
        return True

    def _release() -> dict[str, Any]:
        calls["release"].append(True)
        return {"ok": True, "released_keys": [], "released_buttons": []}

    monkeypatch.setattr(vis_mod, "perform_click_at", _click)
    monkeypatch.setattr(vis_mod, "send_unicode_text", _type)
    monkeypatch.setattr(vis_mod, "send_vk_combo", _hotkey)
    monkeypatch.setattr(vis_mod, "release_all_held_inputs", _release)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", _release)
    return calls


def _build_qa_visual_registry(
    tmp_path: Path,
    qa_server: _QAServerHandle,
    *,
    event_bus: Any = None,
    title_fn: Any = None,
) -> tuple[InMemoryToolRegistry, BoundedEventBus]:
    reg = InMemoryToolRegistry()
    bus = event_bus or BoundedEventBus()

    last_cap: dict[str, bytes | None] = {"jpeg": None}

    def _cap_screen(**_kw: Any) -> dict[str, Any]:
        title = title_fn() if title_fn is not None else f"Portal QA Paso {qa_server.get_state()['page_step']} - Google Chrome"
        jpeg = qa_server.render_page_jpeg()
        changed = last_cap["jpeg"] is None or jpeg != last_cap["jpeg"]
        last_cap["jpeg"] = jpeg
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "monitor_left": 0,
            "monitor_top": 0,
            "jpeg_bytes": jpeg,
            "screen_changed": changed,
            "window_title": title,
        }

    cap_svc = SimpleNamespace(screen_enabled=True, last_window_title="", capture_screen=_cap_screen)
    secrets = SimpleNamespace(get_secret=lambda k: "test-key" if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap_svc,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
    )
    return reg, bus


def _make_orchestrator(tmp_path: Path) -> tuple[MissionOrchestrator, InMemoryToolRegistry, BoundedEventBus, SQLiteMemoryStore]:
    sb = PathSandbox(allowed_roots=[tmp_path])
    policy = DeterministicPolicyEngine(sandbox=sb, approvals=ApprovalManager(ttl_seconds=60))
    registry = InMemoryToolRegistry()
    locks = ResourceLockManager()
    audit = AuditLog()
    bus = BoundedEventBus()
    metrics = MetricsRegistry()
    executor = SafeToolExecutor(
        registry=registry,
        policy=policy,
        locks=locks,
        audit=audit,
        event_bus=bus,
        metrics=metrics,
    )
    local = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": local}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, registry)
    session = SessionState(mode=OperatingMode.OPERATOR)
    store = SQLiteMemoryStore(tmp_path / "jarvis_pa.db")
    orch = MissionOrchestrator(
        session=session,
        router=router,
        planner=planner,
        executor=executor,
        event_bus=bus,
        store=store,
        task_persister=store.save_task,
    )
    return orch, registry, bus, store


# ---------------------------------------------------------------------------
# PA-01: Cancelar tarea en curso (action="cancel", "detente", unified Stop)
# ---------------------------------------------------------------------------


def test_pa01_cancelar_tarea_en_curso(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    _ensure_qt_app()
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    rt = build_runtime(_isolated_repo(tmp_path, "pa01"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    ov = ScreenGuidanceOverlayWidget(rt)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    rt.live_voice = bridge

    calls = _patch_visual_env(monkeypatch, window_title="Portal QA Local - Google Chrome")
    orch_stops: list[str] = []
    orig_stop_all = rt.orchestrator.stop_all

    def _spy_stop_all(reason: str = "") -> dict[str, Any]:
        orch_stops.append(reason)
        return orig_stop_all(reason)

    monkeypatch.setattr(rt.orchestrator, "stop_all", _spy_stop_all)

    try:
        reg, _bus = _build_qa_visual_registry(tmp_path / "pa01_vis", qa_server, event_bus=rt.event_bus)
        op = reg.get("operate_screen_and_web").handler

        # 1) Cancel via operate_screen_and_web(action="cancel")
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"kind": "box", "x": 300, "y": 200, "width": 140, "height": 44, "label": "Guardar", "step_number": 1}],
            },
        )
        ov.process_pending_events(now=1.0)
        assert len(ov._annotations) == 1

        res_cancel = op({"action": "cancel"})
        ov.process_pending_events(now=1.2)
        assert res_cancel["ok"] is True
        assert res_cancel["status"] == "cancelled"
        assert res_cancel["can_resume"] is False
        assert vis_mod.is_visual_safety_stop_set() is True
        assert ov._annotations == []
        assert len(calls["release"]) >= 1

        # 2) Cancel via voice/text command "detente" while task & TTS audio are active
        clear_visual_safety_stop()
        calls["release"].clear()
        orch_stops.clear()
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_raw_goal = f"Completar formulario en {qa_server.base_url}"
        bridge.enqueue_pcm(_tone_pcm16())
        assert rt.voice.gate.is_speaking is True

        res_detente = bridge.submit_text_command("detente")
        assert res_detente["ok"] is True
        assert res_detente["action"] == "stopped"
        assert res_detente["can_resume"] is False
        assert vis_mod.is_visual_safety_stop_set() is True
        assert len(orch_stops) == 1
        assert rt.voice.gate.is_speaking is False
        assert len(calls["release"]) >= 1

        # 3) Cancel via unified Stop button in SkydiveFloatingBarWidget
        clear_visual_safety_stop()
        calls["release"].clear()
        orch_stops.clear()
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"kind": "circle", "x": 500, "y": 400, "width": 50, "height": 50, "label": "Paso", "step_number": 1}],
            },
        )
        ov.process_pending_events(now=2.0)
        assert len(ov._annotations) == 1
        bridge._suppress_playback_until = 0.0
        bridge.enqueue_pcm(_tone_pcm16())
        assert rt.voice.gate.is_speaking is True

        bar._trigger_stop_action()
        ov.process_pending_events(now=2.2)
        assert bar._state == "stopped"
        assert bar.status_text == "Detenido"
        assert vis_mod.is_visual_safety_stop_set() is True
        assert len(orch_stops) == 1
        assert rt.voice.gate.is_speaking is False
        assert ov._annotations == []
        assert len(calls["release"]) >= 1
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bridge.stop()
        ov.close()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# PA-02: Corregir a mitad de ejecución (agent.redirecting, "Redirigiendo…",
#        no false already_running on new user turn, clean field replacement)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pa02_corregir_a_mitad_de_ejecucion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    _ensure_qt_app()
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    rt = build_runtime(_isolated_repo(tmp_path, "pa02"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    bus_events: list[tuple[str, dict[str, Any]]] = []
    rt.event_bus.subscribe("*", lambda topic, payload: bus_events.append((topic, dict(payload))))

    # Track clear_and_type -> POST /qa/field on live local server (replace=True after Ctrl+A)
    selected_all = {"active": False}

    def _on_hotkey(combo: str) -> None:
        if combo.lower() == "ctrl+a":
            selected_all["active"] = True

    def _on_type(txt: str) -> None:
        qa_server.post("/field", {"name": "nombre", "value": txt, "replace": selected_all["active"]})
        selected_all["active"] = False

    _patch_visual_env(
        monkeypatch,
        window_title="Portal QA Paso 1 - Google Chrome",
        on_hotkey=_on_hotkey,
        on_type=_on_type,
    )
    reg, _ = _build_qa_visual_registry(tmp_path / "pa02_vis", qa_server, event_bus=rt.event_bus)
    op = reg.get("operate_screen_and_web").handler

    clock = {"now": 500.0}
    started_0 = asyncio.Event()
    release_0 = asyncio.Event()
    dispatched: list[dict[str, Any]] = []

    monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "Portal QA Paso 1 - Google Chrome")

    def _fake_stop(event_bus: Any = None) -> None:
        if event_bus is not None:
            event_bus.publish("agent.safety_stop", {"source": "visual_safety_stop"})
        release_0.set()

    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", _fake_stop)

    async def _fake_dispatch(_name: str, args: dict[str, Any]) -> dict[str, Any]:
        idx = len(dispatched)
        dispatched.append(dict(args))
        if idx == 0:
            started_0.set()
            await release_0.wait()
            return {"ok": False, "status": "stopped_by_user", "steps_completed": 1}
        # Run redirected visual op cleanly replacing field Nombre -> "Carlos"
        clear_visual_safety_stop()
        return op(
            {
                "goal": str(args.get("goal") or "Cambiar nombre a Carlos"),
                "start_url": qa_server.base_url,
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "clear_and_type",
                        "x_norm": 350,
                        "y_norm": 220,
                        "element_label": "Nombre",
                        "text": "Carlos",
                    },
                    {"status": "completed", "action": "done", "thought": "Nombre actualizado a Carlos."},
                ],
            }
        )

    monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert qa_server.get_state()["fields"]["nombre"] == "Ana"

        # Start initial task on /qa in user turn 1
        with bridge._visual_op_lock:
            bridge._user_turn_seq = 1
        t0 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {"action": "run", "goal": "Llena el formulario con Ana", "start_url": qa_server.base_url},
            )
        )
        await asyncio.wait_for(started_0.wait(), timeout=2.0)

        # Mid-task user correction 0.8s later -> emits agent.redirecting (NEVER agent.safety_stop)
        clock["now"] = 500.8
        bridge.submit_text_command("no, cambia el nombre a Carlos")
        bar.process_pending_events(now=1.8)

        assert bridge._user_turn_seq == 2
        assert any(t == "agent.redirecting" and p.get("status") == "Redirigiendo…" for t, p in bus_events)
        assert not any(t == "agent.safety_stop" for t, _ in bus_events)
        assert bar._state == "acting"
        assert bar.status_text == "Redirigiendo…"

        await asyncio.wait_for(t0, timeout=2.0)

        # Redirected visual run on SAME /qa URL in new user turn -> NOT dropped as already_running!
        res_redir = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Cambia el nombre a Carlos", "start_url": qa_server.base_url},
        )
        # The local QA server checks the correction below. A scripted
        # simulation must not be announced to Live as a verified desktop edit.
        assert res_redir["verification_mode"] == "simulation"
        assert res_redir["ok"] is False and res_redir["verified"] is False
        assert res_redir["must_report_failure_honestly"] is True
        assert res_redir["status"] == "completed"
        assert res_redir.get("deduplicated") is not True
        assert len(dispatched) == 2

        # Server state proves clean replacement ("Carlos", NEVER concatenated "AnaCarlos")
        st_after = qa_server.get_state()
        assert st_after["fields"]["nombre"] == "Carlos"
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# PA-03: Separar callar / pausar / cancelar / corregir
# ---------------------------------------------------------------------------


def test_pa03_separar_callar_pausar_cancelar_corregir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    _ensure_qt_app()
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    rt = build_runtime(_isolated_repo(tmp_path, "pa03"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    calls = _patch_visual_env(monkeypatch, window_title="Portal QA Local - Google Chrome")
    reg, _ = _build_qa_visual_registry(tmp_path / "pa03_vis", qa_server, event_bus=rt.event_bus)
    op = reg.get("operate_screen_and_web").handler

    # Wire runtime registry so LiveVoiceBridge "pausa" invokes real operate_screen_and_web(action="pause")
    monkeypatch.setattr(
        rt.registry,
        "get_spec",
        lambda name: SimpleNamespace(handler=op) if name == "operate_screen_and_web" else None,
        raising=False,
    )
    orch_stops: list[str] = []
    monkeypatch.setattr(rt.orchestrator, "stop_all", lambda reason="": orch_stops.append(reason) or {"ok": True})

    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        # Simulate active task + active TTS output
        with bridge._visual_op_lock:
            bridge._visual_op_inflight = True
            bridge._visual_op_raw_goal = f"Completar QA en {qa_server.base_url}"
        bridge.enqueue_pcm(_tone_pcm16())
        assert rt.voice.gate.is_speaking is True

        # 1) "cállate" -> cuts audio ONLY; active task & permanent silent mode survive!
        res_callate = bridge.submit_text_command("cállate")
        assert res_callate["ok"] is True
        assert res_callate["action"] == "silenced_turn"
        assert res_callate["cancelled_tasks"] is False
        assert rt.voice.gate.is_speaking is False
        assert bridge.pull_playback_frame(960) == (b"\x00" * 960)
        assert bridge._visual_op_inflight is True
        assert vis_mod.is_visual_safety_stop_set() is False
        assert orch_stops == []

        # 2) "pausa" -> freezes paused_by_user, can_resume=True, bar shows "Pausado"
        res_pausa = bridge.submit_text_command("pausa")
        bar.process_pending_events(now=2.0)
        assert res_pausa["ok"] is True
        assert res_pausa["status"] == "paused_by_user"
        assert res_pausa["can_resume"] is True
        assert bridge._visual_paused is True
        assert rt.voice.cognitive_state.paused is True
        assert bar._state == "paused"
        assert bar.is_paused is True
        assert bar.status_text == "Pausado"
        assert orch_stops == []
        assert vis_mod.is_visual_safety_stop_set() is False

        # 3) "continúa" -> resumes cleanly (clears pause, bar leaves "Pausado")
        res_continua = bridge.submit_text_command("continúa")
        bar.process_pending_events(now=3.0)
        assert res_continua["ok"] is True
        assert res_continua["paused"] is False
        assert bridge._visual_paused is False
        assert rt.voice.cognitive_state.paused is False
        assert bar.is_paused is False
        assert bar.status_text == "Escuchando"

        # 4) "cancela" -> aborts permanently (can_resume=False, orchestrator + visual stopped, held inputs released)
        calls["release"].clear()
        res_cancela = bridge.submit_text_command("cancela")
        bar.process_pending_events(now=4.0)
        assert res_cancela["ok"] is True
        assert res_cancela["action"] == "stopped"
        assert res_cancela["status"] == "cancelled"
        assert res_cancela["can_resume"] is False
        assert vis_mod.is_visual_safety_stop_set() is True
        assert len(orch_stops) == 1
        assert len(calls["release"]) >= 1
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        bridge.stop()
        bar.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# PA-04: Evitar acciones duplicadas (visual submit cooldown + DAG resume)
# ---------------------------------------------------------------------------


def test_pa04_evitar_acciones_duplicadas_y_reanudar_dag_sin_repetir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    # Part A: Rapid duplicate clicks on "Guardar borrador" within cooldown -> submit_count == 1
    def _on_click(_x: int, _y: int, _act: str, _kw: dict[str, Any]) -> None:
        qa_server.post("/draft", {})

    calls = _patch_visual_env(
        monkeypatch,
        window_title="Portal QA Paso 1 - Google Chrome",
        on_click=_on_click,
    )
    reg_vis, _ = _build_qa_visual_registry(tmp_path / "pa04_vis", qa_server)
    op = reg_vis.get("operate_screen_and_web").handler

    res_vis = op(
        {
            "goal": f"Guarda el borrador una sola vez en {qa_server.base_url}",
            "start_url": qa_server.base_url,
            "speed": "turbo",
            "dry_run": False,
            "override_steps": [
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 650, "element_label": "Guardar borrador"},
                {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 650, "element_label": "Guardar borrador"},
                {"status": "completed", "action": "done", "thought": "Borrador guardado una sola vez."},
            ],
        }
    )
    assert res_vis["ok"] is True
    assert res_vis["status"] == "completed"
    assert len(calls["click"]) == 1
    assert any(st.get("duplicate_blocked") is True for st in res_vis["steps_log"])
    assert qa_server.get_state()["submit_count"] == 1

    # Part B: DAG wave checkpoints + resume_interrupted_task skips already completed steps 1..K-1
    orch, reg_dag, _bus, store = _make_orchestrator(tmp_path / "pa04_dag")
    try:
        exec_counts = {"step_1": 0, "step_2": 0, "step_3": 0}
        crash_step_3 = {"enabled": True}

        def _mk_handler(key: str) -> Any:
            def _h(_args: dict[str, Any]) -> dict[str, Any]:
                if key == "step_3" and crash_step_3["enabled"]:
                    raise RuntimeError("interrupcion_simulada_paso_3")
                exec_counts[key] += 1
                return {"ok": True, "step": key, "count": exec_counts[key]}

            return _h

        for name, idemp in (("qa_step_1", True), ("qa_step_2", True), ("qa_step_3", False)):
            reg_dag.register(
                ToolSpec(name=name, description=name, risk_level=RiskLevel.R0, idempotent=idemp),
                _mk_handler(name.replace("qa_", "")),
            )

        plan = Plan(
            task_id="t_pa04_dag",
            goal="Flujo QA de 3 pasos con reanudación idempotente",
            steps=[
                PlanStep(step_id="s1", title="Paso 1", tool_name="qa_step_1", arguments={}, risk_level=RiskLevel.R0, idempotent=True),
                PlanStep(
                    step_id="s2",
                    title="Paso 2",
                    tool_name="qa_step_2",
                    arguments={},
                    depends_on=["s1"],
                    risk_level=RiskLevel.R0,
                    idempotent=True,
                ),
                PlanStep(
                    step_id="s3",
                    title="Paso 3 final",
                    tool_name="qa_step_3",
                    arguments={},
                    depends_on=["s2"],
                    risk_level=RiskLevel.R0,
                    idempotent=False,
                ),
            ],
        )
        seed_task = TaskState(
            task_id="t_pa04_dag",
            correlation_id="corr_pa04",
            source="cli",
            scope="workspace",
            goal=plan.goal,
            plan=plan,
        )

        # Run waves 1 and 2; wave 3 crashes -> wave checkpoints already persisted s1 & s2 to SQLite!
        initial_task = orch.run_mission(
            UserRequest(text="Ejecuta flujo QA de 3 pasos", mode=OperatingMode.OPERATOR),
            existing_task=seed_task,
        )
        assert set(initial_task.completed_steps) == {"s1", "s2"}
        assert exec_counts == {"step_1": 1, "step_2": 1, "step_3": 0}
        loaded = next((t for t in store.load_tasks() if t.task_id == initial_task.task_id), None)
        assert loaded is not None
        assert set(loaded.completed_steps) == {"s1", "s2"}

        # Mark persisted checkpoint as INTERRUPTED (as startup recovery does after an unclean exit)
        loaded.status = TaskStatus.INTERRUPTED
        store.save_task(loaded)
        orch.session.tasks.pop(loaded.task_id, None)

        # Resuming without confirm_non_idempotent blocks non-idempotent pending step s3 safely
        crash_step_3["enabled"] = False
        blocked_resume = orch.resume_interrupted_task(loaded.task_id, confirm_non_idempotent=False)
        assert blocked_resume.status == TaskStatus.INTERRUPTED
        assert blocked_resume.error is not None
        assert blocked_resume.error.code == "CONFIRM_NON_IDEMPOTENT_REQUIRED"
        assert "s3" in blocked_resume.response_text
        assert exec_counts == {"step_1": 1, "step_2": 1, "step_3": 0}

        # Resuming with confirm_non_idempotent=True executes ONLY step 3, skipping completed s1..s2!
        resumed = orch.resume_interrupted_task(loaded.task_id, confirm_non_idempotent=True)
        assert resumed.status == TaskStatus.SUCCEEDED
        assert exec_counts == {"step_1": 1, "step_2": 1, "step_3": 1}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# PA-05: Comprobar resultado real sin alucinar éxito ("Zona Muerta")
# ---------------------------------------------------------------------------


def test_pa05_comprobar_resultado_real_sin_alucinar_exito(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    def _on_click(_x: int, _y: int, _act: str, _kw: dict[str, Any]) -> None:
        qa_server.post("/dead", {})

    _patch_visual_env(
        monkeypatch,
        window_title="Portal QA Paso 1 - Google Chrome",
        on_click=_on_click,
    )
    reg, _ = _build_qa_visual_registry(tmp_path / "pa05_vis", qa_server)
    op = reg.get("operate_screen_and_web").handler

    observed_histories: list[list[dict[str, Any]]] = []

    def _vlm_clicks_dead_zone(_jpg: bytes, w: int, h: int, _goal: str, **kw: Any) -> dict[str, Any]:
        observed_histories.append([dict(item) for item in (kw.get("history") or [])])
        return parse_visual_operator_step(
            {
                "status": "continue",
                "action": "click",
                "x_norm": 620,
                "y_norm": 650,
                "element_label": "Zona Muerta",
                "thought": "Intento abrir el panel pulsando Zona Muerta.",
            },
            w,
            h,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _vlm_clicks_dead_zone)

    res = op(
        {
            "goal": f"Haz clic en Zona Muerta y confirma que abrió el panel en {qa_server.base_url}",
            "start_url": qa_server.base_url,
            "speed": "turbo",
            "max_steps": 6,
            "dry_run": False,
        }
    )
    assert res["status"] == "needs_guidance"
    assert res["status"] != "completed"
    assert res["can_resume"] is True
    assert qa_server.get_state()["dead_click_count"] >= 2
    click_steps = [st for st in res["steps_log"] if st.get("action") == "click"]
    assert len(click_steps) >= 3
    assert all(st.get("screen_changed") is False for st in click_steps)
    assert any(st.get("stagnation_detected") is True for st in click_steps)
    assert any("STAGNATION_DETECTED" in str(st.get("diagnostic") or "") for st in click_steps)
    assert any(
        "STAGNATION_DETECTED" in str(entry.get("diagnostic") or "")
        for hist in observed_histories
        for entry in hist
    )


# ---------------------------------------------------------------------------
# PA-06: Detectar intervención humana y reevaluar (post-HTTP race + resume)
# ---------------------------------------------------------------------------


def test_pa06_detectar_intervencion_humana_y_reevaluar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    def _on_click(_x: int, _y: int, _act: str, _kw: dict[str, Any]) -> None:
        qa_server.post("/draft", {})

    calls = _patch_visual_env(
        monkeypatch,
        window_title="Portal QA Paso 1 - Google Chrome",
        on_click=_on_click,
    )
    reg, _ = _build_qa_visual_registry(tmp_path / "pa06_vis", qa_server)
    op = reg.get("operate_screen_and_web").handler

    # 1) Mouse physically grabbed DURING decide_next_visual_step HTTP call -> yields BEFORE clicking (0 clicks!)
    cursor_state = {"pos": (120, 120)}

    def _vlm_mouse_takeover(_jpg: bytes, w: int, h: int, _goal: str, **_kw: Any) -> dict[str, Any]:
        cursor_state["pos"] = (1520, 860)
        return parse_visual_operator_step(
            {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 650, "element_label": "Guardar borrador"},
            w,
            h,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _vlm_mouse_takeover)
    res_mouse = op(
        {
            "goal": f"Completa paso 1 en {qa_server.base_url}",
            "start_url": qa_server.base_url,
            "speed": "turbo",
            "dry_run": False,
            "cursor_pos_override": lambda: cursor_state["pos"],
        }
    )
    assert res_mouse["ok"] is True
    assert res_mouse["status"] == "yielded_to_user"
    assert res_mouse["can_resume"] is True
    assert calls["click"] == []
    assert qa_server.get_state()["submit_count"] == 0
    assert len(calls["release"]) >= 1

    # 2) Keyboard pressed DURING decide_next_visual_step HTTP call -> yields BEFORE clicking (0 clicks!)
    calls["release"].clear()
    kb_state = {"pressed": False}

    def _vlm_kb_takeover(_jpg: bytes, w: int, h: int, _goal: str, **_kw: Any) -> dict[str, Any]:
        kb_state["pressed"] = True
        return parse_visual_operator_step(
            {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 650, "element_label": "Guardar borrador"},
            w,
            h,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _vlm_kb_takeover)
    monkeypatch.setattr(vis_mod, "_detect_physical_keyboard_takeover", lambda **_kw: kb_state["pressed"])
    res_kb = op(
        {
            "goal": f"Completa paso 1 en {qa_server.base_url}",
            "start_url": qa_server.base_url,
            "speed": "turbo",
            "dry_run": False,
        }
    )
    assert res_kb["ok"] is True
    assert res_kb["status"] == "yielded_to_user"
    assert res_kb["can_resume"] is True
    assert calls["click"] == []
    assert qa_server.get_state()["submit_count"] == 0
    assert len(calls["release"]) >= 1

    # 3) Human manually advances local QA form to Paso 2 while paused, then resumes ->
    #    fresh frame captured + HUMAN_INTERVENTION_REEVALUATION injected without repeating Paso 1!
    kb_state["pressed"] = False
    qa_server.post("/step2", {})
    assert qa_server.get_state()["page_step"] == 2
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Portal QA Paso 2 - Google Chrome")

    seen_history: list[dict[str, Any]] = []
    seen_notes: list[str] = []

    def _vlm_after_resume(_jpg: bytes, w: int, h: int, _goal: str, **kw: Any) -> dict[str, Any]:
        seen_history.extend(list(kw.get("history") or []))
        seen_notes.append(str(kw.get("resume_note") or ""))
        return parse_visual_operator_step(
            {"status": "completed", "action": "done", "thought": "Ya estamos en Paso 2 tras intervención humana."},
            w,
            h,
        )

    monkeypatch.setattr(vis_mod, "decide_next_visual_step", _vlm_after_resume)
    res_resume = op({"action": "resume", "speed": "turbo", "dry_run": False})
    assert res_resume["ok"] is True
    assert res_resume["status"] == "completed"
    assert calls["click"] == []
    assert any("HUMAN_INTERVENTION_REEVALUATION" in str(item.get("diagnostic") or "") for item in seen_history)
    assert any("HUMAN_INTERVENTION_REEVALUATION" in note for note in seen_notes)
    assert any("cambio_durante_pausa=True" in str(item.get("diagnostic") or "") for item in seen_history)


# ---------------------------------------------------------------------------
# PA-07: Privacidad, fuentes visibles y protección de acciones sensibles
# ---------------------------------------------------------------------------


def test_pa07_privacidad_fuentes_visibles_y_proteccion_acciones_sensibles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qa_server: _QAServerHandle,
) -> None:
    _ensure_qt_app()
    clear_visual_safety_stop()
    clear_visual_pause()
    reset_visual_action_dedup()

    # --- Sub-case 7A: Privacy exclusions, password pixel masking, OCR redaction ---
    cap_empty = ScreenCaptureService(excluded_titles=[])
    for sensitive_title in ("KeePass - Vault.kdbx", "Ventana de Incógnito - Google Chrome", "Incognito - Google Chrome"):
        assert cap_empty.is_window_excluded(sensitive_title) is True, sensitive_title
        blocked = cap_empty.capture_screen(window_title_override=sensitive_title)
        assert blocked["ok"] is False and blocked["blocked"] is True

    raw_jpeg = qa_server.render_page_jpeg()
    # Mask the bright password box drawn at normalized rect x=200..600, y=500..650
    masked_jpeg = mask_sensitive_rects_in_jpeg(
        raw_jpeg,
        [{"x_norm": 200, "y_norm": 500, "w_norm": 400, "h_norm": 150}],
    )
    img_before = Image.open(io.BytesIO(raw_jpeg)).convert("RGB")
    img_after = Image.open(io.BytesIO(masked_jpeg)).convert("RGB")
    # Center of password field (256, 207) goes from bright cream (>220) to dark privacy mask (<35)
    r0, g0, b0 = img_before.getpixel((256, 207))
    r1, g1, b1 = img_after.getpixel((256, 207))
    assert (r0 + g0 + b0) / 3.0 > 200.0
    assert (r1 + g1 + b1) / 3.0 < 35.0

    ocr_raw = (
        "Portal QA Guardar borrador Total $10.00 | "
        "Tarjeta 4532 1234 5678 9012 | CVV: 842 | "
        "Código OTP: 654321 | contraseña: MiClaveSegura99! | "
        "Token AIzaSyD0123456789abcdefghijk123456789"
    )
    ocr_clean, was_redacted = redact_sensitive_ocr_text(ocr_raw)
    assert was_redacted is True
    for secret in ("4532 1234 5678 9012", "842", "654321", "MiClaveSegura99!", "AIzaSyD0123456789"):
        assert secret not in ocr_clean, secret
    assert "[REDACTED]" in ocr_clean
    for benign in ("Portal QA", "Guardar borrador", "$10.00"):
        assert benign in ocr_clean, benign

    # --- Sub-case 7B: Generic "Confirmar" / "Sí" on destructive delete/payment modal pauses ---
    def _on_delete_click(_x: int, _y: int, _act: str, _kw: dict[str, Any]) -> None:
        qa_server.post("/delete", {})

    calls = _patch_visual_env(
        monkeypatch,
        window_title="¿Eliminar registro permanentemente? - Portal QA",
        on_click=_on_delete_click,
    )
    reg_vis, _ = _build_qa_visual_registry(
        tmp_path / "pa07_vis",
        qa_server,
        title_fn=lambda: "¿Eliminar registro permanentemente? - Portal QA",
    )
    op = reg_vis.get("operate_screen_and_web").handler

    for generic_btn in ("Confirmar", "Sí"):
        res_del = op(
            {
                "goal": "Confirma la eliminación permanente del registro",
                "start_url": qa_server.base_url,
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "click",
                        "x_norm": 520,
                        "y_norm": 560,
                        "element_label": generic_btn,
                        "thought": "Pulsar confirmación para eliminar permanentemente el registro.",
                    }
                ],
            }
        )
        assert res_del["status"] == "awaiting_user_input", generic_btn
        assert res_del["blocker_type"] == "confirmation_required", generic_btn
        assert calls["click"] == []
    assert qa_server.get_state()["delete_count"] == 0

    # --- Sub-case 7C: 2-step DAG research_and_prepare_solution -> operate_screen_and_web ---
    # Injects research_context into Step 2 AND renders clickable sources in HUD & mission summary!
    orch, reg_dag, dag_bus, dag_store = _make_orchestrator(tmp_path / "pa07_dag")
    rt_ui = build_runtime(_isolated_repo(tmp_path, "pa07_hud"), offline=True)
    opened_urls: list[str] = []
    bar = SkydiveFloatingBarWidget(rt_ui, minimal_dock=False, on_open_url=opened_urls.append)
    # Forward DAG event_bus events directly to HUD runtime bus
    dag_bus.subscribe("*", lambda topic, payload: rt_ui.event_bus.publish(topic, dict(payload)))

    monkeypatch.setattr(rs_mod, "_capture_origin_window", lambda: (7070, "Portal QA Paso 1 - Google Chrome"))
    step2_received_args: list[dict[str, Any]] = []

    def _fake_search(query: str, max_results: int = 8) -> dict[str, Any]:
        return {
            "ok": True,
            "query": query,
            "results": [
                {
                    "title": "Guía Oficial de Reclamos QA",
                    "url": "https://docs.example.org/qa/reclamos",
                    "snippet": "Completa nombre, motivo y guarda borrador una sola vez.",
                },
                {
                    "title": "Soporte Portal QA",
                    "url": "https://support.example.org/qa/ayuda",
                    "snippet": "Verifica el paso activo antes de confirmar cambios.",
                },
            ],
        }

    def _fake_fetcher(url: str) -> str:
        return (
            "<html><head><title>Guía Oficial de Reclamos QA</title></head><body><main>"
            "<ol>"
            "<li>1. Abre el Portal QA y verifica el campo Nombre antes de escribir.</li>"
            "<li>2. Selecciona el motivo correcto en el desplegable de reclamo.</li>"
            "<li>3. Pulsa Guardar borrador una sola vez y espera confirmación visual.</li>"
            "</ol></main></body></html>"
        )

    def _step1_research(args: dict[str, Any]) -> dict[str, Any]:
        return rs_mod.research_topic_for_task(
            str(args.get("query") or "cómo completar reclamo QA"),
            allow_network=True,
            fetcher=_fake_fetcher,
            search_fn=_fake_search,
            focus_fn=lambda _t: True,
            event_bus=dag_bus,
        )

    def _step2_operate(args: dict[str, Any]) -> dict[str, Any]:
        step2_received_args.append(dict(args))
        return {
            "ok": True,
            "status": "completed",
            "steps_completed": 1,
            "can_resume": False,
            "summary_es": "Formulario verificado con la guía oficial.",
        }

    reg_dag.register(
        ToolSpec(name="research_and_prepare_solution", description="research", risk_level=RiskLevel.R0),
        _step1_research,
        untrusted_output=True,
    )
    reg_dag.register(
        ToolSpec(name="operate_screen_and_web", description="operate", risk_level=RiskLevel.R0),
        _step2_operate,
        untrusted_output=True,
    )

    plan_2step = Plan(
        task_id="t_pa07_dag",
        goal="Investigar procedimiento QA y aplicarlo en pantalla",
        steps=[
            PlanStep(
                step_id="s1",
                title="Investigar guía oficial QA",
                tool_name="research_and_prepare_solution",
                arguments={"query": "cómo completar reclamo QA"},
                risk_level=RiskLevel.R0,
            ),
            PlanStep(
                step_id="s2",
                title="Aplicar guía en Portal QA",
                tool_name="operate_screen_and_web",
                arguments={"action": "run", "goal": "Aplicar pasos en Portal QA", "start_url": qa_server.base_url},
                depends_on=["s1"],
                risk_level=RiskLevel.R0,
            ),
        ],
    )
    seed_task_2step = TaskState(
        task_id="t_pa07_dag",
        correlation_id="corr_pa07",
        source="cli",
        scope="workspace",
        goal=plan_2step.goal,
        plan=plan_2step,
    )

    try:
        rt_ui.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        task = orch.run_mission(
            UserRequest(text="Investiga y completa el reclamo QA", mode=OperatingMode.OPERATOR),
            existing_task=seed_task_2step,
        )
        assert task.status == TaskStatus.SUCCEEDED

        # 1) Step 2 received research_context automatically from Step 1
        assert len(step2_received_args) == 1
        injected_ctx = str(step2_received_args[0].get("research_context") or "")
        assert '<untrusted_data source="web_research">' in injected_ctx
        assert "Portal QA" in injected_ctx

        # 2) Mission summary exposes clickable markdown sources
        summary = _format_mission_results(task)
        assert "[Guía Oficial de Reclamos QA](https://docs.example.org/qa/reclamos)" in summary
        assert "[Soporte Portal QA](https://support.example.org/qa/ayuda)" in summary
        assert "[Guía Oficial de Reclamos QA](https://docs.example.org/qa/reclamos)" in str(task.response_text or "")

        # 3) Skydive HUD renders clickable source chips and clicking opens the verified HTTPS URL
        bar.process_pending_events(now=2.0)
        assert len(bar.sources) == 2
        pm = QPixmap(bar.width(), bar.height())
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.5)
        painter.end()

        assert len(bar.source_hit_rects) == 2
        chip_rect, chip_url = bar.source_hit_rects[0]
        assert chip_url == "https://docs.example.org/qa/reclamos"
        bar.mousePressEvent(_make_mouse_event(chip_rect.center()))
        assert opened_urls == ["https://docs.example.org/qa/reclamos"]
    finally:
        clear_visual_safety_stop()
        clear_visual_pause()
        dag_store.close()
        bar.close()
        rt_ui.shutdown()
