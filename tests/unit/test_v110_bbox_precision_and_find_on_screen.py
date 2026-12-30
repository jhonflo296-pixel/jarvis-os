from __future__ import annotations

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
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus, CancellationToken
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _match_guidance_target_in_ocr,
    _match_guidance_target_in_uia,
    _normalize_uia_controls_for_guidance,
    _parse_guidance_goal_hints,
    _score_guidance_text_match,
    clear_visual_pause,
    clear_visual_safety_stop,
    locate_guidance_targets,
    register_visual_agent_tools,
    trigger_visual_pause,
    trigger_visual_safety_stop,
)
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget


def _make_sample_jpeg(size: tuple[int, int] = (640, 360), rgb: tuple[int, int, int] = (24, 34, 48)) -> bytes:
    img = Image.new("RGB", size, color=rgb)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


class _SpyCaptureService:
    def __init__(
        self,
        *,
        screen_enabled: bool = True,
        window_title: str = "Facebook - Google Chrome",
        monitor_left: int = 0,
        monitor_top: int = 0,
        width: int = 1920,
        height: int = 1080,
        excluded_visible: str | None = None,
        jpeg_bytes: bytes | None = None,
    ) -> None:
        self.screen_enabled = screen_enabled
        self.last_window_title = ""
        self.window_title = window_title
        self.monitor_left = monitor_left
        self.monitor_top = monitor_top
        self.width = width
        self.height = height
        self.excluded_visible = excluded_visible
        self.jpeg_bytes = jpeg_bytes if jpeg_bytes is not None else _make_sample_jpeg()
        self.capture_calls: list[dict[str, Any]] = []

    def is_window_excluded(self, title: str) -> bool:
        low = str(title or "").lower()
        return any(tok in low for tok in ("keepass", "1password", "bitwarden", "incógnito", "incognito"))

    def _any_visible_excluded_window(self) -> str | None:
        return self.excluded_visible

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


class _MockScreen:
    def __init__(self, geo: QRect, dpr: float, virtual_geo: QRect | None = None) -> None:
        self._geo = geo
        self._dpr = dpr
        self._vgeo = virtual_geo or geo

    def geometry(self) -> QRect:
        return self._geo

    def virtualGeometry(self) -> QRect:  # noqa: N802 - Qt API
        return self._vgeo

    def devicePixelRatio(self) -> float:  # noqa: N802 - Qt API
        return self._dpr


