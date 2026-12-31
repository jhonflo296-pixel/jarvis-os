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
from jarvis.core.orchestrator import MissionOrchestrator, _format_mission_results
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
    clear_visual_pause,
    clear_visual_safety_stop,
    locate_guidance_targets,
    register_visual_agent_tools,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)


def _make_sample_jpeg(size: tuple[int, int] = (1280, 720), rgb: tuple[int, int, int] = (24, 34, 48)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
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
        window_title: str = "Documento - Bloc de notas",
        monitor_left: int = 0,
        monitor_top: int = 0,
        width: int = 1920,
        height: int = 1080,
        excluded_visible: str | None = None,
        jpeg_bytes: bytes | None = None,
        blocked: bool = False,
        block_reason: str = "",
    ) -> None:
        self.screen_enabled = screen_enabled
        self.last_window_title = ""
        self.window_title = window_title
        self.monitor_left = monitor_left
        self.monitor_top = monitor_top
        self.width = width
        self.height = height
        self.excluded_visible = excluded_visible
        self.jpeg_bytes = jpeg_bytes if jpeg_bytes is not None else _make_sample_jpeg((640, 360))
        self.blocked = blocked
        self.block_reason = block_reason
        self.capture_calls: list[dict[str, Any]] = []

    def is_window_excluded(self, title: str) -> bool:
        low = str(title or "").lower()
        return any(tok in low for tok in ("keepass", "1password", "bitwarden", "incógnito", "incognito"))

    def _any_visible_excluded_window(self) -> str | None:
        return self.excluded_visible

    def list_monitors(self) -> list[dict[str, Any]]:
        return [
            {"index": 0, "left": -1920, "top": 0, "width": 3840, "height": 1080, "is_primary": False},
            {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
            {"index": 2, "left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
        ]

    def capture_screen(self, **kwargs: Any) -> dict[str, Any]:
        self.capture_calls.append(dict(kwargs))
        if self.blocked:
            return {
                "ok": False,
                "blocked": True,
                "reason": self.block_reason or "Ventana excluida por privacidad.",
            }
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


def _build_env(
    tmp_path: Path,
    *,
    capture: _SpyCaptureService | None = None,
    api_key: str = "test-v104-key",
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


def _patch_window_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 4242,
    title: str = "Documento - Bloc de notas",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.5,
) -> None:
    import jarvis.tools.windows_control as wc_mod

    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 100, "y": 80, "w": 1200, "h": 800}),
    )
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: dpi_scale)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: dict(monitor_rect or {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}),
    )


# ---------------------------------------------------------------------------
# 1. Tier 1 Warm UIA Fast-Path: Shapes, Multi-Monitor, DPI, Positional & Visual-Cue Guard
# ---------------------------------------------------------------------------


