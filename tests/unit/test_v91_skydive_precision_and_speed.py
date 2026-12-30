from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _SPEED_WAIT_S,
    _clear_uia_snapshot_cache,
    _format_uia_controls_hint,
    _parse_guidance_annotations,
    _refine_coords_with_uia,
    _should_reject_unchanged_action_done,
    _snapshot_foreground_uia_controls,
    decide_next_visual_step,
    locate_guidance_targets,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v91") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_format_uia_controls_hint_preserves_prefix_and_optional_size() -> None:
    controls = [
        {"role": "Button", "name": "Messenger", "x_norm": 845, "y_norm": 36},
        {
            "role": "TabItem",
            "name": "Suscripciones y servicios",
            "x_norm": 482,
            "y_norm": 214,
            "w_norm": 124,
            "h_norm": 34,
        },
        {
            "role": "Button",
            "name": "Clamped",
            "x_norm": 100,
            "y_norm": 100,
            "w_norm": 900,
            "h_norm": 2,
        },
    ]
    hint = _format_uia_controls_hint(controls)
    lines = hint.splitlines()
    assert lines[0] == "- [Button] 'Messenger' @(845, 36)"
    assert "size=" not in lines[0]
    assert "[TabItem] 'Suscripciones y servicios' @(482, 214)" in lines[1]
    assert "size=124x34" in lines[1]
    assert "[Button] 'Clamped' @(100, 100) size=500x8" in lines[2]


def test_uia_snapshot_returns_clamped_bounds_and_uses_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Windows UIA snapshot cache test")

    _clear_uia_snapshot_cache()
    clock = {"now": 500.0}
    hwnd_box = {"hwnd": 88881}
    ps_calls: list[tuple[str, float]] = []

    monkeypatch.setattr(vis_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        vis_mod.ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(GetForegroundWindow=lambda: hwnd_box["hwnd"])),
        raising=False,
    )

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        ps_calls.append((cmd[-1], float(kw.get("timeout") or 0.0)))
        return SimpleNamespace(
            stdout=(
                '[{"name": "Suscripciones y servicios", "role": "TabItem", '
                '"x_norm": 480, "y_norm": 212, "w_norm": 118, "h_norm": 32}, '
                '{"name": "Enorme", "role": "Button", "x_norm": 500, "y_norm": 500, "w_norm": 820, "h_norm": 3}]'
            ),
            returncode=0,
        )

    monkeypatch.setattr(vis_mod.subprocess, "run", _fake_run)
    try:
        # 1. Cache miss spawns PowerShell and parses clamped w_norm/h_norm
        c1 = _snapshot_foreground_uia_controls(1920, 1080, timeout_s=0.65)
        assert len(ps_calls) == 1
        assert ps_calls[0][1] == pytest.approx(0.65)
        assert "w_norm" in ps_calls[0][0] and "h_norm" in ps_calls[0][0]
        assert c1[0] == {
            "name": "Suscripciones y servicios",
            "role": "TabItem",
            "x_norm": 480,
            "y_norm": 212,
            "w_norm": 118,
            "h_norm": 32,
        }
        assert (c1[1]["w_norm"], c1[1]["h_norm"]) == (500, 8)

        # 2. Within 1.5s on same HWND -> cache HIT (zero PowerShell spawn)
        clock["now"] = 500.9
        c2 = _snapshot_foreground_uia_controls(1920, 1080, timeout_s=0.65)
        assert len(ps_calls) == 1
        assert c2 == c1

        # 3. After TTL expires (>1.5s) -> cache MISS
        clock["now"] = 501.8
        _snapshot_foreground_uia_controls(1920, 1080, timeout_s=0.65)
        assert len(ps_calls) == 2

        # 4. Different HWND -> immediate cache MISS
        hwnd_box["hwnd"] = 88882
        _snapshot_foreground_uia_controls(1920, 1080, timeout_s=0.65)
        assert len(ps_calls) == 3
    finally:
        _clear_uia_snapshot_cache()