def _patch_input_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    spies: dict[str, list[Any]] = {"click": [], "type": [], "hotkey": [], "wheel": [], "move": [], "drag": []}
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda *a, **kw: spies["click"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda *a, **kw: spies["type"].append((a, kw)) or 0)
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda *a, **kw: spies["hotkey"].append((a, kw)) or True)
    monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *a, **kw: spies["wheel"].append((a, kw)) or {"ok": True})
    monkeypatch.setattr(vis_mod, "smooth_move_cursor", lambda *a, **kw: spies["move"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(vis_mod, "perform_drag_drop", lambda *a, **kw: spies["drag"].append((a, kw)) or (0, 0))
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)
    return spies


def _patch_window_context(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 9501,
    title: str = "Facebook - Google Chrome",
    rect: dict[str, int] | None = None,
    monitor_rect: dict[str, int] | None = None,
    dpi_scale: float = 1.0,
) -> None:
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: hwnd)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: title)
    monkeypatch.setattr(
        vis_mod,
        "_get_window_rect_for_hwnd",
        lambda _h: dict(rect or {"x": 0, "y": 0, "w": 1920, "h": 1080}),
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
    api_key: str = "test-v110-key",
    consent_active: bool = True,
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


def _assert_zero_saved_screenshots(root: Path) -> None:
    for ext in ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp"):
        assert list(root.rglob(ext)) == []
    db = root / "memory.db"
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            for (s,) in conn.execute("SELECT state_json FROM missions").fetchall():
                assert "/9j/" not in s
                assert "jpeg_bytes" not in s
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 1. Tier 3 VLM Drift -> Exact Snap to OCR Word-Span / UIA Leaf (Never Neighbor!)
# ---------------------------------------------------------------------------


def test_v110_vlm_drift_snaps_tightly_to_exact_ocr_word_span_and_uia_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9510, title="Facebook - Google Chrome", dpi_scale=1.0)

    # Dense Facebook-like sidebar where "Grupos" sits at x=64..122, y=280..300
    # and neighbor "Videos" sits right below it at x=64..118, y=336..356.
    ocr_sidebar = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Inicio", "x": 64, "y": 224, "w": 46, "h": 20},
            {"text": "Grupos", "x": 64, "y": 280, "w": 58, "h": 20},
            {"text": "Videos", "x": 64, "y": 336, "w": 54, "h": 20},
            {"text": "Marketplace", "x": 64, "y": 392, "w": 92, "h": 20},
        ],
        "words": [
            {"text": "Inicio", "x": 64, "y": 224, "w": 46, "h": 20},
            {"text": "Grupos", "x": 64, "y": 280, "w": 58, "h": 20},
            {"text": "Videos", "x": 64, "y": 336, "w": 54, "h": 20},
            {"text": "Marketplace", "x": 64, "y": 392, "w": 92, "h": 20},
        ],
    }

    # VLM drifted onto adjacent "Videos" (~y_norm=320 -> py=346, x_norm=50 -> px=96) with loose box
    monkeypatch.setattr(
        vis_mod._VISION_HTTP,
        "post",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "outputs": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "found": True,
                                "confidence": 0.91,
                                "annotations": [
                                    {
                                        "kind": "circle",
                                        "x_norm": 52,
                                        "y_norm": 320,
                                        "w_norm": 95,
                                        "h_norm": 42,
                                        "label": "Grupos",
                                        "confidence": 0.91,
                                    }
                                ],
                            }
                        ),
                    }
                ]
            },
        ),
    )

    loc = locate_guidance_targets(
        _make_sample_jpeg(),
        1920,
        1080,
        "Enciérrame Grupos",
        api_key="test-key",
        ocr_boxes=ocr_sidebar,
        dpi_scale=1.0,
    )
    assert loc["ok"] is True
    assert loc["found"] is True
    assert loc["needs_clarification"] is False
    ann = loc["annotations"][0]
    assert ann["grounded_by"] == "ocr"
    assert ann["localization_source"] == "vlm+ocr"
    # Snapped tightly onto exact OCR word "Grupos" [64, 280, 122, 300] — NEVER onto "Videos" (y=336..356)!
    assert ann["bbox"] == [64, 280, 122, 300]
    assert ann["w"] == 58
    assert ann["h"] == 20
    assert ann["x"] == 93
    assert ann["y"] == 290
    assert ann["bbox"][3] < 336

    # Also verify VLM drift with UIA: an unrelated UIA button ("Videos") sits dead-on VLM's drifted center,
    # while the real "Grupos" UIA leaf sits nearby -> snaps to "Grupos" (NEVER blind direct-snap to "Videos"!).
    uia_controls = [
        {"name": "Videos", "role": "Hyperlink", "rect": {"x": 64, "y": 336, "w": 54, "h": 20}},
        {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 64, "y": 280, "w": 58, "h": 20}},
    ]
    loc_uia = locate_guidance_targets(
        _make_sample_jpeg(),
        1920,
        1080,
        "Grupos",
        api_key="test-key",
        uia_controls=uia_controls,
        ocr_boxes={"ok": True, "width": 1920, "height": 1080, "lines": [], "words": []},
        dpi_scale=1.0,
    )
    assert loc_uia["ok"] is True and loc_uia["found"] is True
    ann_u = loc_uia["annotations"][0]
    assert ann_u["grounded_by"] == "uia"
    assert ann_u["localization_source"] == "vlm+uia"
    assert ann_u["label"] == "Grupos"
    assert ann_u["bbox"] == [64, 280, 122, 300]

    assert all(len(v) == 0 for v in spies.values())
    _assert_zero_saved_screenshots(tmp_path)


# ---------------------------------------------------------------------------
# 2. Tier 3 VLM Pointing at Wrong Readable Element -> REJECTED (0 Marks!)
# ---------------------------------------------------------------------------


