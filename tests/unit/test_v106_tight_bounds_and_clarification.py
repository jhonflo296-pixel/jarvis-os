from __future__ import annotations

import inspect
import io
import json
import sqlite3
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import jarvis.tools.visual_agent as vis_mod
from jarvis.core.contracts import (
    DataSensitivity,
    OperatingMode,
    Plan,
    PlanStep,
    TaskStatus,
    UserRequest,
)
from jarvis.core.orchestrator import MissionOrchestrator, _format_guide_on_screen_result
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus, CancellationToken, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _match_guidance_target_in_ocr,
    _match_guidance_target_in_uia,
    _normalize_uia_controls_for_guidance,
    clear_visual_pause,
    clear_visual_safety_stop,
    locate_guidance_targets,
    register_visual_agent_tools,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)


def _make_sample_jpeg(size: tuple[int, int] = (640, 360), rgb: tuple[int, int, int] = (28, 36, 48)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


class _FixedPlanner(CognitivePlanner):
    def __init__(self, router: ModelRouter, registry: InMemoryToolRegistry, steps: list[PlanStep]) -> None:
        super().__init__(router, registry)
        self._steps = list(steps)

    def try_fast_build_plan(self, task_id: str, goal: str) -> Plan | None:
        return Plan(task_id=task_id, goal=goal, steps=[s.model_copy(deep=True) for s in self._steps])

    def build_plan(
        self,
        task_id: str,
        goal: str,
        context: dict[str, Any],
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
    ) -> Plan:
        return Plan(task_id=task_id, goal=goal, steps=[s.model_copy(deep=True) for s in self._steps])


class _SpyCaptureService:
    def __init__(
        self,
        *,
        screen_enabled: bool = True,
        window_title: str = "Panel Principal",
        monitor_left: int = 0,
        monitor_top: int = 0,
        width: int = 1920,
        height: int = 1080,
        jpeg_bytes: bytes | None = None,
    ) -> None:
        self.screen_enabled = screen_enabled
        self.last_window_title = ""
        self.window_title = window_title
        self.monitor_left = monitor_left
        self.monitor_top = monitor_top
        self.width = width
        self.height = height
        self.jpeg_bytes = jpeg_bytes if jpeg_bytes is not None else _make_sample_jpeg()
        self.capture_calls: list[dict[str, Any]] = []

    def is_window_excluded(self, title: str) -> bool:
        low = str(title or "").lower()
        return any(tok in low for tok in ("keepass", "1password", "bitwarden", "incógnito", "incognito"))

    def _any_visible_excluded_window(self) -> str | None:
        return None

    def list_monitors(self) -> list[dict[str, Any]]:
        return [
            {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
            {"index": 2, "left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
            {"index": 3, "left": 1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
        ]

    def capture_screen(self, **kwargs: Any) -> dict[str, Any]:
        self.capture_calls.append(dict(kwargs))
        return {
            "ok": True,
            "blocked": False,
            "width": self.width,
            "height": self.height,
            "monitor_left": self.monitor_left,
            "monitor_top": self.monitor_top,
            "jpeg_bytes": self.jpeg_bytes,
            "screen_changed": True,
            "window_title": self.window_title,
        }


def _patch_input_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    spies: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "wheel": [], "move": [], "drag": []}
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda *a, **kw: spies["click"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *a, **kw: spies["type"].append((a, kw)) or 0)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *a, **kw: spies["hotkey"].append((a, kw)) or True)
    monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *a, **kw: spies["wheel"].append((a, kw)) or {"ok": True})
    monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *a, **kw: spies["move"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "perform_drag_drop", lambda *a, **kw: spies["drag"].append((a, kw)) or (0, 0))
    return spies


def _patch_window_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 8101,
    title: str = "Panel Principal",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    import jarvis.tools.windows_control as wc_mod

    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 80, "y": 60, "w": 1200, "h": 800}),
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: dpi_scale)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: dict(monitor_rect or {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}),
    )