def test_refine_coords_with_uia_snaps_nearby_and_ignores_distant_unrelated() -> None:
    controls = [
        {
            "name": "Suscripciones y servicios",
            "role": "TabItem",
            "x_norm": 480,
            "y_norm": 215,
            "w_norm": 120,
            "h_norm": 34,
        },
        {
            "name": "Actividad",
            "role": "TabItem",
            "x_norm": 498,
            "y_norm": 215,
            "w_norm": 80,
            "h_norm": 34,
        },
        {
            "name": "Messenger",
            "role": "Button",
            "x_norm": 845,
            "y_norm": 36,
            "w_norm": 32,
            "h_norm": 40,
        },
        {
            "name": "Configuración",
            "role": "Button",
            "x_norm": 920,
            "y_norm": 880,
            "w_norm": 90,
            "h_norm": 38,
        },
    ]

    # 1. Text match within max_snap_dist beats closer unrelated neighbor ('Actividad' is 11 away vs 'Suscripciones' 29 away)
    ref_text = _refine_coords_with_uia(509, 215, "Pestaña Suscripciones y servicios", controls)
    assert ref_text["snapped"] is True
    assert (ref_text["x_norm"], ref_text["y_norm"]) == (480, 215)
    assert (ref_text["w_norm"], ref_text["h_norm"]) == (120, 34)
    assert ref_text["matched_name"] == "Suscripciones y servicios"

    # 2. Direct proximity snap (<=22 norm units) works even when label is visual/generic
    ref_near = _refine_coords_with_uia(855, 42, "Icono azul", controls)
    assert ref_near["snapped"] is True
    assert (ref_near["x_norm"], ref_near["y_norm"]) == (845, 36)
    assert (ref_near["w_norm"], ref_near["h_norm"]) == (32, 40)

    # 3. Distant matching control (> max_snap_dist=55) MUST NOT snap
    ref_far = _refine_coords_with_uia(100, 100, "Configuración", controls)
    assert ref_far["snapped"] is False
    assert (ref_far["x_norm"], ref_far["y_norm"]) == (100, 100)
    assert ref_far["w_norm"] is None and ref_far["h_norm"] is None

    # 4. Unrelated control beyond direct proximity (>22 norm units) MUST NOT snap
    ref_unrelated = _refine_coords_with_uia(810, 36, "Eliminar cuenta", controls)
    assert ref_unrelated["snapped"] is False
    assert (ref_unrelated["x_norm"], ref_unrelated["y_norm"]) == (810, 36)


def test_parse_guidance_annotations_clamps_runaway_sizes_and_preserves_normal() -> None:
    parsed = _parse_guidance_annotations(
        {
            "summary_es": "Elementos señalados.",
            "annotations": [
                # Normal size (same as v85 contract: 192x86 on 1920x1080)
                {"kind": "circle", "x_norm": 500, "y_norm": 250, "w_norm": 100, "h_norm": 80, "label": "Guardar"},
                # Runaway giant circle like the real failure in latest_session.json (w_norm=450 -> 864px!)
                {"kind": "circle", "x_norm": 635, "y_norm": 188, "w_norm": 450, "h_norm": 80, "label": "Banner"},
                # Runaway giant box (900x500 norm)
                {"kind": "box", "x_norm": 400, "y_norm": 400, "w_norm": 900, "h_norm": 500, "label": "Panel"},
                # Note should remain uncapped by circle/box tight clamp
                {"kind": "note", "x_norm": 200, "y_norm": 700, "width": 260, "height": 90, "label": "Nota"},
            ],
        },
        1920,
        1080,
    )
    assert parsed["ok"] is True
    anns = parsed["annotations"]
    assert len(anns) == 4
    # Normal preserved exactly
    assert (anns[0]["width"], anns[0]["height"]) == (192, 86)
    # Runaway circle clamped to <= 36% width (691) and <= 18% height (194)
    assert anns[1]["width"] == int(1920 * 0.36)
    assert anns[1]["height"] == 86
    assert anns[2]["width"] == int(1920 * 0.36)
    assert anns[2]["height"] == int(1080 * 0.18)
    # Note preserved
    assert (anns[3]["width"], anns[3]["height"]) == (260, 90)