def test_v110_vlm_pointing_at_different_readable_label_is_rejected_zero_marks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9520, title="Facebook - Google Chrome", dpi_scale=1.0)

    # Screen shows ONLY "Inicio", "Videos", "Marketplace" — NO "Grupos"!
    ocr_no_grupos = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Inicio", "x": 64, "y": 224, "w": 46, "h": 20},
            {"text": "Videos", "x": 64, "y": 336, "w": 54, "h": 20},
            {"text": "Marketplace", "x": 64, "y": 392, "w": 92, "h": 20},
        ],
        "words": [
            {"text": "Inicio", "x": 64, "y": 224, "w": 46, "h": 20},
            {"text": "Videos", "x": 64, "y": 336, "w": 54, "h": 20},
            {"text": "Marketplace", "x": 64, "y": 392, "w": 92, "h": 20},
        ],
    }

    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_no_grupos)

    # VLM wrongly hallucinates high-confidence circle right over "Videos" (x=64..118, y=336..356 -> cx=91, cy=346)
    monkeypatch.setattr(
        vis_mod._VISION_HTTP,
        "post",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "outputs": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "found": True,
                                "confidence": 0.94,
                                "annotations": [
                                    {
                                        "kind": "circle",
                                        "x_norm": 47,
                                        "y_norm": 320,
                                        "w_norm": 40,
                                        "h_norm": 24,
                                        "label": "Grupos",
                                        "confidence": 0.94,
                                    }
                                ],
                            }
                        ),
                    }
                ]
            },
        ),
    )

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler

    # Full live-style dual-arg call: {"query": "Grupos", "goal": "Grupos"}
    res = guide({"query": "Grupos", "goal": "Grupos"})
    assert res["ok"] is True
    assert res["found"] is False
    assert res["uncertain"] is True
    assert res["needs_clarification"] is True
    assert res["marks_drawn"] == 0
    assert res["annotations"] == []
    assert res["reason"] == "wrong_element_mismatch"
    assert "no dibujé ninguna marca" in res["summary_es"].lower()
    assert "?" in res["summary_es"]
    assert events[-1] == {"action": "clear", "reason": "needs_clarification"}

    # Also verify rejection when mismatch is detected via visible UIA leaf control (with empty OCR)
    uia_only_videos = [
        {"name": "Videos", "role": "Button", "rect": {"x": 64, "y": 336, "w": 64, "h": 24}},
    ]
    loc_uia_reject = locate_guidance_targets(
        _make_sample_jpeg(),
        1920,
        1080,
        "Grupos",
        api_key="test-key",
        uia_controls=uia_only_videos,
        ocr_boxes={"ok": True, "width": 1920, "height": 1080, "lines": [], "words": []},
    )
    assert loc_uia_reject["ok"] is True
    assert loc_uia_reject["found"] is False
    assert loc_uia_reject["needs_clarification"] is True
    assert loc_uia_reject["annotations"] == []
    assert loc_uia_reject["reason"] == "wrong_element_mismatch"

    assert all(len(v) == 0 for v in spies.values())
    _assert_zero_saved_screenshots(tmp_path)