def _build_env(
    tmp_path: Path,
    *,
    capture: _SpyCaptureService | None = None,
    api_key: str = "test-v106-key",
    consent_active: bool = False,
    offline_only: bool = False,
    permissions: PersistentPermissionManager | None = None,
    cancel_token: CancellationToken | None = None,
) -> tuple[
    InMemoryToolRegistry,
    BoundedEventBus,
    _SpyCaptureService,
    ModelRouter,
    ScreenShareConsent,
    list[dict[str, Any]],
]:
    clear_visual_safety_stop()
    clear_visual_pause()
    reg = InMemoryToolRegistry()
    bus = BoundedEventBus()
    guidance_events: list[dict[str, Any]] = []
    bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
    cap = capture or _SpyCaptureService()
    consent = ScreenShareConsent()
    if consent_active:
        consent.grant()
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=offline_only,
        allow_cloud_for_private=False,
        screen_consent=consent,
    )
    secrets = SimpleNamespace(get_secret=lambda k: api_key if k == "GEMINI_API_KEY" else "")
    register_visual_agent_tools(
        reg,
        capture_service=cap,  # type: ignore[arg-type]
        secrets=secrets,  # type: ignore[arg-type]
        event_bus=bus,
        data_dir=tmp_path,
        persistent_permissions=permissions,
        decision_router=router,
        cancel_token=cancel_token,
    )
    return reg, bus, cap, router, consent, guidance_events


# ---------------------------------------------------------------------------
# 1. Nested UIA Container (480x80) vs Tight Inner Leaf Text/Button (92x20)
# ---------------------------------------------------------------------------


def test_v106_nested_uia_container_prefers_tight_inner_leaf_without_inflation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=8110, title="Explorador de Proyectos", dpi_scale=1.0)
    mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}

    # Parent ListItem/Group (480x80) AND inner Text/Button (92x20) matching the exact same label
    raw_controls = [
        {"name": "Proyecto Alfa", "role": "ListItem", "rect": {"x": 120, "y": 210, "w": 480, "h": 80}},
        {"name": "Proyecto Alfa", "role": "Group", "rect": {"x": 120, "y": 210, "w": 480, "h": 80}},
        {"name": "Proyecto Alfa", "role": "Text", "rect": {"x": 136, "y": 240, "w": 92, "h": 20}},
        {"name": "Configuración", "role": "Button", "rect": {"x": 244, "y": 240, "w": 96, "h": 20}},
    ]
    normalized = _normalize_uia_controls_for_guidance(raw_controls, mon)
    match = _match_guidance_target_in_uia("Señala Proyecto Alfa", normalized, mon, dpi_scale=1.0)
    assert match["matched"] is True
    assert match["needs_clarification"] is False
    ann = match["annotation"]
    assert ann["w"] == 92
    assert ann["h"] == 20
    assert ann["x"] == 182
    assert ann["y"] == 250
    assert ann["bbox"] == [136, 240, 228, 260]
    # Tight bbox must NOT spill into the neighboring button starting at x=244
    assert ann["bbox"][2] < 244

    # Full guide_on_screen path: warm UIA < 50ms, 0 capture, 0 clicks
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(raw_controls))
    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path)
    guide = reg.get("guide_on_screen").handler

    latencies_ms: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        res = guide({"action": "show", "goal": "¿Dónde está Proyecto Alfa?"})
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["ok"] is True and res["found"] is True and res["needs_clarification"] is False
        assert res["marks_drawn"] == 1
        assert res["capture_performed"] is False
        assert res["localization_source"] == "uia"
        assert res["annotations"][0]["w"] == 92
        assert res["annotations"][0]["h"] == 20
        assert res["annotations"][0]["bbox"] == [136, 240, 228, 260]

    assert statistics.median(latencies_ms) < 50.0
    assert cap.capture_calls == []
    assert events[-1]["action"] == "show"
    assert all(len(v) == 0 for v in spies.values())


# ---------------------------------------------------------------------------
# 2. Oversized Container with NO Tight Inner Match -> 0 Marks & Clarification
#    (Plus RAM-only OCR refinement when inner OCR words ARE available)
# ---------------------------------------------------------------------------