def test_tier1_warm_uia_fast_path_zero_capture_shapes_multimonitor_and_synonyms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=5510,
        title="Editor - Monitor Izquierdo",
        rect={"x": -1800, "y": 60, "w": 1400, "h": 900},
        monitor_rect={"left": -1920, "top": 0, "width": 1920, "height": 1080, "is_primary": False},
        dpi_scale=1.5,
    )
    # UIA controls on secondary left monitor (negative X physical coordinates!)
    uia_controls = [
        {"name": "Save", "role": "Button", "x_norm": 120, "y_norm": 90, "w_norm": 55, "h_norm": 34},
        {"name": "Archivo", "role": "MenuItem", "x_norm": 40, "y_norm": 45, "w_norm": 48, "h_norm": 28},
        {"name": "Enviar", "role": "Button", "x_norm": 880, "y_norm": 910, "w_norm": 64, "h_norm": 38},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path)
    guide = reg.get("guide_on_screen").handler

    # 1a. Spanish query "guardar" matches English UIA "Save" via ES<->EN synonym, default circle, < 25ms, 0 capture
    res_circle = guide({"action": "show", "goal": "¿Dónde está el botón de guardar?"})
    assert res_circle["ok"] is True
    assert res_circle["found"] is True
    assert res_circle["uncertain"] is False
    assert res_circle["status"] == "shown"
    assert res_circle["marks_drawn"] == 1
    assert res_circle["capture_performed"] is False
    assert res_circle["localization_source"] == "uia"
    assert res_circle["confidence"] >= 0.85
    assert cap.capture_calls == []
    assert res_circle["timing_ms"]["capture_ms"] == 0.0
    assert res_circle["timing_ms"]["vlm_ms"] == 0.0
    assert res_circle["timing_ms"]["mark_ms"] < 15.0
    assert res_circle["timing_ms"]["total_ms"] < 50.0
    assert res_circle["anchor_hwnd"] == 5510
    assert res_circle["anchor_title"] == "Editor - Monitor Izquierdo"
    assert res_circle["dpi_scale"] == 1.5
    assert res_circle["monitor_bounds"]["left"] == -1920

    ann = res_circle["annotations"][0]
    assert ann["shape"] == "circle" and ann["kind"] == "circle"
    assert ann["x"] < 0  # physical coordinate on left monitor (-1920 + 0.12*1920 = -1690)
    assert ann["w"] > 0 and ann["h"] > 0
    assert ann["localization_source"] == "uia"

    ev = events[-1]
    assert ev["action"] == "show"
    assert ev["anchor_hwnd"] == 5510
    assert ev["anchor_rect"] == {"x": -1800, "y": 60, "w": 1400, "h": 900}
    assert ev["monitor_bounds"]["left"] == -1920
    assert ev["dpi_scale"] == 1.5
    assert "timing_ms" in ev

    # 1b. Arrow shape from preferred_shape / goal
    res_arrow = guide({"action": "show", "goal": "Muéstrame con una flecha el botón de enviar", "preferred_shape": "arrow"})
    assert res_arrow["ok"] is True and res_arrow["found"] is True and res_arrow["capture_performed"] is False
    assert res_arrow["annotations"][0]["shape"] == "arrow"
    assert res_arrow["annotations"][0]["label"] == "Enviar"

    # 1c. Label shape on menu item
    res_label = guide({"action": "show", "goal": "Pon una etiqueta en el menú Archivo", "preferred_shape": "label"})
    assert res_label["ok"] is True and res_label["found"] is True and res_label["capture_performed"] is False
    assert res_label["annotations"][0]["shape"] == "label"
    assert res_label["annotations"][0]["label"] == "Archivo"

    # Strictly zero clicks / mutations
    assert all(len(v) == 0 for v in spies.values())


def test_tier1_uia_positional_disambiguation_ambiguous_tie_and_visual_cue_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=6100, title="Panel de Control")
    # Two identical "Guardar" buttons at top vs bottom
    uia_controls = [
        {"name": "Guardar", "role": "Button", "x_norm": 180, "y_norm": 90, "w_norm": 60, "h_norm": 36},
        {"name": "Guardar", "role": "Button", "x_norm": 820, "y_norm": 890, "w_norm": 60, "h_norm": 36},
        {"name": "Cancelar", "role": "Button", "x_norm": 700, "y_norm": 890, "w_norm": 60, "h_norm": 36},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=False)
    guide = reg.get("guide_on_screen").handler

    # 1) Positional hint ("arriba") cleanly disambiguates the top Guardar button in Tier 1 UIA!
    res_top = guide({"action": "show", "goal": "Señala el botón Guardar de arriba"})
    assert res_top["ok"] is True and res_top["found"] is True
    assert res_top["localization_source"] == "uia"
    assert res_top["annotations"][0]["y_norm"] == 90

    # 2) Without positional hint, two identical "Guardar" buttons are ambiguous -> 0 marks drawn!
    res_tie = guide({"action": "show", "goal": "Señala el botón Guardar"})
    assert res_tie["ok"] is True
    assert res_tie["found"] is False
    assert res_tie["uncertain"] is True
    assert res_tie["marks_drawn"] == 0
    assert events[-1]["action"] == "clear"

    # 3) Visual-only color cue ("el botón rojo") MUST NOT guess via UIA when consent is OFF!
    res_color_no_consent = guide({"action": "show", "goal": "Señálame el botón rojo"})
    assert res_color_no_consent["ok"] is True
    assert res_color_no_consent["found"] is False
    assert res_color_no_consent["uncertain"] is True
    assert res_color_no_consent["marks_drawn"] == 0
    assert "Pantalla IA sin consentimiento activo" in res_color_no_consent["summary_es"]
    assert "GEMINI_API_KEY" not in res_color_no_consent["summary_es"]
    assert events[-1]["action"] == "clear"


# ---------------------------------------------------------------------------
# 2. Tier 2 Fast Local OCR-Box Fallback (in-RAM only, zero disk writes)
# ---------------------------------------------------------------------------