# ---------------------------------------------------------------------------
# 3. Pure Visual Targets ("botón rojo", "foto de perfil", "icono de lupa", "flecha azul")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("goal_text", "bbox_norm", "expected_label"),
    [
        ("Señálame el botón rojo", [410, 220, 458, 246], "Botón rojo"),
        ("Encierra mi foto de perfil", [920, 30, 954, 72], "Foto de perfil"),
        ("¿Dónde está el icono de lupa?", [610, 45, 636, 75], "Icono de lupa"),
        ("Señala la flecha azul", [120, 500, 148, 532], "Flecha azul"),
    ],
)
def test_v110_pure_visual_targets_still_work_via_vlm_with_tight_bounds(
    goal_text: str,
    bbox_norm: list[int],
    expected_label: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9530, title="YouTube - Google Chrome", dpi_scale=1.0)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    # Unrelated readable text elsewhere on screen (and even adjacent search placeholder)
    ocr_page = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Buscar", "x": 1150, "y": 46, "w": 84, "h": 22},
            {"text": "Suscripciones", "x": 40, "y": 280, "w": 110, "h": 20},
        ],
        "words": [
            {"text": "Buscar", "x": 1150, "y": 46, "w": 84, "h": 22},
            {"text": "Suscripciones", "x": 40, "y": 280, "w": 110, "h": 20},
        ],
    }
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_page)
    monkeypatch.setattr(
        vis_mod._VISION_HTTP,
        "post",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "outputs": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "found": True,
                                "confidence": 0.92,
                                "annotations": [
                                    {
                                        "kind": "circle",
                                        "bbox": bbox_norm,
                                        "label": expected_label,
                                        "confidence": 0.92,
                                    }
                                ],
                            }
                        ),
                    }
                ]
            },
        ),
    )

    reg, _bus, _cap, _router, _consent, events = _build_env(tmp_path, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler
    res = guide({"action": "show", "goal": goal_text})
    assert res["ok"] is True
    assert res["found"] is True
    assert res["needs_clarification"] is False
    assert res["marks_drawn"] == 1
    assert res["localization_source"] == "vlm"
    assert events[-1]["action"] == "show"
    assert all(len(v) == 0 for v in spies.values())


# ---------------------------------------------------------------------------
# 4. Tier 1 UIA Precision: Visibility, Offscreen, Active Window, Token Coverage, Ambiguity
# ---------------------------------------------------------------------------


def test_v110_tier1_uia_filters_invalid_rects_tightens_tokens_and_rejects_ambiguous_ties(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    active_win = {"x": 100, "y": 80, "w": 1000, "h": 720}  # x: 100..1100, y: 80..800

    # A) Reject offscreen, invisible, zero-area, NOVA-own-window, outside-screen, outside-active-window
    raw_bad_and_good = [
        {"name": "Grupos", "role": "Button", "is_offscreen": True, "rect": {"x": 150, "y": 200, "w": 70, "h": 24}},
        {"name": "Grupos", "role": "Button", "offscreen": True, "rect": {"x": 150, "y": 240, "w": 70, "h": 24}},
        {"name": "Grupos", "role": "Button", "visible": False, "rect": {"x": 150, "y": 280, "w": 70, "h": 24}},
        {"name": "Grupos", "role": "Button", "rect": {"x": 150, "y": 320, "w": 0, "h": 24}},
        {"name": "Nova Agent — Guía visual", "role": "Window", "rect": {"x": 120, "y": 120, "w": 80, "h": 24}},
        {"name": "Grupos", "role": "Button", "window_title": "NOVA — Skydive Bar", "rect": {"x": 150, "y": 360, "w": 70, "h": 24}},
        {"name": "Grupos", "role": "Button", "rect": {"x": 2400, "y": 300, "w": 70, "h": 24}},  # outside screen
        {"name": "Grupos", "role": "Button", "rect": {"x": 1500, "y": 300, "w": 70, "h": 24}},  # outside active window!
        {"name": "Grupos", "role": "Button", "rect": {"x": 200, "y": 950, "w": 70, "h": 24}},  # below active window!
        # Real visible leaf inside active window + enclosing container
        {"name": "Grupos", "role": "Group", "rect": {"x": 120, "y": 400, "w": 360, "h": 64}},
        {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 160, "y": 420, "w": 62, "h": 20}},
    ]
    norm = _normalize_uia_controls_for_guidance(raw_bad_and_good, mon)
    hit = _match_guidance_target_in_uia("Grupos", norm, mon, anchor_rect=active_win)
    assert hit["matched"] is True
    assert hit["ambiguous"] is False
    ann = hit["annotation"]
    # Picks ONLY the visible tight Hyperlink leaf inside active_win — no false tie with offscreen/outside rects!
    assert ann["bbox"] == [160, 420, 222, 440]
    assert ann["w"] == 62 and ann["h"] == 20

    # If ONLY an outside-active-window control exists -> REJECTED!
    only_outside = _normalize_uia_controls_for_guidance(
        [{"name": "Grupos", "role": "Button", "rect": {"x": 1500, "y": 300, "w": 70, "h": 24}}],
        mon,
    )
    miss_outside = _match_guidance_target_in_uia("Grupos", only_outside, mon, anchor_rect=active_win)
    assert miss_outside["matched"] is False

    # B) Tightened token coverage: 2-3 word label NEVER matches unrelated control sharing 1 generic word or substring
    assert _score_guidance_text_match(["configuracion", "cuenta"], "configuracion cuenta", "Configuración") < 0.60
    assert _score_guidance_text_match(["configuracion", "cuenta"], "configuracion cuenta", "Configuración de seguridad") < 0.60
    assert _score_guidance_text_match(["suscripciones"], "suscripciones", "Suscribirse") == 0.0
    assert _score_guidance_text_match(["videos"], "videos", "Videollamada") == 0.0
    assert _score_guidance_text_match(["grupos"], "grupos", "Subgrupos") == 0.0
    assert _score_guidance_text_match(["grupos"], "grupos", "Explorar grupos nuevos") < 0.85

    unrelated_uia = _normalize_uia_controls_for_guidance(
        [
            {"name": "Configuración de seguridad", "role": "Button", "rect": {"x": 200, "y": 200, "w": 180, "h": 24}},
            {"name": "Configuración", "role": "Button", "rect": {"x": 200, "y": 250, "w": 110, "h": 24}},
            {"name": "Suscribirse", "role": "Button", "rect": {"x": 400, "y": 250, "w": 96, "h": 24}},
        ],
        mon,
    )
    assert _match_guidance_target_in_uia("Configuración de cuenta", unrelated_uia, mon, anchor_rect=active_win)["matched"] is False
    assert _match_guidance_target_in_uia("Suscripciones", unrelated_uia, mon, anchor_rect=active_win)["matched"] is False

    # C) Ambiguous tie with NO spatial cue -> 0 marks + clarification (AND does NOT escalate to VLM even with consent ON!)
    _patch_window_context(monkeypatch, hwnd=9540, title="Facebook - Google Chrome", rect={"x": 0, "y": 0, "w": 1920, "h": 1080})
    tie_controls = [
        {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 80, "y": 260, "w": 62, "h": 20}},
        {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 1480, "y": 260, "w": 62, "h": 20}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(tie_controls))
    vlm_called: list[int] = []
    monkeypatch.setattr(
        vis_mod._VISION_HTTP,
        "post",
        lambda *_a, **_kw: vlm_called.append(1) or (_ for _ in ()).throw(AssertionError("VLM must not guess on confirmed UIA ambiguity!")),
    )

    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path, consent_active=True, offline_only=False)
    guide = reg.get("guide_on_screen").handler
    res_tie = guide({"query": "Grupos", "goal": "Grupos"})
    assert res_tie["ok"] is True
    assert res_tie["found"] is False
    assert res_tie["needs_clarification"] is True
    assert res_tie["marks_drawn"] == 0
    assert vlm_called == []
    assert cap.capture_calls == []
    assert events[-1] == {"action": "clear", "reason": "needs_clarification"}

    # With spatial disambiguator ("barra lateral") -> cleanly selects left "Grupos" with 0 captures!
    res_left = guide({"query": "Grupos", "goal": "Enciérrame Grupos en la barra lateral"})
    assert res_left["ok"] is True
    assert res_left["found"] is True
    assert res_left["marks_drawn"] == 1
    assert res_left["localization_source"] == "uia"
    assert res_left["annotations"][0]["bbox"] == [80, 260, 142, 280]
    assert all(len(v) == 0 for v in spies.values())