def test_v106_oversized_uia_container_asks_clarification_or_refines_via_ram_ocr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=8210, title="Panel de Control", dpi_scale=1.0)

    # Only a giant 480x80 Pane container matches — NO tight inner UIA child
    oversized_controls = [
        {"name": "Resumen Mensual", "role": "Pane", "rect": {"x": 100, "y": 200, "w": 480, "h": 80}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(oversized_controls))
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "width": 1920, "height": 1080, "lines": [], "words": []})

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=False)
    guide = reg.get("guide_on_screen").handler

    # Case A: No tight UIA child & no OCR refinement -> 0 marks drawn, clear published, polite Spanish clarification!
    res = guide({"action": "show", "goal": "¿Dónde está Resumen Mensual?"})
    assert res["ok"] is True
    assert res["found"] is False
    assert res["uncertain"] is True
    assert res["needs_clarification"] is True
    assert res["marks_drawn"] == 0
    assert res["status"] == "uncertain"
    assert "oversized" in res["reason"]
    assert "no dibujé ninguna marca" in res["summary_es"].lower()
    assert "?" in res["summary_es"]
    assert events[-1] == {"action": "clear", "reason": "needs_clarification"}

    # Case B: Same oversized container, but RAM-only OCR finds exact word boxes inside that region -> tight uia+ocr hit!
    ocr_inside = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Resumen Mensual   Exportar   Borrar", "x": 116, "y": 230, "w": 440, "h": 22},
        ],
        "words": [
            {"text": "Resumen", "x": 116, "y": 230, "w": 58, "h": 20},
            {"text": "Mensual", "x": 178, "y": 230, "w": 56, "h": 20},
            {"text": "Exportar", "x": 300, "y": 230, "w": 64, "h": 20},
            {"text": "Borrar", "x": 420, "y": 230, "w": 48, "h": 20},
        ],
    }
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_inside)
    res_ref = guide({"action": "show", "goal": "¿Dónde está Resumen Mensual?"})
    assert res_ref["ok"] is True
    assert res_ref["found"] is True
    assert res_ref["needs_clarification"] is False
    assert res_ref["marks_drawn"] == 1
    assert res_ref["localization_source"] == "uia+ocr"
    ann = res_ref["annotations"][0]
    assert ann["bbox"] == [116, 230, 234, 250]
    assert ann["w"] == 118
    assert ann["h"] == 20
    assert ann["bbox"][2] < 300  # excludes "Exportar" and "Borrar"!

    # Strictly zero clicks & zero screenshots saved to disk
    assert all(len(v) == 0 for v in spies.values())
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 3. OCR Multi-Word Target Inside a Wider Line -> Tight Consecutive Word-Span Union
# ---------------------------------------------------------------------------


def test_v106_ocr_multi_word_target_uses_tight_word_span_excluding_neighbors() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        # One wide OCR line spanning 540px across neighboring menu items
        "lines": [
            {"text": "Inicio  Factura Electrónica  Reportes  Salir", "x": 100, "y": 60, "w": 540, "h": 24},
        ],
        "words": [
            {"text": "Inicio", "x": 100, "y": 62, "w": 44, "h": 20},
            {"text": "Factura", "x": 200, "y": 62, "w": 54, "h": 20},
            {"text": "Electrónica", "x": 258, "y": 61, "w": 76, "h": 21},
            {"text": "Reportes", "x": 410, "y": 62, "w": 66, "h": 20},
            {"text": "Salir", "x": 580, "y": 62, "w": 40, "h": 20},
        ],
    }
    res = _match_guidance_target_in_ocr(
        "Señala Factura Electrónica",
        ocr_boxes,
        1920,
        1080,
        dpi_scale=1.0,
    )
    assert res["matched"] is True
    assert res["needs_clarification"] is False
    ann = res["annotation"]
    # Exact union of "Factura" (200..254, 62..82) + "Electrónica" (258..334, 61..82) -> [200, 61, 334, 82]
    assert ann["bbox"] == [200, 61, 334, 82]
    assert ann["w"] == 134
    assert ann["h"] == 21
    assert ann["x"] == 267
    assert ann["y"] == 72
    # Must NOT include "Inicio" (100..144) or "Reportes" (410..476)
    assert ann["bbox"][0] >= 200
    assert ann["bbox"][2] <= 334

    # Wide line with extra neighbors and NO word boxes -> rejected as oversized/needs_clarification!
    ocr_wide_line_only = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Inicio  Factura Electrónica  Reportes  Salir", "x": 100, "y": 60, "w": 540, "h": 24},
        ],
        "words": [],
    }
    res_wide = _match_guidance_target_in_ocr("Señala Factura Electrónica", ocr_wide_line_only, 1920, 1080)
    assert res_wide["matched"] is False
    assert res_wide["needs_clarification"] is True


# ---------------------------------------------------------------------------
# 4. Tier 3 VLM Missing / Degenerate / Oversized Bounds -> 0 Marks & Clarification
#    (And valid tight bbox works cleanly without default inflation)
# ---------------------------------------------------------------------------