def test_vision_guidance_and_operator_snap_with_uia_and_expose_v91_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts_seen: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        prompt_txt = json["input"][0]["content"][1]["text"]
        prompts_seen.append(prompt_txt)
        if "REGLAS DE GUÍA SKYDIVE" in prompt_txt:
            # Imprecise center + runaway oversized circle from Vision -> UIA snap must tighten both!
            payload = (
                '{"summary_es": "Aquí está Messenger.", '
                '"annotations": [{"kind": "circle", "x_norm": 825, "y_norm": 52, "w_norm": 450, "h_norm": 120, '
                '"label": "Botón Messenger", "note": ""}]}'
            )
        elif "scroll" in prompt_txt.lower() and "Deslizar" in prompt_txt:
            payload = (
                '{"status": "continue", "blocker_type": "none", "action": "scroll_down", '
                '"x_norm": 840, "y_norm": 40, "scroll_amount": 600, "element_label": "Lista", "thought": "Deslizando"}'
            )
        else:
            # Imprecise click near 'Suscripciones y servicios' -> UIA snap must center pixel-exact!
            payload = (
                '{"status": "continue", "blocker_type": "none", "action": "click", '
                '"x_norm": 505, "y_norm": 225, "element_label": "Pestaña Suscripciones y servicios", '
                '"thought": "Haciendo clic en la pestaña."}'
            )
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"steps": [{"type": "model_output", "content": [{"type": "text", "text": payload}]}]},
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    uia_controls = [
        {"role": "Button", "name": "Messenger", "x_norm": 845, "y_norm": 36, "w_norm": 34, "h_norm": 40},
        {
            "role": "TabItem",
            "name": "Suscripciones y servicios",
            "x_norm": 480,
            "y_norm": 210,
            "w_norm": 120,
            "h_norm": 36,
        },
    ]

    # 1. locate_guidance_targets snaps center AND tightens circle dimensions to UIA bounds
    g_res = locate_guidance_targets(
        b"fake",
        1920,
        1080,
        "Señala el botón de Messenger",
        api_key="test-key",
        window_title="Facebook - Google Chrome",
        uia_controls=uia_controls,
    )
    assert g_res["ok"] is True
    ann = g_res["annotations"][0]
    assert (ann["x_norm"], ann["y_norm"]) == (845, 36)
    assert (ann["px"], ann["py"]) == (1622, 39)
    assert ann["width"] == round((34 / 1000.0) * 1920)
    assert ann["height"] == round((40 / 1000.0) * 1080)
    assert "REGLAS DE GUÍA SKYDIVE" in prompts_seen[0]
    assert "IGNORA cualquier posición o ubicación supuesta" in prompts_seen[0]
    assert "EXACTAMENTE 1 anotación con kind='circle'" in prompts_seen[0]
    assert "w_norm=25..45" in prompts_seen[0]
    assert "size=34x40" in prompts_seen[0]

    # 2. decide_next_visual_step snaps click coordinates to exact UIA tab center
    op_res = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "Haz clic en Suscripciones y servicios",
        api_key="test-key",
        window_title="Actividad - Google Chrome",
        uia_controls=uia_controls,
    )
    assert op_res["ok"] is True
    assert op_res["action"] == "click"
    assert (op_res["x_norm"], op_res["y_norm"]) == (480, 210)
    assert (op_res["px"], op_res["py"]) == (922, 227)
    assert op_res.get("uia_snapped") is True
    assert "cambio_pantalla=False" in prompts_seen[1]
    assert "VERIFICACIÓN HONESTA POST-CLIC" in prompts_seen[1]

    # 3. decide_next_visual_step does NOT snap scroll_down actions onto nearby buttons
    scroll_res = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "Deslizar la lista",
        api_key="test-key",
        window_title="Facebook - Google Chrome",
        uia_controls=uia_controls,
    )
    assert scroll_res["action"] == "scroll_down"
    assert (scroll_res["x_norm"], scroll_res["y_norm"]) == (840, 40)
    assert scroll_res.get("uia_snapped") is None