# ---------------------------------------------------------------------------
# 5. Tier 2 OCR Tight Word-Span Union, Multi-Word Connector & Ambiguity
# ---------------------------------------------------------------------------


def test_v110_tier2_ocr_tight_word_span_excludes_neighbors_and_detects_ambiguity() -> None:
    # Wide horizontal menu line: "Inicio  Grupos  Marketplace"
    ocr_nav = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [
            {"text": "Inicio  Grupos  Marketplace", "x": 120, "y": 54, "w": 420, "h": 22},
            {"text": "Configuración de cuenta  Ayuda", "x": 120, "y": 140, "w": 390, "h": 22},
        ],
        "words": [
            {"text": "Inicio", "x": 120, "y": 55, "w": 48, "h": 20},
            {"text": "Grupos", "x": 240, "y": 55, "w": 62, "h": 20},
            {"text": "Marketplace", "x": 420, "y": 55, "w": 110, "h": 20},
            {"text": "Configuración", "x": 120, "y": 141, "w": 112, "h": 20},
            {"text": "de", "x": 236, "y": 141, "w": 20, "h": 20},
            {"text": "cuenta", "x": 260, "y": 141, "w": 56, "h": 20},
            {"text": "Ayuda", "x": 450, "y": 141, "w": 54, "h": 20},
        ],
    }

    # 1) Single-word "Grupos" -> exact [240, 55, 302, 75] ONLY (never "Inicio" or "Marketplace"!)
    hit_g = _match_guidance_target_in_ocr("Enciérrame Grupos", ocr_nav, 1920, 1080, dpi_scale=1.0)
    assert hit_g["matched"] is True
    ann_g = hit_g["annotation"]
    assert ann_g["bbox"] == [240, 55, 302, 75]
    assert ann_g["w"] == 62 and ann_g["h"] == 20
    assert ann_g["bbox"][0] >= 240 and ann_g["bbox"][2] <= 302

    # 2) Multi-word "Configuración de cuenta" -> tight union of ONLY those 3 words (excludes "Ayuda"!)
    hit_cc = _match_guidance_target_in_ocr("¿Dónde está «Configuración de cuenta»?", ocr_nav, 1920, 1080, dpi_scale=1.0)
    assert hit_cc["matched"] is True
    ann_cc = hit_cc["annotation"]
    assert ann_cc["bbox"] == [120, 141, 316, 161]
    assert ann_cc["w"] == 196 and ann_cc["h"] == 20
    assert ann_cc["bbox"][2] < 450

    # 3) Must NEVER bridge across unrelated word ("Inicio" .. "Marketplace")
    miss_bridge = _match_guidance_target_in_ocr("Inicio Marketplace", ocr_nav, 1920, 1080, dpi_scale=1.0)
    assert miss_bridge["matched"] is False

    # 4) Double-spaced 2-item line with empty words -> rejected (never circles both "Inicio" and "Grupos"!)
    ocr_double_col = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [{"text": "Inicio  Grupos", "x": 120, "y": 54, "w": 220, "h": 22}],
        "words": [],
    }
    res_col = _match_guidance_target_in_ocr("Grupos", ocr_double_col, 1920, 1080, dpi_scale=1.0)
    assert res_col["matched"] is False
    assert res_col["needs_clarification"] is True

    # 5) Two distinct "Grupos" occurrences with no spatial hint -> ambiguous (0 marks)
    ocr_dup = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [],
        "words": [
            {"text": "Grupos", "x": 80, "y": 240, "w": 60, "h": 20},
            {"text": "Grupos", "x": 1520, "y": 240, "w": 60, "h": 20},
        ],
    }
    res_dup = _match_guidance_target_in_ocr("Grupos", ocr_dup, 1920, 1080, dpi_scale=1.0)
    assert res_dup["matched"] is False
    assert res_dup["ambiguous"] is True
    assert res_dup["needs_clarification"] is True