def test_v106_vlm_missing_degenerate_oversized_bounds_ask_clarification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=8310, title="Editor Gráfico", dpi_scale=1.0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

    vlm_payloads: list[dict[str, Any]] = [
        # 1) Missing w_norm / h_norm / bbox -> MUST NOT substitute giant 88x88/120x60 fallback!
        {
            "found": True,
            "confidence": 0.92,
            "annotations": [{"kind": "circle", "x_norm": 400, "y_norm": 300, "label": "Botón rojo", "confidence": 0.92}],
        },
        # 2) Degenerate zero/negative size -> 0 marks, needs_clarification
        {
            "found": True,
            "confidence": 0.94,
            "annotations": [
                {"kind": "circle", "x_norm": 400, "y_norm": 300, "w_norm": 0, "h_norm": -10, "label": "Botón rojo", "confidence": 0.94}
            ],
        },
        # 3) Oversized VLM bbox covering huge chunk of screen (w_norm=420 -> 806px) -> 0 marks, needs_clarification
        {
            "found": True,
            "confidence": 0.95,
            "annotations": [
                {"kind": "circle", "x_norm": 400, "y_norm": 300, "w_norm": 420, "h_norm": 180, "label": "Botón rojo", "confidence": 0.95}
            ],
        },
        # 4) Degenerate inverted bbox [500, 300, 480, 320] -> 0 marks, needs_clarification
        {
            "found": True,
            "confidence": 0.93,
            "annotations": [
                {"kind": "circle", "bbox": [500, 300, 480, 320], "label": "Botón rojo", "confidence": 0.93}
            ],
        },
        # 5) Valid tight bbox [400, 200, 448, 222] (92x24 on 1920x1080) -> tight exact mark!
        {
            "found": True,
            "confidence": 0.93,
            "annotations": [
                {"kind": "circle", "bbox": [400, 200, 448, 222], "label": "Botón rojo", "confidence": 0.93}
            ],
        },
    ]

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        body = vlm_payloads.pop(0)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"outputs": [{"type": "text", "text": json_dumps(body)}]},
        )

    json_dumps = json.dumps
    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler

    for case_idx in range(4):
        res = guide({"action": "show", "goal": "Señálame el botón rojo"})
        assert res["ok"] is True, f"case {case_idx}"
        assert res["found"] is False, f"case {case_idx}"
        assert res["uncertain"] is True, f"case {case_idx}"
        assert res["needs_clarification"] is True, f"case {case_idx}"
        assert res["marks_drawn"] == 0, f"case {case_idx}"
        assert res["status"] == "uncertain", f"case {case_idx}"
        assert "?" in res["summary_es"], f"case {case_idx}"
        assert events[-1] == {"action": "clear", "reason": "needs_clarification"}

    # Case 5: Valid tight bbox succeeds with exact dimensions
    res_ok = guide({"action": "show", "goal": "Señálame el botón rojo"})
    assert res_ok["ok"] is True and res_ok["found"] is True and res_ok["needs_clarification"] is False
    assert res_ok["marks_drawn"] == 1
    ann = res_ok["annotations"][0]
    assert ann["w"] == round(0.048 * 1920)
    assert ann["h"] == round(0.022 * 1080)
    assert len(ann["bbox"]) == 4
    assert events[-1]["action"] == "show"

    # Direct locate_guidance_targets check: multi-monitor offset (+1920) + tight bbox
    loc_right = locate_guidance_targets(
        b"",
        1920,
        1080,
        "Señálame el botón rojo",
        api_key="",
        offset_x=1920,
        offset_y=0,
        dpi_scale=1.25,
        override_result={
            "found": True,
            "confidence": 0.91,
            "annotations": [{"kind": "circle", "bbox": [100, 100, 148, 122], "label": "Botón rojo"}],
        },
    )
    assert loc_right["ok"] is True and loc_right["found"] is True
    assert loc_right["annotations"][0]["x"] >= 1920
    assert loc_right["annotations"][0]["w"] == round(0.048 * 1920)
    assert loc_right["annotations"][0]["h"] == round(0.022 * 1080)
    assert all(len(v) == 0 for v in spies.values())


# ---------------------------------------------------------------------------
# 5. Multi-Monitor & DPI Metadata + Small Icon Tightness + Guards + Orchestrator Pill
# ---------------------------------------------------------------------------


