"""Pruebas unitarias para v151: Marcado en pantalla instantáneo y preciso."""

from __future__ import annotations

import subprocess
import time
from typing import Any

import pytest

from jarvis.tools import visual_agent as vis_mod
from jarvis.tools.visual_agent import (
    _match_guidance_target_in_ocr,
    _query_guidance_uia_controls,
    _refine_wide_uia_annotation_with_ocr,
    _run_guide_tier1_tier2_parallel,
    clear_guidance_uia_cache,
)


@pytest.fixture(autouse=True)
def _reset_cache() -> Any:
    clear_guidance_uia_cache()
    yield
    clear_guidance_uia_cache()


def test_unpatched_uia_query_never_spawns_cold_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_run(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Cold PowerShell subprocess must not run during guide_on_screen")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    monkeypatch.setattr(vis_mod, "_PERSISTENT_UIA_ENABLED", False)

    ctx = {
        "anchor_hwnd": 99991,
        "anchor_title": "YouTube - Google Chrome",
        "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
        "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
    }
    t0 = time.perf_counter()
    controls, meta = _query_guidance_uia_controls(ctx, window_hint="YouTube", timeout_s=0.32)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert controls == []
    assert meta["source"] == "none"
    assert elapsed_ms < 50.0


def test_ocr_filters_candidates_outside_anchor_rect() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            # Inside active window (right half: x=960..1920)
            {"text": "Guardar", "x": 1100, "y": 200, "w": 68, "h": 18},
            # Outside active window (background window on left half)
            {"text": "Guardar", "x": 140, "y": 200, "w": 68, "h": 18},
        ],
        "lines": [],
    }
    res = _match_guidance_target_in_ocr(
        "Guardar",
        ocr_boxes,
        1920,
        1080,
        anchor_rect={"x": 960, "y": 0, "w": 960, "h": 1080},
    )
    assert res["matched"] is True
    assert res["annotation"]["px"] == 1134
    assert res["annotation"]["py"] == 209


def test_ocr_prefers_standalone_button_over_embedded_sentence_word() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            # Embedded word inside a sentence
            {"text": "Cómo", "x": 120, "y": 400, "w": 42, "h": 16},
            {"text": "buscar", "x": 168, "y": 400, "w": 52, "h": 16},
            {"text": "música", "x": 226, "y": 400, "w": 54, "h": 16},
            {"text": "gratis", "x": 286, "y": 400, "w": 44, "h": 16},
            # Standalone button label
            {"text": "Buscar", "x": 820, "y": 110, "w": 56, "h": 18},
        ],
        "lines": [],
    }
    res = _match_guidance_target_in_ocr("Buscar", ocr_boxes, 1920, 1080)
    assert res["matched"] is True
    assert res["annotation"]["px"] == 848
    assert res["annotation"]["py"] == 119


def test_ocr_still_rejects_two_identical_standalone_buttons() -> None:
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            {"text": "Guardar", "x": 200, "y": 180, "w": 64, "h": 18},
            {"text": "Guardar", "x": 640, "y": 520, "w": 64, "h": 18},
        ],
        "lines": [],
    }
    res = _match_guidance_target_in_ocr("Guardar", ocr_boxes, 1920, 1080)
    assert res["matched"] is False
    assert res["ambiguous"] is True
    assert res["reason"] == "ambiguous_ocr_candidates"


def test_refine_wide_uia_annotation_with_ocr_tightens_bbox() -> None:
    wide_uia = {
        "shape": "circle",
        "kind": "circle",
        "x_norm": 300,
        "y_norm": 500,
        "w_norm": 180,
        "h_norm": 70,
        "px": 576,
        "py": 540,
        "x": 576,
        "y": 540,
        "w": 340,
        "h": 76,
        "width": 340,
        "height": 76,
        "bbox": [406, 502, 746, 578],
        "label": "Suscribirse",
        "localization_source": "uia",
    }
    ocr_boxes = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [
            {"text": "Suscribirse", "x": 450, "y": 528, "w": 92, "h": 22},
        ],
        "lines": [],
    }
    refined = _refine_wide_uia_annotation_with_ocr(
        wide_uia,
        "Suscribirse",
        ocr_boxes,
        {"left": 0, "top": 0, "width": 1920, "height": 1080},
    )
    assert refined is not None
    assert refined["localization_source"] == "uia+ocr"
    assert refined["w"] == 92
    assert refined["h"] == 22
    assert refined["bbox"] == [450, 528, 542, 550]


def test_parallel_tier1_tier2_overlaps_uia_and_ocr() -> None:
    ocr_payload = {
        "ok": True,
        "width": 1920,
        "height": 1080,
        "words": [{"text": "Enviar", "x": 700, "y": 500, "w": 56, "h": 20}],
        "lines": [],
    }

    def _slow_empty_uia() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        time.sleep(0.12)
        return [], {"source": "none", "window_title": "Chat", "cache_hit": False}

    def _parallel_cap_ocr() -> tuple[dict[str, Any], dict[str, Any], float, float]:
        time.sleep(0.12)
        return (
            {"ok": True, "width": 1920, "height": 1080, "monitor_left": 0, "monitor_top": 0},
            ocr_payload,
            20.0,
            100.0,
        )

    t0 = time.perf_counter()
    par = _run_guide_tier1_tier2_parallel(
        goal="Enviar",
        win_ctx={"anchor_title": "Chat"},
        mon_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
        window_hint="Chat",
        preferred_shape="circle",
        color="",
        dpi_scale=1.0,
        anchor_rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
        target_hint="",
        uia_fn=_slow_empty_uia,
        capture_ocr_fn=_parallel_cap_ocr,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Parallel overlap must finish well under sequential 240 ms.
    assert elapsed_ms < 210.0
    assert par["ocr_awaited"] is True
    assert par["uia_match"]["matched"] is False
    ocr_match = _match_guidance_target_in_ocr("Enviar", par["ocr_boxes"], 1920, 1080)
    assert ocr_match["matched"] is True
    assert ocr_match["annotation"]["localization_source"] == "ocr"
    assert ocr_match["annotation"]["px"] == 728


def test_parallel_compact_uia_hit_does_not_block_on_slow_ocr() -> None:
    def _fast_compact_uia() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return (
            [
                {
                    "name": "Guardar",
                    "role": "Button",
                    "rect": {"x": 300, "y": 200, "w": 84, "h": 30},
                }
            ],
            {"source": "persistent_uia_tree", "window_title": "Editor", "cache_hit": False},
        )

    def _very_slow_ocr() -> tuple[dict[str, Any], dict[str, Any] | None, float, float]:
        time.sleep(0.45)
        return {"ok": True, "width": 1920, "height": 1080}, None, 50.0, 400.0

    t0 = time.perf_counter()
    par = _run_guide_tier1_tier2_parallel(
        goal="Guardar",
        win_ctx={"anchor_title": "Editor"},
        mon_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
        window_hint="Editor",
        preferred_shape="circle",
        color="",
        dpi_scale=1.0,
        anchor_rect={"x": 0, "y": 0, "w": 1920, "h": 1080},
        target_hint="",
        uia_fn=_fast_compact_uia,
        capture_ocr_fn=_very_slow_ocr,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert par["ocr_awaited"] is False
    assert par["uia_match"]["matched"] is True
    assert elapsed_ms < 200.0