# ---------------------------------------------------------------------------
# 6. find_on_screen Unified Tight Precision, Anti-Wrong-Target & Guards
# ---------------------------------------------------------------------------


def test_v110_find_on_screen_tight_bounds_anti_wrong_target_dpi_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(
        monkeypatch,
        hwnd=9560,
        title="Facebook - Google Chrome",
        rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
        monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
        dpi_scale=1.25,
    )
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

    # A) find_on_screen(query="Grupos", highlight=True) on wide nav line -> tight word bbox + full DPI/anchor metadata!
    ocr_nav = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "lines": [{"text": "Inicio  Grupos  Marketplace", "x": 120, "y": 54, "w": 420, "h": 22}],
        "words": [
            {"text": "Inicio", "x": 120, "y": 55, "w": 48, "h": 20},
            {"text": "Grupos", "x": 240, "y": 55, "w": 62, "h": 20},
            {"text": "Marketplace", "x": 420, "y": 55, "w": 110, "h": 20},
        ],
    }
    monkeypatch.setattr(vis_mod, "recognize_ocr_boxes_windows", lambda *_a, **_kw: ocr_nav)

    perms = PersistentPermissionManager(tmp_path / "perms.json")
    perms.set_resource_permission("screen", True)
    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path, permissions=perms)
    find_fn = reg.get("find_on_screen").handler

    res = find_fn({"query": "Grupos", "highlight": True, "max_scrolls": 0})
    assert res["ok"] is True
    assert res["found"] is True
    assert res["highlighted"] is True
    assert res["matched_text"] == "Grupos"
    assert res["grounded_by"] == "ocr"
    assert res["width"] == 62
    assert res["height"] == 20
    assert res["px"] == 271 and res["py"] == 65
    ev = events[-1]
    assert ev["action"] == "show"
    assert ev["dpi_scale"] == 1.25
    assert ev["anchor_hwnd"] == 9560
    assert ev["monitor_bounds"] == {"left": 0, "top": 0, "width": 1920, "height": 1080}
    assert ev["annotations"][0]["bbox"] == [240, 55, 302, 75]
    assert ev["annotations"][0]["shape"] == "circle"

    # B) Giant UIA container (640x180 Pane) with NO tight inner leaf/OCR -> NEVER circles giant container!
    monkeypatch.setattr(
        vis_mod,
        "recognize_ocr_boxes_windows",
        lambda *_a, **_kw: {"ok": True, "width": 1920, "height": 1080, "lines": [], "words": []},
    )
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [{"name": "Grupos", "role": "Pane", "rect": {"x": 80, "y": 140, "w": 640, "h": 180}}],
    )
    res_giant = find_fn({"query": "Grupos", "highlight": True, "max_scrolls": 0})
    assert res_giant["found"] is False
    assert res_giant["highlighted"] is False
    assert events[-1]["action"] == "clear"

    # C) Wrong-label screen ("Videos" / "Subgrupos") -> NEVER circles wrong label!
    monkeypatch.setattr(
        vis_mod,
        "_snapshot_foreground_uia_controls",
        lambda *_a, **_kw: [
            {"name": "Videos", "role": "Button", "rect": {"x": 120, "y": 200, "w": 60, "h": 20}},
            {"name": "Subgrupos", "role": "Button", "rect": {"x": 120, "y": 240, "w": 86, "h": 20}},
        ],
    )
    res_wrong = find_fn({"query": "Grupos", "highlight": True, "max_scrolls": 0})
    assert res_wrong["found"] is False
    assert res_wrong["highlighted"] is False

    # D) Pre-capture safety/privacy guards: STOP, Pause, screen_enabled=False, KeePass excluded -> 0 captures!
    cap.capture_calls.clear()
    trigger_visual_safety_stop()
    r_stop = find_fn({"query": "Grupos", "highlight": True})
    assert r_stop["found"] is False and r_stop.get("stopped_by_user") is True
    clear_visual_safety_stop()

    trigger_visual_pause()
    r_pause = find_fn({"query": "Grupos", "highlight": True})
    assert r_pause["ok"] is False and r_pause["blocked"] is True and r_pause["status"] == "paused"
    clear_visual_pause()

    cap.screen_enabled = False
    r_off = find_fn({"query": "Grupos", "highlight": True})
    assert r_off["ok"] is False and r_off["blocked"] is True and r_off["status"] == "screen_disabled"
    cap.screen_enabled = True

    cap.excluded_visible = "KeePassXC - Vault.kdbx"
    r_priv = find_fn({"query": "Grupos", "highlight": True})
    assert r_priv["ok"] is False and r_priv["blocked"] is True and r_priv["status"] == "privacy_blocked"
    cap.excluded_visible = None

    assert cap.capture_calls == []
    assert all(len(v) == 0 for v in spies.values())
    _assert_zero_saved_screenshots(tmp_path)