def test_v106_multimonitor_dpi_small_icon_pause_stop_and_orchestrator_clarification_pill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Preserve run_mission <= 95 lines constraint
    run_mission_lines = len(inspect.getsourcelines(MissionOrchestrator.run_mission)[0])
    assert run_mission_lines <= 95, f"run_mission grew to {run_mission_lines} lines (> 95)"

    spies = _patch_input_spies(monkeypatch)
    # Secondary left monitor (-1920..0) at 150% DPI with a tiny 18x18 icon control
    _patch_window_context(
        monkeypatch,
        hwnd=8410,
        title="Monitor Izquierdo 150%",
        rect={"x": -1860, "y": 40, "w": 1600, "h": 920},
        monitor_rect={"left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
        dpi_scale=1.5,
    )
    small_icon_controls = [
        {"name": "Campana", "role": "Button", "rect": {"x": -150, "y": 64, "w": 18, "h": 18}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(small_icon_controls))

    store = SQLiteMemoryStore(tmp_path / "memory.db")
    reg, bus, cap, router, _consent, guidance_events = _build_env(tmp_path, consent_active=False)
    pill_events: list[dict[str, Any]] = []
    bus.subscribe("agent.task_pill", lambda _t, p: pill_events.append(dict(p or {})))

    guide = reg.get("guide_on_screen").handler
    res_icon = guide({"action": "show", "goal": "¿Dónde está Campana?"})
    assert res_icon["ok"] is True and res_icon["found"] is True
    assert res_icon["dpi_scale"] == 1.5
    assert res_icon["monitor_bounds"] == {"left": -1920, "top": 0, "width": 1920, "height": 1080}
    ann = res_icon["annotations"][0]
    # Exact 18x18 physical bounds without artificial min-24/min-28 inflation!
    assert ann["w"] == 18 and ann["h"] == 18
    assert ann["x"] == -141 and ann["y"] == 73
    assert ann["bbox"] == [-150, 64, -132, 82]
    assert guidance_events[-1]["dpi_scale"] == 1.5
    assert guidance_events[-1]["monitor_bounds"]["left"] == -1920

    # Pause & STOP still block BEFORE any capture or UIA query
    trigger_visual_pause()
    r_pause = guide({"action": "show", "goal": "¿Dónde está Campana?"})
    assert r_pause["ok"] is False and r_pause["blocked"] is True and r_pause["status"] == "paused"
    assert r_pause["marks_drawn"] == 0 and r_pause["capture_performed"] is False
    clear_visual_pause()

    trigger_visual_safety_stop()
    r_stop = guide({"action": "show", "goal": "¿Dónde está Campana?"})
    assert r_stop["ok"] is False and r_stop["blocked"] is True and r_stop["status"] == "stopped"
    assert r_stop["marks_drawn"] == 0 and r_stop["capture_performed"] is False
    clear_visual_safety_stop()

    # Orchestrator surfaces clarification message and emits truthful `Pide aclaración` pill (NEVER success!)
    oversized_only = [
        {"name": "Estado Proyecto", "role": "Pane", "rect": {"x": -1900, "y": 80, "w": 620, "h": 140}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(oversized_only))
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

    policy = DeterministicPolicyEngine(sandbox=PathSandbox([tmp_path]), approvals=ApprovalManager(ttl_seconds=60))
    executor = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=MetricsRegistry(),
    )
    step = PlanStep(
        step_id="s1",
        title="Señalar Estado Proyecto",
        tool_name="guide_on_screen",
        arguments={"action": "show", "goal": "¿Dónde está Estado Proyecto?"},
    )
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.COPILOT),
        router=router,
        planner=_FixedPlanner(router, reg, [step]),
        executor=executor,
        event_bus=bus,
        store=store,
        task_persister=store.save_task,
    )
    task = orch.run_mission(UserRequest(text="¿Dónde está Estado Proyecto?", source="gui", mode=OperatingMode.COPILOT))
    assert task.status == TaskStatus.INTERRUPTED
    assert task.error and task.error.code == "NEEDS_CLARIFICATION"
    assert "no dibujé ninguna marca" in task.response_text.lower()
    assert "?" in task.response_text

    done_pill = [e for e in pill_events if e.get("phase") == "done"][-1]
    assert done_pill["status"] == "uncertain"
    assert done_pill["verified"] is False
    assert done_pill["ok"] is False
    assert done_pill["label"] == "Pide aclaración"

    # Direct formatter fallback when needs_clarification=True with empty summary_es
    formatted = _format_guide_on_screen_result({"ok": True, "found": False, "needs_clarification": True, "marks_drawn": 0})
    assert "no dibujé ninguna marca" in formatted.lower()
    assert "?" in formatted

    # Zero screenshots persisted in SQLite or disk, zero clicks
    conn = sqlite3.connect(tmp_path / "memory.db")
    try:
        rows = conn.execute("SELECT state_json FROM missions").fetchall()
    finally:
        conn.close()
    for (state_json,) in rows:
        assert "jpeg_bytes" not in state_json
        assert "/9j/" not in state_json
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.png")) == []
    assert all(len(v) == 0 for v in spies.values())
    assert len(cap.capture_calls) == 1  # only the oversized container OCR fallback capture; 0 for UIA/Pause/STOP