def test_operate_screen_and_web_rejects_hallucinated_done_after_unchanged_click(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    assert _SPEED_WAIT_S["turbo"] == pytest.approx(0.08)

    # Helper unit checks
    unchanged_step = [{"step": 1, "action": "click", "screen_changed": False}]
    changed_step = [{"step": 1, "action": "click", "screen_changed": True}]
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en la pestaña 'Suscripciones y servicios'",
            unchanged_step,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is True
    )
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en la pestaña 'Suscripciones y servicios'",
            unchanged_step,
            has_override=False,
            dry_run=False,
            unchanged_retries=1,
        )
        is False
    )
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en la pestaña 'Suscripciones y servicios'",
            changed_step,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )
    assert (
        _should_reject_unchanged_action_done(
            "Qué dice el título de la página",
            unchanged_step,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en la pestaña 'Suscripciones y servicios'",
            unchanged_step,
            has_override=True,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en la pestaña 'Suscripciones y servicios'",
            unchanged_step,
            has_override=False,
            dry_run=True,
            unchanged_retries=0,
        )
        is False
    )

    rt = build_runtime(_isolated_repo(tmp_path, "v91_anti_halluc"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: len(clicks) == 2 and "Suscripciones y servicios - Google Chrome" in title)
    try:
        clicks: list[tuple[int, int]] = []
        seen_notes: list[str] = []
        uia_timeouts: list[float] = []

        # Capture sequence:
        # step 1 pre: Actividad (True)
        # step 1 post (turbo 1st + 2nd check): Actividad (False, False) -> click missed!
        # step 2 pre: Actividad (False) -> Vision hallucinates done -> REJECTED!
        # step 3 pre: Actividad (False) -> Vision receives retry_hint and clicks real tab
        # step 3 post: Suscripciones y servicios (True) -> screen changed!
        # step 4 pre: Suscripciones y servicios (True) -> Vision confirms done -> ACCEPTED!
        cap_seq = [
            ("Actividad - Google Chrome", True),
            ("Actividad - Google Chrome", False),
            ("Actividad - Google Chrome", False),
            ("Actividad - Google Chrome", False),
            ("Actividad - Google Chrome", False),
            ("Suscripciones y servicios - Google Chrome", True),
            ("Suscripciones y servicios - Google Chrome", True),
        ]
        cap_idx = {"i": 0}

        def _fake_cap(**_kw: Any) -> dict[str, Any]:
            title, changed = cap_seq[min(cap_idx["i"], len(cap_seq) - 1)]
            cap_idx["i"] += 1
            return {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": changed,
                "window_title": title,
            }

        monkeypatch.setattr(rt.capture, "capture_screen", _fake_cap)
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda _w, _h, **kw: uia_timeouts.append(float(kw.get("timeout_s", 0.45)))
            or [{"role": "TabItem", "name": "Suscripciones y servicios", "x_norm": 480, "y_norm": 210, "w_norm": 120, "h_norm": 36}],
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        scripted = [
            # Step 1: bad click (screen_changed=False)
            {
                "ok": True,
                "status": "continue",
                "blocker_type": "none",
                "action": "click",
                "x_norm": 499,
                "y_norm": 210,
                "px": 958,
                "py": 227,
                "has_coords": True,
                "element_label": "Suscripciones y servicios",
                "thought": "Intentando abrir pestaña.",
            },
            # Step 2: hallucinated done despite screen_changed=False -> MUST be rejected!
            {
                "ok": True,
                "status": "completed",
                "blocker_type": "none",
                "action": "done",
                "thought": "El usuario ya se encuentra en Suscripciones y servicios.",
            },
            # Step 3: corrected click after retry_hint -> screen_changed=True!
            {
                "ok": True,
                "status": "continue",
                "blocker_type": "none",
                "action": "click",
                "x_norm": 480,
                "y_norm": 210,
                "px": 922,
                "py": 227,
                "has_coords": True,
                "element_label": "Suscripciones y servicios",
                "thought": "Corrigiendo clic con coordenadas exactas UIA.",
            },
            # Step 4: genuine completion
            {
                "ok": True,
                "status": "completed",
                "blocker_type": "none",
                "action": "done",
                "thought": "Pestaña Suscripciones y servicios abierta correctamente.",
            },
        ]
        dec_idx = {"i": 0}

        def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_notes.append(str(kw.get("resume_note") or ""))
            out = scripted[min(dec_idx["i"], len(scripted) - 1)]
            dec_idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v91_guard",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Haz clic en la pestaña 'Suscripciones y servicios' en el centro de pagos de Google.",
                "speed": "turbo",
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.verified
        assert res.output["status"] == "completed"
        assert res.output["steps_completed"] == 2
        assert clicks == [(958, 227), (922, 227)]
        assert res.output["steps_log"][0]["screen_changed"] is False
        assert res.output["steps_log"][1]["screen_changed"] is True
        assert res.output["window_title"] == "Suscripciones y servicios - Google Chrome"
        assert seen_notes[0] == ""
        assert seen_notes[1] == ""
        assert "cambio_pantalla=False" in seen_notes[2]
        assert "Suscripciones y servicios" in seen_notes[2]
        assert seen_notes[3] == ""
        # Production calls pass timeout_s=0.65 to UIA snapshot and re-queried on retry
        assert uia_timeouts and all(t == pytest.approx(0.65) for t in uia_timeouts)
        assert len(uia_timeouts) >= 2
        assert decisions == [True]
    finally:
        rt.shutdown()