# ---------------------------------------------------------------------------
# 7. Dual Arguments, Natural Verbs, Quoted Labels & Direct Note Fast-Path Intact
# ---------------------------------------------------------------------------


def test_v110_guide_on_screen_dual_args_target_description_and_direct_note_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    spies = _patch_input_spies(monkeypatch)
    _patch_window_context(monkeypatch, hwnd=9570, title="Facebook - Google Chrome", dpi_scale=1.0)
    uia_controls = [
        {"name": "Grupos", "role": "Hyperlink", "rect": {"x": 84, "y": 280, "w": 60, "h": 20}},
        {"name": "Configuración de cuenta", "role": "Button", "rect": {"x": 1480, "y": 140, "w": 176, "h": 22}},
    ]
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))

    reg, _bus, cap, _router, _consent, events = _build_env(tmp_path, consent_active=False)
    spec = reg.get("guide_on_screen")
    assert "query" in spec.spec.parameters_schema
    assert "target_description" in spec.spec.parameters_schema
    guide = spec.handler

    # Live-style dual args: {"query": "Grupos", "goal": "Grupos"}
    r_dual = guide({"query": "Grupos", "goal": "Grupos"})
    assert r_dual["ok"] is True and r_dual["found"] is True and r_dual["marks_drawn"] == 1
    assert r_dual["annotations"][0]["bbox"] == [84, 280, 144, 300]

    # Natural Spanish verbs ("Enciérrame ...", "Dibújame un círculo en ...")
    for phrase in ("Enciérrame Grupos", "Dibújame un círculo en Grupos", "Enséñame dónde está «Grupos»"):
        h = _parse_guidance_goal_hints(phrase)
        assert h["target_tokens"] == ["grupos"]
        r_v = guide({"goal": phrase})
        assert r_v["ok"] is True and r_v["found"] is True
        assert r_v["annotations"][0]["bbox"] == [84, 280, 144, 300]

    # target_description with multi-word Spanish label
    r_td = guide({"target_description": "Configuración de cuenta"})
    assert r_td["ok"] is True and r_td["found"] is True
    assert r_td["annotations"][0]["bbox"] == [1480, 140, 1656, 162]

    # v109 direct screen note fast-path remains 100% intact
    r_note = guide({"action": "show", "preferred_shape": "note", "text": "Revisar Grupos"})
    assert r_note["ok"] is True and r_note["found"] is True
    assert r_note["localization_source"] == "direct_screen_note"
    assert r_note["annotations"][0]["shape"] == "note"
    assert events[-1]["action"] == "show"

    assert cap.capture_calls == []
    assert all(len(v) == 0 for v in spies.values())
    _assert_zero_saved_screenshots(tmp_path)