def test_tier2_local_ocr_box_fallback_and_ambiguity_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=7001,
        title="Dashboard Web - Chrome",
        rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
    )
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])

    ocr_payload = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Configuración", "x": 1620, "y": 42, "w": 130, "h": 34},
            {"text": "Duplicado", "x": 120, "y": 200, "w": 100, "h": 30},
            {"text": "Duplicado", "x": 1400, "y": 720, "w": 100, "h": 30},
        ],
        "words": [],
    }
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_payload)

    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path, consent_active=False)
    guide = reg.get("guide_on_screen").handler

    # Unambiguous OCR match -> draws mark without VLM!
    res = guide({"action": "show", "goal": "¿Dónde está Configuración?", "preferred_shape": "arrow"})
    assert res["ok"] is True and res["found"] is True and res["uncertain"] is False
    assert res["localization_source"] == "ocr"
    assert res["capture_performed"] is True
    assert res["timing_ms"]["vlm_ms"] == 0.0
    assert res["marks_drawn"] == 1
    ann = res["annotations"][0]
    assert ann["shape"] == "arrow"
    assert 1620 <= ann["x"] <= 1760
    assert 40 <= ann["y"] <= 80
    assert len(cap.capture_calls) == 1
    assert events[-1]["action"] == "show"

    # Ambiguous OCR tie ("Duplicado" in two corners) -> 0 marks drawn!
    res_amb = guide({"action": "show", "goal": "Señala Duplicado"})
    assert res_amb["ok"] is True and res_amb["found"] is False and res_amb["uncertain"] is True
    assert res_amb["marks_drawn"] == 0
    assert events[-1]["action"] == "clear"

    # Zero clicks and zero image files written to disk
    assert all(len(v) == 0 for v in spies.values())
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 3. Tier 3 Multimodal VLM: High-Certainty vs Low-Confidence / Absent / Out-of-Bounds / Consent
# ---------------------------------------------------------------------------