# ---------------------------------------------------------------------------
# 8. Overlay Precision: Multi-Monitor Same-Res Fix, DPI (100/125/150%), Negative Monitor,
#    Tight 2.2px Oval & Small Box, Window Auto-Clear & < 1.5ms Paint Latency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5])
def test_v110_overlay_dpi_negative_monitor_same_res_multimonitor_autoclear_and_latency(
    dpi_scale: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    probe_state: dict[str, Any] = {
        "foreground_hwnd": 9600,
        "foreground_title": "Facebook - Google Chrome",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
    }
    overlay = ScreenGuidanceOverlayWidget(
        SimpleNamespace(event_bus=bus),
        window_probe=lambda _hwnd: dict(probe_state),
    )
    try:
        # A) Identical-resolution dual monitors: monitor_index=1 (mss primary) with left=0 MUST pick s_primary, NOT s_right!
        log_w = int(round(1920 / dpi_scale))
        log_h = int(round(1080 / dpi_scale))
        s_primary = _MockScreen(QRect(0, 0, log_w, log_h), dpi_scale, QRect(0, 0, log_w * 2, log_h))
        s_right = _MockScreen(QRect(log_w, 0, log_w, log_h), dpi_scale, QRect(0, 0, log_w * 2, log_h))
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s_primary, s_right]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s_primary))
            overlay.show_guidance(
                [{"shape": "circle", "x": int(round(300 * dpi_scale)), "y": int(round(200 * dpi_scale)), "w": int(round(62 * dpi_scale)), "h": int(round(20 * dpi_scale)), "label": "Grupos"}],
                anchor_hwnd=9600,
                anchor_title="Facebook - Google Chrome",
                anchor_rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
                monitor_index=1,
                monitor_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
                dpi_scale=dpi_scale,
                now=1.0,
            )
            assert overlay.geometry() == QRect(0, 0, log_w, log_h)
            cx, cy, rx, ry, sw = overlay._compute_oval_geometry(overlay._annotations[0])
            assert cx == pytest.approx(300.0, abs=1.0)
            assert cy == pytest.approx(200.0, abs=1.0)
            assert sw == pytest.approx(2.2, abs=0.05)
            assert rx * 2.0 <= 78.0
            assert ry * 2.0 <= 32.0

        # B) Negative secondary monitor (-1920..0) at current dpi_scale -> exact logical center & tight box for 14px text
        neg_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [
                {
                    "shape": "box",
                    "x": -1920 + int(round(400 * dpi_scale)),
                    "y": int(round(240 * dpi_scale)),
                    "w": int(round(64 * dpi_scale)),
                    "h": int(round(14 * dpi_scale)),
                    "label": "Grupos",
                }
            ],
            monitor_bounds=neg_mb,
            dpi_scale=dpi_scale,
            now=2.0,
        )
        assert overlay.geometry() == QRect(-log_w, 0, log_w, log_h)
        lx, ly, lw, lh = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=float(log_w),
            view_h=float(log_h),
        )
        assert lx == pytest.approx(400.0, abs=1.0)
        assert ly == pytest.approx(240.0, abs=1.0)
        box_rect = overlay._compute_target_rect("box", lx, ly, lw, lh, pulse=0.0)
        assert box_rect.height() <= 20.0  # tight box for 14px text, NOT 44px DEFAULT_BOX_H inflation!

        # C) Click-through + Window-change auto-clear + < 1.5 ms paint latency
        assert overlay.is_click_through is True
        overlay.show_guidance(
            [{"shape": "circle", "x": 300, "y": 200, "w": 62, "h": 20, "label": "Grupos"}],
            anchor_hwnd=9600,
            anchor_title="Facebook - Google Chrome",
            anchor_rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
            monitor_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
            dpi_scale=1.0,
            now=3.0,
        )
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        # Warmup
        pw = QPainter(pm)
        overlay.render_annotations(pw, 1280.0, 720.0, dpr=1.0, phase=0.1, draw_progress=1.0)
        pw.end()
        paint_samples: list[float] = []
        for i in range(25):
            pm.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm)
            t0 = time.perf_counter()
            overlay.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.05 * i, draw_progress=1.0)
            paint_samples.append((time.perf_counter() - t0) * 1000.0)
            p.end()
        assert statistics.median(paint_samples) < 1.5, f"Paint median={statistics.median(paint_samples):.3f}ms >= 1.5ms"

        probe_state["foreground_hwnd"] = 9999
        probe_state["foreground_title"] = "Bloc de notas"
        assert overlay.check_anchor_validity() == "window_changed"
        assert overlay.has_active_annotations is False
    finally:
        overlay.close()