def test_tier3_vlm_high_certainty_thinking_low_and_strict_uncertainty_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=8001, title="App Gráfica")
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

    captured_requests: list[dict[str, Any]] = []
    vlm_responses: list[dict[str, Any]] = [
        # 1) High-certainty hit via standard Interactions `outputs` (with thought block skipped)
        {
            "outputs": [
                {"type": "thought", "text": "El botón rojo está arriba a la derecha."},
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "found": True,
                            "ambiguous": False,
                            "confidence": 0.91,
                            "summary_es": "Señalé el botón rojo Detener arriba a la derecha.",
                            "annotations": [
                                {
                                    "kind": "circle",
                                    "x_norm": 860,
                                    "y_norm": 80,
                                    "w_norm": 70,
                                    "h_norm": 40,
                                    "label": "Botón rojo",
                                    "confidence": 0.91,
                                }
                            ],
                        }
                    ),
                },
            ]
        },
        # 2) Low confidence (0.45 < 0.72) -> MUST draw 0 marks!
        {
            "outputs": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "found": True,
                            "confidence": 0.45,
                            "summary_es": "Tal vez está por aquí.",
                            "annotations": [
                                {"kind": "circle", "x_norm": 500, "y_norm": 500, "label": "Quizás", "confidence": 0.45}
                            ],
                        }
                    ),
                }
            ]
        },
        # 3) Explicit found=false (absent control) -> MUST draw 0 marks!
        {
            "outputs": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "found": False,
                            "confidence": 0.0,
                            "summary_es": "No encontré «Imprimir 3D» en la pantalla actual, así que no marqué ningún elemento.",
                            "annotations": [],
                        }
                    ),
                }
            ]
        },
        # 4) Out-of-bounds / degenerate coordinates -> MUST reject and draw 0 marks!
        {
            "outputs": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "found": True,
                            "confidence": 0.95,
                            "annotations": [
                                {"kind": "circle", "x_norm": 1450, "y_norm": -120, "w_norm": 0, "h_norm": 40, "label": "Roto"}
                            ],
                        }
                    ),
                }
            ]
        },
    ]

    def _fake_post(url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_requests.append({"url": url, "json": json})
        payload = vlm_responses.pop(0)
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler

    # Case 1: High certainty visual-only query -> VLM succeeds with thinking_level="low"
    r1 = guide({"action": "show", "goal": "Señálame el botón rojo"})
    assert r1["ok"] is True and r1["found"] is True and r1["marks_drawn"] == 1
    assert r1["localization_source"] == "vlm"
    assert r1["confidence"] == 0.91
    assert captured_requests[0]["json"]["generation_config"] == {"thinking_level": "low"}
    assert captured_requests[0]["json"]["store"] is False
    assert events[-1]["action"] == "show"

    # Case 2: Low confidence -> 0 marks drawn + clear published
    r2 = guide({"action": "show", "goal": "Señálame el icono amarillo"})
    assert r2["ok"] is True and r2["found"] is False and r2["uncertain"] is True and r2["marks_drawn"] == 0
    assert events[-1]["action"] == "clear"

    # Case 3: Absent element -> 0 marks drawn + honest Spanish message
    r3 = guide({"action": "show", "goal": "¿Dónde está Imprimir 3D?"})
    assert r3["ok"] is True and r3["found"] is False and r3["uncertain"] is True and r3["marks_drawn"] == 0
    assert "no marqué" in r3["summary_es"].lower()
    assert events[-1]["action"] == "clear"

    # Case 4: Out-of-bounds / degenerate VLM coords -> rejected, 0 marks drawn
    r4 = guide({"action": "show", "goal": "Señala el botón morado"})
    assert r4["ok"] is True and r4["found"] is False and r4["uncertain"] is True and r4["marks_drawn"] == 0
    assert events[-1]["action"] == "clear"

    # Verify direct locate_guidance_targets cloud_block_reason message never misleads about API key
    r_block = locate_guidance_targets(
        b"fake",
        1920,
        1080,
        "Señala el botón rojo",
        api_key="",
        cloud_block_reason="screen_consent_inactive",
    )
    assert r_block["ok"] is False
    assert "Pantalla IA sin consentimiento activo" in r_block["summary_es"]
    assert "GEMINI_API_KEY" not in r_block["summary_es"]

    assert all(len(v) == 0 for v in spies.values())


# ---------------------------------------------------------------------------
# 4. Strict STOP, Pause, Screen Permission, screen_enabled & Privacy Guards
# ---------------------------------------------------------------------------


def test_strict_pre_capture_guards_stop_pause_permission_disabled_and_keepass_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_input_spies(monkeypatch)
    uia_calls: list[int] = []
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: uia_calls.append(1) or [])
    _patch_window_context(monkeypatch, hwnd=9001, title="Bloc de notas")

    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("screen", True)
    tok = CancellationToken()
    reg, _bus, cap, _router, consent, events = _build_env(
        tmp_path,
        permissions=perms,
        cancel_token=tok,
        consent_active=False,
    )
    guide = reg.get("guide_on_screen").handler

    # 1) STOP active -> abort BEFORE any capture or UIA query; clear still works!
    trigger_visual_safety_stop()
    r_stop = guide({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_stop["ok"] is False and r_stop["blocked"] is True and r_stop["status"] == "stopped"
    assert r_stop["marks_drawn"] == 0 and r_stop["capture_performed"] is False
    assert cap.capture_calls == [] and uia_calls == []
    assert consent.is_active() is False

    r_clear_stopped = guide({"action": "clear"})
    assert r_clear_stopped["ok"] is True and r_clear_stopped["status"] == "cleared"
    assert r_clear_stopped["capture_performed"] is False
    assert events[-1]["action"] == "clear"
    clear_visual_safety_stop()

    # 2) Cancel token cancelled -> stopped
    tok.cancel()
    r_tok = guide({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_tok["ok"] is False and r_tok["blocked"] is True and r_tok["status"] == "stopped"
    assert cap.capture_calls == [] and uia_calls == []

    # Fresh token for remaining checks
    reg2, _bus2, cap2, _router2, consent2, events2 = _build_env(tmp_path, permissions=perms, consent_active=False)
    guide2 = reg2.get("guide_on_screen").handler

    # 3) Pause active -> abort BEFORE capture/UIA; clear still works!
    trigger_visual_pause()
    r_pause = guide2({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_pause["ok"] is False and r_pause["blocked"] is True and r_pause["status"] == "paused"
    assert r_pause["marks_drawn"] == 0 and r_pause["capture_performed"] is False
    assert cap2.capture_calls == [] and uia_calls == []
    r_clear_paused = guide2({"action": "clear"})
    assert r_clear_paused["ok"] is True and r_clear_paused["status"] == "cleared"
    assert events2[-1]["action"] == "clear"
    clear_visual_pause()

    # 4) Screen permission disabled
    perms.set_resource_permission("screen", False)
    r_perm = guide2({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_perm["ok"] is False and r_perm["blocked"] is True and r_perm["status"] == "screen_disabled"
    assert r_perm["permission_denied"] is True and r_perm["capture_performed"] is False
    assert cap2.capture_calls == [] and uia_calls == []
    perms.set_resource_permission("screen", True)

    # 5) capture.screen_enabled == False -> NEVER reactivates capture or consent!
    cap2.screen_enabled = False
    r_dis = guide2({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_dis["ok"] is False and r_dis["blocked"] is True and r_dis["status"] == "screen_disabled"
    assert r_dis["marks_drawn"] == 0 and r_dis["capture_performed"] is False
    assert cap2.screen_enabled is False
    assert consent2.is_active() is False
    assert cap2.capture_calls == [] and uia_calls == []
    cap2.screen_enabled = True

    # 6) KeePass excluded window visible -> privacy_blocked BEFORE capture/UIA!
    cap2.excluded_visible = "KeePassXC - Passwords.kdbx"
    r_priv = guide2({"action": "show", "goal": "¿Dónde está Guardar?"})
    assert r_priv["ok"] is False and r_priv["blocked"] is True and r_priv["status"] == "privacy_blocked"
    assert r_priv["marks_drawn"] == 0 and r_priv["capture_performed"] is False
    assert cap2.capture_calls == [] and uia_calls == []


# ---------------------------------------------------------------------------
# 5. Orchestrator Grounded Responses + Zero SQLite/Disk Screenshot Persistence
# ---------------------------------------------------------------------------


def test_orchestrator_grounded_guidance_responses_and_zero_screenshot_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Enforce run_mission <= 95 lines constraint
    run_mission_lines = len(inspect.getsourcelines(MissionOrchestrator.run_mission)[0])
    assert run_mission_lines <= 95, f"run_mission grew to {run_mission_lines} lines (> 95)"

    _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=7777, title="Informe.txt - Bloc de notas")
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [{"name": "Guardar", "role": "Button", "x_norm": 120, "y_norm": 70, "w_norm": 60, "h_norm": 36}],
    )

    store = SQLiteMemoryStore(tmp_path / "memory.db")
    reg, bus, cap, router, consent, _events = _build_env(tmp_path, consent_active=False)
    sb = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(sandbox=sb, approvals=approvals)
    executor = SafeToolExecutor(
        registry=reg,
        policy=policy,
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=MetricsRegistry(),
    )

    def _run_with_step(goal: str, args: dict[str, Any]) -> Any:
        step = PlanStep(step_id="s1", title="Guía visual", tool_name="guide_on_screen", arguments=args)
        orch = MissionOrchestrator(
            session=SessionState(mode=OperatingMode.COPILOT),
            router=router,
            planner=_FixedPlanner(router, reg, [step]),
            executor=executor,
            event_bus=bus,
            store=store,
            task_persister=store.save_task,
        )
        return orch.run_mission(UserRequest(text=goal, source="gui", mode=OperatingMode.COPILOT))

    # 1) Located with arrow -> grounded reply mentions element, window, shape, and how to clear
    t_found = _run_with_step(
        "Señálame con una flecha el botón Guardar",
        {"action": "show", "goal": "Señálame con una flecha el botón Guardar", "preferred_shape": "arrow"},
    )
    assert t_found.status == TaskStatus.SUCCEEDED
    assert "Guardar" in t_found.response_text
    assert "Informe.txt - Bloc de notas" in t_found.response_text
    assert "una flecha" in t_found.response_text.lower()
    assert "quita las marcas" in t_found.response_text.lower()

    # 2) Uncertain / missing element -> honest reply, 0 marks drawn
    t_missing = _run_with_step(
        "¿Dónde está Exportar a Holo?",
        {"action": "show", "goal": "¿Dónde está Exportar a Holo?"},
    )
    assert t_missing.status == TaskStatus.INTERRUPTED
    assert t_missing.error and t_missing.error.code == "NEEDS_CLARIFICATION"
    assert "no marqué" in t_missing.response_text.lower() or "certeza" in t_missing.response_text.lower()

    # 3) Clear marks -> exact crisp Spanish confirmation
    t_clear = _run_with_step("Quita las marcas", {"action": "clear"})
    assert t_clear.status == TaskStatus.SUCCEEDED
    assert t_clear.response_text == "Listo, quité las marcas de la pantalla."
    assert _format_mission_results(t_clear) == "Listo, quité las marcas de la pantalla."

    # 4) Blocked by STOP -> TaskStatus.CANCELLED (NEVER SUCCEEDED!)
    trigger_visual_safety_stop()
    try:
        t_stop = _run_with_step("¿Dónde está Guardar?", {"action": "show", "goal": "¿Dónde está Guardar?"})
        assert t_stop.status == TaskStatus.CANCELLED
        assert "stop" in t_stop.response_text.lower() or "detenido" in t_stop.response_text.lower()
    finally:
        clear_visual_safety_stop()

    # 5) Blocked by screen_disabled -> TaskStatus.FAILED (NEVER SUCCEEDED, never reactivates screen!)
    cap.screen_enabled = False
    t_dis = _run_with_step("¿Dónde está Guardar?", {"action": "show", "goal": "¿Dónde está Guardar?"})
    assert t_dis.status == TaskStatus.FAILED
    assert cap.screen_enabled is False
    assert consent.is_active() is False

    # 6) Verify ZERO screenshot bytes/base64 persisted in SQLite `missions` or on disk
    conn = sqlite3.connect(tmp_path / "memory.db")
    try:
        rows = conn.execute("SELECT state_json FROM missions").fetchall()
    finally:
        conn.close()
    assert len(rows) >= 5
    for (state_json,) in rows:
        assert "jpeg_bytes" not in state_json
        assert "/9j/" not in state_json  # JPEG base64 magic header must never appear in SQLite
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 6. BEFORE vs AFTER Request-to-Mark Latency Benchmark (Tier 1 UIA vs Simulated VLM Baseline)
# ---------------------------------------------------------------------------


def test_benchmark_before_vlm_vs_after_tier1_warm_uia_request_to_mark_latency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9999, title="Editor Benchmark")
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [
            {"name": "Guardar", "role": "Button", "x_norm": 120, "y_norm": 80, "w_norm": 60, "h_norm": 36},
            {"name": "Configuración", "role": "Button", "x_norm": 920, "y_norm": 80, "w_norm": 80, "h_norm": 36},
        ],
    )

    sample_jpeg = _make_sample_jpeg((1920, 1080))
    cap = _SpyCaptureService(jpeg_bytes=sample_jpeg)
    reg, _bus, _cap, _router, _consent, _events = _build_env(tmp_path, capture=cap, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler

    # AFTER (v104 Tier 1 Warm UIA fast-path): 20 real measured runs (local, zero capture, zero VLM)
    after_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        out = guide({"action": "show", "goal": "¿Dónde está el botón de guardar?"})
        dt = (time.perf_counter() - t0) * 1000.0
        assert out["ok"] is True and out["found"] is True and out["localization_source"] == "uia"
        assert out["capture_performed"] is False
        after_ms.append(dt)

    # BEFORE baseline (pre-v104 VLM-first path: full JPEG encode/downscale + simulated 80ms cloud RTT)
    simulated_rtt_s = 0.080

    def _sim_vlm_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        time.sleep(simulated_rtt_s)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "outputs": [
                    {
                        "type": "text",
                        "text": '{"found": true, "confidence": 0.90, "annotations": [{"kind": "circle", "x_norm": 120, "y_norm": 80, "w_norm": 60, "h_norm": 36, "label": "Guardar", "confidence": 0.90}]}',
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _sim_vlm_post)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: {"ok": True, "lines": [], "words": []})

    before_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        out_vlm = guide({"action": "show", "goal": "Señálame el botón rojo"})
        dt = (time.perf_counter() - t0) * 1000.0
        assert out_vlm["ok"] is True and out_vlm["found"] is True and out_vlm["localization_source"] == "vlm"
        before_ms.append(dt)

    after_p50 = statistics.median(after_ms)
    before_p50 = statistics.median(before_ms)
    assert after_p50 < 25.0, f"Tier 1 UIA fast-path median {after_p50:.2f}ms exceeded 25ms budget"
    assert before_p50 > after_p50 * 5.0, f"Expected substantial speedup: before={before_p50:.2f}ms, after={after_p50:.2f}ms"
