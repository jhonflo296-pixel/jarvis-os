from __future__ import annotations

import ctypes
import inspect
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as win_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _VALID_OPERATOR_ACTIONS,
    _open_url_for_operator,
    _snapshot_foreground_uia_controls,
    decide_next_visual_step,
    parse_visual_operator_step,
)
from jarvis.tools.windows_control import (
    INPUT_MOUSE,
    MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_WHEEL,
    VK_MAP,
    perform_drag_drop,
    send_mouse_wheel,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v88") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _to_signed_i32(val: int) -> int:
    val = int(val) & 0xFFFFFFFF
    return val - 0x100000000 if val >= 0x80000000 else val


def test_vk_map_and_send_mouse_wheel_sendinput_unsigned_dword_and_fg_center(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert VK_MAP["pagedown"] == 0x22
    assert VK_MAP["pageup"] == 0x21
    assert VK_MAP["home"] == 0x24
    assert VK_MAP["end"] == 0x23
    assert VK_MAP["delete"] == 0x2E

    if win_mod.os.name != "nt":
        pytest.skip("Win32 SendInput test runs on Windows")

    sent_inputs: list[tuple[int, int, int]] = []
    moved_positions: list[tuple[int, int]] = []
    cursor_state = {"x": 10, "y": 10}

    class _FakeUser32:
        def GetForegroundWindow(self) -> int:
            return 9001

        def GetWindowRect(self, hwnd: int, rect_ptr: Any) -> bool:
            assert hwnd == 9001
            rect = rect_ptr._obj
            rect.left = 100
            rect.top = 50
            rect.right = 1100
            rect.bottom = 850
            return True

        def GetCursorPos(self, pt_ptr: Any) -> bool:
            pt = pt_ptr._obj
            pt.x = cursor_state["x"]
            pt.y = cursor_state["y"]
            return True

        def SetCursorPos(self, x: int, y: int) -> bool:
            cursor_state["x"] = int(x)
            cursor_state["y"] = int(y)
            moved_positions.append((int(x), int(y)))
            return True

        def SendInput(self, count: int, inp_ptr: Any, size: int) -> int:
            assert count == 1
            assert size == ctypes.sizeof(win_mod._INPUT)
            inp = inp_ptr._obj
            sent_inputs.append((int(inp.type), int(inp.union.mi.dwFlags), int(inp.union.mi.mouseData)))
            return 1

    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=_FakeUser32()), raising=False)
    monkeypatch.setattr(win_mod.time, "sleep", lambda _s: None)

    # 1. Scroll down with x=None, y=None -> moves to foreground center (600, 450) + unsigned DWORD detents
    res_down = send_mouse_wheel(-600, steps=4)
    assert res_down["ok"] is True
    assert res_down["steps"] == 4
    assert res_down["sent"] == 4
    assert (res_down["x"], res_down["y"]) == (600, 450)
    assert moved_positions[-1] == (600, 450)
    assert len(sent_inputs) == 4
    assert all(t == INPUT_MOUSE and fl == MOUSEEVENTF_WHEEL for t, fl, _ in sent_inputs)
    # Unsigned DWORD for negative wheel deltas must be > 0x80000000 and sum to -600 as signed int32
    assert all(md >= 0x80000000 for _, _, md in sent_inputs)
    assert sum(_to_signed_i32(md) for _, _, md in sent_inputs) == -600

    # 2. Scroll up with explicit coordinates
    sent_inputs.clear()
    moved_positions.clear()
    res_up = send_mouse_wheel(360, x=320, y=410, steps=4)
    assert res_up["ok"] is True
    assert res_up["steps"] == 3
    assert (res_up["x"], res_up["y"]) == (320, 410)
    assert moved_positions[-1] == (320, 410)
    assert [md for _, _, md in sent_inputs] == [120, 120, 120]

    # 3. Horizontal wheel uses MOUSEEVENTF_HWHEEL (0x01000)
    sent_inputs.clear()
    res_h = send_mouse_wheel(240, x=500, y=500, horizontal=True, steps=2)
    assert res_h["ok"] is True
    assert res_h["horizontal"] is True
    assert len(sent_inputs) == 2
    assert all(t == INPUT_MOUSE and fl == MOUSEEVENTF_HWHEEL and md == 120 for t, fl, md in sent_inputs)

    # 4. Zero delta is a clean no-op
    sent_inputs.clear()
    res_zero = send_mouse_wheel(0)
    assert res_zero["ok"] is False and res_zero["sent"] == 0 and sent_inputs == []


def test_perform_drag_drop_sendinput_smooth_steps_and_finally_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if win_mod.os.name != "nt":
        pytest.skip("Win32 SendInput drag_drop test runs on Windows")

    events: list[tuple[str, Any]] = []
    sleeps: list[float] = []
    cursor_state = {"x": 0, "y": 0}
    fail_after = {"n": 9999}
    set_calls = {"n": 0}

    class _FakeUser32:
        def GetCursorPos(self, pt_ptr: Any) -> bool:
            pt = pt_ptr._obj
            pt.x = cursor_state["x"]
            pt.y = cursor_state["y"]
            return True

        def SetCursorPos(self, x: int, y: int) -> bool:
            set_calls["n"] += 1
            if set_calls["n"] > fail_after["n"]:
                raise RuntimeError("simulated cursor error")
            cursor_state["x"] = int(x)
            cursor_state["y"] = int(y)
            events.append(("move", (int(x), int(y))))
            return True

        def SendInput(self, count: int, inp_ptr: Any, size: int) -> int:
            assert count == 1 and size == ctypes.sizeof(win_mod._INPUT)
            inp = inp_ptr._obj
            assert inp.type == INPUT_MOUSE
            events.append(("input", int(inp.union.mi.dwFlags)))
            return 1

    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=_FakeUser32()), raising=False)
    monkeypatch.setattr(win_mod.time, "sleep", lambda s: sleeps.append(float(s)))

    end_xy = perform_drag_drop(100, 200, 500, 600, steps=12, duration_s=0.18)
    assert end_xy == (500, 600)

    input_flags = [val for kind, val in events if kind == "input"]
    assert input_flags == [MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP]

    down_idx = events.index(("input", MOUSEEVENTF_LEFTDOWN))
    up_idx = events.index(("input", MOUSEEVENTF_LEFTUP))
    drag_moves = [val for kind, val in events[down_idx + 1 : up_idx] if kind == "move"]
    assert len(drag_moves) == 12
    assert drag_moves[-1] == (500, 600)
    assert pytest.approx(0.06) in sleeps
    assert pytest.approx(0.05) in sleeps

    # Verify LEFTUP STILL fires inside finally even when SetCursorPos raises mid-drag
    events.clear()
    set_calls["n"] = 0
    fail_after["n"] = 10  # 8 moves for initial smooth_move_cursor + 2 moves into drag
    with pytest.raises(RuntimeError, match="simulated cursor error"):
        perform_drag_drop(100, 200, 500, 600, steps=12, duration_s=0.18)
    input_flags_err = [val for kind, val in events if kind == "input"]
    assert input_flags_err == [MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP]


def test_visual_operator_new_actions_and_nested_scroll_pagedown_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    for act in ("scroll_left", "scroll_right", "page_down", "page_up", "hover"):
        assert act in _VALID_OPERATOR_ACTIONS

    p_def = parse_visual_operator_step({"status": "continue", "action": "scroll_down", "x_norm": 500, "y_norm": 500}, 1920, 1080)
    assert p_def["scroll_amount"] == 600
    p_hi = parse_visual_operator_step({"status": "continue", "action": "scroll_down", "scroll_amount": 99999}, 1920, 1080)
    assert p_hi["scroll_amount"] == 2400
    p_lo = parse_visual_operator_step({"status": "continue", "action": "scroll_up", "scroll_amount": 10}, 1920, 1080)
    assert p_lo["scroll_amount"] == 120
    p_pd = parse_visual_operator_step({"status": "continue", "action": "page_down"}, 1920, 1080)
    assert p_pd["action"] == "page_down"

    rt = build_runtime(_isolated_repo(tmp_path, "v88_scroll_fb"), offline=True)
    try:
        wheel_calls: list[dict[str, Any]] = []
        vk_calls: list[str] = []
        click_calls: list[tuple[int, int]] = []
        drag_calls: list[tuple[int, int, int, int]] = []
        hover_calls: list[tuple[int, int]] = []

        monkeypatch.setattr(
            vis_mod,
            "send_mouse_wheel",
            lambda delta, **kw: wheel_calls.append({"delta": delta, **kw}) or {"ok": True, "sent": 4, "x": kw.get("x") or 960, "y": kw.get("y") or 540},
        )
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda combo: vk_calls.append(combo) or True)
        monkeypatch.setattr(
            vis_mod,
            "perform_click_at",
            lambda x, y, **_kw: click_calls.append((int(x), int(y))) or (int(x), int(y)),
        )
        monkeypatch.setattr(
            vis_mod,
            "perform_drag_drop",
            lambda sx, sy, ex, ey, **_kw: drag_calls.append((int(sx), int(sy), int(ex), int(ey))) or (int(ex), int(ey)),
        )
        monkeypatch.setattr(
            vis_mod,
            "smooth_move_cursor",
            lambda x, y, **_kw: hover_calls.append((int(x), int(y))) or (int(x), int(y)),
        )
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        # Case 1: scroll_down fails initially (screen_changed=False on post_cap + turbo retry),
        # then succeeds on fallback wheel burst + PageDown (zero focus click needed).
        def observed_scroll(image, title):
            deltas = [call["delta"] for call in wheel_calls]
            return image == b"fake" and (
                (deltas == [-600, -1080] and vk_calls == ["pagedown"] and not click_calls)
                or (deltas == [600, 1080] and vk_calls == ["pageup", "pageup"] and click_calls == [(960, 540)])
            )

        decisions = synthetic_verifier(rt, observed_scroll)
        seq1 = [True, False, False, True, True]
        idx1 = {"i": 0}

        def _cap1(**_kw: Any) -> dict[str, Any]:
            ch = seq1[min(idx1["i"], len(seq1) - 1)]
            idx1["i"] += 1
            return {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": ch,
                "window_title": "Gestionar suscripciones - Gmail - Google Chrome",
            }

        monkeypatch.setattr(rt.capture, "capture_screen", _cap1)
        res1, _, _ = rt.executor.execute_step(
            task_id="t_v88_fb1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Deslizar lista de suscripciones en Gmail",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "scroll_down",
                        "x_norm": 500,
                        "y_norm": 500,
                        "scroll_amount": 600,
                        "element_label": "Lista suscripciones",
                    },
                    {"status": "completed", "action": "done", "thought": "Lista desplazada."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res1.ok and res1.output["status"] == "completed"
        assert res1.output["steps_log"][0]["screen_changed"] is True
        assert [c["delta"] for c in wheel_calls] == [-600, -1080]
        assert vk_calls == ["pagedown"]
        assert click_calls == []

        # Case 2: Stubborn unfocused nested container -> wheel burst + first PageDown unchanged,
        # triggers gentle focus click + second PageDown -> screen_changed becomes True!
        wheel_calls.clear()
        vk_calls.clear()
        click_calls.clear()
        seq2 = [True, False, False, False, True, True]
        idx2 = {"i": 0}

        def _cap2(**_kw: Any) -> dict[str, Any]:
            ch = seq2[min(idx2["i"], len(seq2) - 1)]
            idx2["i"] += 1
            return {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": ch,
                "window_title": "Gestionar suscripciones - Gmail - Google Chrome",
            }

        monkeypatch.setattr(rt.capture, "capture_screen", _cap2)
        res2, _, _ = rt.executor.execute_step(
            task_id="t_v88_fb2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Deslizar arriba en modal",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "scroll_up",
                        "x_norm": 500,
                        "y_norm": 500,
                        "scroll_amount": 600,
                        "element_label": "Contenedor interno",
                    },
                    {"status": "completed", "action": "done", "thought": "Subió la lista."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res2.ok and res2.output["status"] == "completed"
        assert res2.output["steps_log"][0]["screen_changed"] is True
        assert [c["delta"] for c in wheel_calls] == [600, 1080]
        assert vk_calls == ["pageup", "pageup"]
        assert click_calls == [(960, 540)]

        # Case 3: Verify hover/scroll/page down and that unbound physical drag fails closed.
        wheel_calls.clear()
        vk_calls.clear()
        drag_calls.clear()
        hover_calls.clear()
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": True,
                "window_title": "Panel - Google Chrome",
            },
        )
        res3, _, _ = rt.executor.execute_step(
            task_id="t_v88_acts",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Probar acciones nuevas",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "hover", "x_norm": 250, "y_norm": 250, "element_label": "Menú"},
                    {"status": "continue", "action": "scroll_right", "x_norm": 500, "y_norm": 500, "scroll_amount": 360},
                    {"status": "continue", "action": "page_down", "x_norm": 500, "y_norm": 500},
                    {"status": "continue", "action": "drag_drop", "x_norm": 950, "y_norm": 200, "end_x_norm": 950, "end_y_norm": 800, "element_label": "Scrollbar"},
                    {"status": "completed", "action": "done", "thought": "Listo."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res3.ok and res3.output["status"] == "failed"
        assert "Arrastre físico desactivado" in res3.output["error"]
        assert (480, 270) in hover_calls
        assert wheel_calls[0]["horizontal"] is True and wheel_calls[0]["delta"] == 360
        assert vk_calls == ["pagedown"]
        assert decisions == [True, True]
        assert drag_calls == []
    finally:
        rt.shutdown()


def test_open_url_for_operator_single_window_chrome_reuse_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    popens: list[list[str]] = []
    combos: list[str] = []
    pasted: list[tuple[str, bool, bool]] = []
    fg_title_box = {"title": "YouTube - Google Chrome"}
    chrome_open_box = {"open": True}

    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: chrome_open_box["open"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: fg_title_box["title"])
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(
        vis_mod,
        "_paste_or_type_text",
        lambda txt, *, replace_text=False, prefer_paste=False: pasted.append((txt, replace_text, prefer_paste)) or "clipboard_ctrl_v",
    )
    monkeypatch.setattr(
        vis_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: popens.append(list(cmd)) or SimpleNamespace(pid=4321),
    )
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod, "CHROME_EXE", SimpleNamespace(exists=lambda: True, __str__=lambda _self: "chrome.exe"))

    # 1. dry_run preserves exact backwards-compatible dict and touches nothing
    res_dry = _open_url_for_operator("https://mail.google.com", dry_run=True)
    assert res_dry["dry_run"] is True and res_dry["opened"] == "https://mail.google.com"
    assert popens == [] and combos == [] and pasted == []

    # 2. Active Chrome window ALREADY shows target site -> already_open=True, zero Popen, zero hotkeys
    fg_title_box["title"] = "Recibidos (12) - usuario@gmail.com - Gmail - Google Chrome"
    res_same = _open_url_for_operator("https://mail.google.com", dry_run=False)
    assert res_same["reused_window"] is True
    assert res_same["already_open"] is True
    assert res_same["focused"] is True
    assert popens == [] and combos == [] and pasted == []

    # 3. Active Chrome window is a blank New Tab -> Ctrl+L navigate in place, zero Popen
    fg_title_box["title"] = "Nueva pestaña - Google Chrome"
    res_blank = _open_url_for_operator("https://mail.google.com", dry_run=False)
    assert res_blank["reused_window"] is True
    assert res_blank["already_open"] is False
    assert res_blank["reused_blank_tab"] is True
    assert combos == ["ctrl+l", "enter"]
    assert pasted == [("https://mail.google.com", False, True)]
    assert popens == []

    # 4. Active Chrome window is another site -> Ctrl+T ONE new tab in SAME window, zero Popen
    combos.clear()
    pasted.clear()
    fg_title_box["title"] = "YouTube - Google Chrome"
    res_tab = _open_url_for_operator("https://mail.google.com", dry_run=False)
    assert res_tab["reused_window"] is True
    assert res_tab["reused_blank_tab"] is False
    assert combos == ["ctrl+t", "enter"]
    assert pasted == [("https://mail.google.com", False, True)]
    assert popens == []

    # 5. No Chrome window open -> falls back to subprocess.Popen
    combos.clear()
    pasted.clear()
    chrome_open_box["open"] = False
    res_launch = _open_url_for_operator("https://mail.google.com", dry_run=False)
    assert res_launch["reused_window"] is False
    assert res_launch["pid"] == 4321
    assert len(popens) == 1 and popens[0][-1] == "https://mail.google.com"

    # 6. Explicit profile hint resolves -> launches with --profile-directory
    popens.clear()
    chrome_open_box["open"] = True
    monkeypatch.setattr(vis_mod, "resolve_chrome_profile", lambda _h: ("Profile 1", "chanchito"))
    res_prof = _open_url_for_operator("https://mail.google.com", profile_hint="chanchito", dry_run=False)
    assert res_prof["reused_window"] is False
    assert res_prof["profile_directory"] == "Profile 1"
    assert len(popens) == 1 and "--profile-directory=Profile 1" in popens[0]


def test_uia_zero_csharp_compilation_and_scroll_step_uia_skipping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    sig = inspect.signature(_snapshot_foreground_uia_controls)
    assert sig.parameters["timeout_s"].default == pytest.approx(0.45)

    if vis_mod.os.name == "nt":
        captured_ps: list[tuple[str, float]] = []
        monkeypatch.setattr(
            vis_mod.ctypes,
            "windll",
            SimpleNamespace(user32=SimpleNamespace(GetForegroundWindow=lambda: 77777)),
            raising=False,
        )

        def _fake_run(cmd: list[str], **kw: Any) -> Any:
            captured_ps.append((cmd[-1], float(kw.get("timeout") or 0.0)))
            return SimpleNamespace(
                stdout='[{"name": "Suscripciones", "role": "Button", "x_norm": 120, "y_norm": 300}]',
                returncode=0,
            )

        monkeypatch.setattr(vis_mod.subprocess, "run", _fake_run)
        ctrls = _snapshot_foreground_uia_controls(1920, 1080)
        assert len(ctrls) == 1 and ctrls[0]["name"] == "Suscripciones"
        assert len(captured_ps) == 1
        ps_src, used_timeout = captured_ps[0]
        assert used_timeout == pytest.approx(0.45)
        assert "[IntPtr]::new([int64]77777)" in ps_src
        # Zero embedded C# compilation
        assert 'Add-Type @"' not in ps_src
        assert "DllImport" not in ps_src
        assert "using System;" not in ps_src

    # Now verify operate_screen_and_web queries UIA ONLY on step 1 or when win_title changes
    rt = build_runtime(_isolated_repo(tmp_path, "v88_uia_skip"), offline=True)
    try:
        uia_calls: list[str] = []
        titles = [
            "Gestionar suscripciones - Gmail - Google Chrome",
            "Gestionar suscripciones - Gmail - Google Chrome",  # post step 1
            "Gestionar suscripciones - Gmail - Google Chrome",  # step 2 (same title -> skip UIA)
            "Gestionar suscripciones - Gmail - Google Chrome",  # post step 2
            "Gestionar suscripciones - Gmail - Google Chrome",  # step 3 (same title -> skip UIA)
            "Configuración - Gmail - Google Chrome",  # post step 3
            "Configuración - Gmail - Google Chrome",  # step 4 (title changed -> re-query UIA)
        ]
        cap_idx = {"i": 0}

        def _cap(**_kw: Any) -> dict[str, Any]:
            t = titles[min(cap_idx["i"], len(titles) - 1)]
            cap_idx["i"] += 1
            return {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": True,
                "window_title": t,
            }

        decisions = synthetic_verifier(
            rt, lambda image, title: image == b"fake" and cap_idx["i"] >= 7 and len(uia_calls) == 2
        )
        monkeypatch.setattr(rt.capture, "capture_screen", _cap)
        monkeypatch.setattr(
            vis_mod,
            "_snapshot_foreground_uia_controls",
            lambda _w, _h, **_kw: uia_calls.append("uia") or [{"name": "Item", "role": "ListItem", "x_norm": 500, "y_norm": 500}],
        )
        monkeypatch.setattr(vis_mod, "send_mouse_wheel", lambda *_a, **_kw: {"ok": True, "sent": 4, "x": 960, "y": 540})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        scripted = [
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "scroll_down", "x_norm": 500, "y_norm": 500, "px": 960, "py": 540, "has_coords": True, "scroll_amount": 600, "element_label": "Lista"},
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "scroll_down", "x_norm": 500, "y_norm": 500, "px": 960, "py": 540, "has_coords": True, "scroll_amount": 600, "element_label": "Lista"},
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "scroll_down", "x_norm": 500, "y_norm": 500, "px": 960, "py": 540, "has_coords": True, "scroll_amount": 600, "element_label": "Lista"},
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Conté 18 suscripciones."},
        ]
        dec_idx = {"i": 0}
        seen_uia_flags: list[bool] = []

        def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            seen_uia_flags.append(kw.get("uia_controls") is not None)
            out = scripted[min(dec_idx["i"], len(scripted) - 1)]
            dec_idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v88_uia",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={"goal": "Contar suscripciones en Gmail", "speed": "turbo", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.output["status"] == "completed"
        # UIA queried on step 1 and step 4 (title changed), skipped on steps 2 & 3 (repeated scroll on same title)
        assert len(uia_calls) == 2
        assert decisions == [True]
        assert seen_uia_flags == [True, False, False, True]
    finally:
        rt.shutdown()


def test_single_flight_preemption_supersedes_older_run_and_preserves_newer_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v88_preempt"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    try:
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": True,
                "window_title": "Gmail - Google Chrome",
            },
        )

        op_reg = rt.registry.get("operate_screen_and_web")
        assert op_reg is not None
        op_fn = op_reg.handler

        run1_step2_entered = threading.Event()
        release_run1 = threading.Event()
        orig_decide = vis_mod.decide_next_visual_step
        executed_clicks: list[str] = []

        def _sync_decide(*a: Any, **kw: Any) -> dict[str, Any]:
            goal_arg = str(a[3] if len(a) > 3 else kw.get("goal") or "")
            step_idx = int(kw.get("step_index") or 1)
            if "TAREA_VIEJA" in goal_arg and step_idx == 2:
                run1_step2_entered.set()
                release_run1.wait(timeout=3.0)
            return orig_decide(*a, **kw)

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _sync_decide)
        monkeypatch.setattr(
            vis_mod,
            "perform_click_at",
            lambda *_a, **kw: executed_clicks.append(str(kw.get("label") or "")) or (500, 500),
        )

        run1_result: dict[str, Any] = {}

        def _run1() -> None:
            run1_result["out"] = op_fn(
                {
                    "goal": "TAREA_VIEJA lenta",
                    "dry_run": True,
                    "live_overlay": True,
                    "override_steps": [
                        {"status": "continue", "action": "click", "x_norm": 400, "y_norm": 400, "element_label": "Viejo 1"},
                        {"status": "continue", "action": "click", "x_norm": 600, "y_norm": 600, "element_label": "Viejo 2"},
                        {"status": "completed", "action": "done"},
                    ],
                }
            )

        t1 = threading.Thread(target=_run1, daemon=True)
        t1.start()
        assert run1_step2_entered.wait(timeout=3.0)
        # Step 1 showed live overlay for run #1
        assert any(ev.get("action") == "show" for ev in guidance_events)

        # Launch newer run #2 concurrently while run #1 is blocked in step 2 Vision call
        out2 = op_fn(
            {
                "goal": "TAREA_NUEVA prioritaria",
                "dry_run": True,
                "live_overlay": False,
                "override_steps": [
                    {"status": "completed", "action": "done", "thought": "Nueva tarea completada."},
                ],
            }
        )
        assert out2["ok"] is True and out2["status"] == "completed"
        clear_count_before = sum(1 for ev in guidance_events if ev.get("action") == "clear")

        # Now unblock run #1 -> must immediately exit with status='superseded', can_resume=False,
        # without executing step 2 and without clearing the newer run's guidance overlay!
        release_run1.set()
        t1.join(timeout=3.0)
        assert not t1.is_alive()

        out1 = run1_result["out"]
        assert out1["ok"] is True
        assert out1["status"] == "superseded"
        assert out1["can_resume"] is False
        assert out1["steps_completed"] == 1
        assert executed_clicks == []
        clear_count_after = sum(1 for ev in guidance_events if ev.get("action") == "clear")
        assert clear_count_after == clear_count_before
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_prompt_scroll_count_guidance_and_default_max_steps_12(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_prompts: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        captured_prompts.append(json["input"][0]["content"][1]["text"])
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "continue", "action": "scroll_down", "x_norm": 550, "y_norm": 500, "scroll_amount": 720, "thought": "Van 8 suscripciones hasta ahora"}',
                            }
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    step = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "Cuenta cuántas suscripciones tengo en Gmail",
        api_key="test-key",
        window_title="Gestionar suscripciones - Gmail - Google Chrome",
        history=[
            {
                "step": 1,
                "action": "scroll_down",
                "element_label": "Lista",
                "screen_changed": True,
                "thought": "Llevo 5 suscripciones vistas hasta Medium",
            }
        ],
    )
    assert step["ok"] is True and step["action"] == "scroll_down" and step["scroll_amount"] == 720
    prompt = captured_prompts[0]
    assert "x_norm, y_norm" in prompt
    assert "page_down" in prompt and "page_up" in prompt
    assert "600" in prompt and "960" in prompt
    assert "Llevo 5 suscripciones vistas hasta Medium" in prompt
    assert "UNA SOLA VENTANA" in prompt and "navigate_tab" in prompt

    # Verify default max_steps is 12 (runs 12 steps when omitted) and clamps >20 to 20
    rt = build_runtime(_isolated_repo(tmp_path, "v88_max_steps"), offline=True)
    try:
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": True,
                "window_title": "Gmail - Google Chrome",
            },
        )
        steps_15 = [
            {"status": "continue", "action": "scroll_down", "x_norm": 500, "y_norm": 500, "element_label": f"S{i}"}
            for i in range(15)
        ]
        res_def, _, _ = rt.executor.execute_step(
            task_id="t_v88_ms1",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={"goal": "Recorrer lista larga", "dry_run": True, "override_steps": steps_15},
            mode=OperatingMode.OPERATOR,
        )
        assert res_def.ok and res_def.output["status"] == "in_progress"
        assert res_def.output["steps_completed"] == 12

        steps_25 = [
            {"status": "continue", "action": "scroll_down", "x_norm": 500, "y_norm": 500, "element_label": f"S{i}"}
            for i in range(25)
        ]
        res_cap, _, _ = rt.executor.execute_step(
            task_id="t_v88_ms2",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={"goal": "Recorrer lista muy larga", "dry_run": True, "max_steps": 50, "override_steps": steps_25},
            mode=OperatingMode.OPERATOR,
        )
        assert res_cap.ok and res_cap.output["status"] == "in_progress"
        assert res_cap.output["steps_completed"] == 20
    finally:
        rt.shutdown()


@pytest.mark.parametrize("mode,ok,expected_flags",[
    ("normal",True,[MOUSEEVENTF_LEFTDOWN,MOUSEEVENTF_LEFTUP]),
    ("initial_user_move",False,[]),
    ("button_already_held",False,[]),
    ("user_move_during_drag",False,[MOUSEEVENTF_LEFTDOWN,MOUSEEVENTF_LEFTUP]),
    ("path_obscured",False,[]),
    ("cancel_during_drag",False,[MOUSEEVENTF_LEFTDOWN,MOUSEEVENTF_LEFTUP]),
])
def test_strict_drag_releases_and_stops_on_pointer_interference(monkeypatch,mode,ok,expected_flags):
    if win_mod.os.name!="nt":
        pytest.skip("Win32 fake")
    pos=[10,20]
    flags=[]
    state={"moves":0,"held":False}
    class Fake:
        def GetCursorPos(self,p):
            p._obj.x,p._obj.y=pos
            return True
        def SetCursorPos(self,x,y):
            state["moves"]+=1
            pos[:]=[int(x),int(y)]
            return True
        def GetAsyncKeyState(self,key):
            return 0x8000 if key==1 and (state["held"] or mode=="button_already_held") else 0
        def GetSystemMetrics(self,n):
            return {76:0,77:0,78:1000,79:1000}[n]
        def SendInput(self,count,inp,size):
            packet=inp._obj.union.mi
            flag=int(packet.dwFlags)
            if flag in (MOUSEEVENTF_LEFTDOWN,MOUSEEVENTF_LEFTUP):
                flags.append(flag)
                state["held"]=flag==MOUSEEVENTF_LEFTDOWN
            else:
                assert flag==0x0001|0x4000|0x8000 and state["held"]
                state["moves"]+=1
                pos[:]=[round(packet.dx*999/65535),round(packet.dy*999/65535)]
            return 1
    monkeypatch.setattr(win_mod.ctypes,"windll",SimpleNamespace(user32=Fake()),raising=False)
    monkeypatch.setattr(win_mod,"_ensure_dpi_awareness",lambda:None)
    def sleep(_seconds):
        if mode=="user_move_during_drag" and state["held"] and state["moves"]>=1:
            pos[0]+=20
    monkeypatch.setattr(win_mod.time,"sleep",sleep)
    def guard(x,y):
        assert not state["held"],"Native hit-test must never run while holding mouse"
        return not (mode=="path_obscured" and 200<y<400)
    if mode=="initial_user_move":
        pos[0]+=20
    class Bus:
        def publish(self, *_args):
            assert not state["held"], "No GUI callback while the button is held"
    with win_mod.visual_input_cancel_scope(lambda:mode=="cancel_during_drag" and state["held"] and state["moves"]>=1):
        result=perform_drag_drop(100,500,100,100,steps=24,duration_s=.48,strict_pointer=True,expected_start=(10,20),point_guard=guard,event_bus=Bus())
    assert (result==(100,100)) is ok
    assert flags==expected_flags and not state["held"]


def test_strict_drag_watchdog_releases_if_native_move_blocks(monkeypatch):
    import threading
    if win_mod.os.name != "nt":
        pytest.skip("Win32 fake")
    pos=[10,20]
    flags=[]
    state={"held":False}
    released=threading.Event()
    class Fake:
        def GetCursorPos(self,p):
            p._obj.x,p._obj.y=pos
            return True
        def SetCursorPos(self,x,y):
            pos[:]=[int(x),int(y)]
            return True
        def GetSystemMetrics(self,n):
            return {76:0,77:0,78:1000,79:1000}[n]
        def GetAsyncKeyState(self,key):
            return 0x8000 if key==1 and state["held"] else 0
        def SendInput(self,count,inp,size):
            flag=int(inp._obj.union.mi.dwFlags)
            if flag==MOUSEEVENTF_LEFTDOWN:
                flags.append(flag)
                state["held"]=True
            elif flag==MOUSEEVENTF_LEFTUP:
                flags.append(flag)
                state["held"]=False
                released.set()
            else:
                assert released.wait(timeout=3),"Watchdog did not release held button"
            return 1
    monkeypatch.setattr(win_mod.ctypes,"windll",SimpleNamespace(user32=Fake()),raising=False)
    monkeypatch.setattr(win_mod,"_ensure_dpi_awareness",lambda:None)
    start=win_mod.time.perf_counter()
    result=perform_drag_drop(100,500,100,100,steps=24,duration_s=.48,strict_pointer=True,expected_start=(10,20),point_guard=lambda *_:True)
    elapsed=win_mod.time.perf_counter()-start
    assert result==(-1,-1) and flags==[MOUSEEVENTF_LEFTDOWN,MOUSEEVENTF_LEFTUP] and not state["held"]
    assert elapsed<2.7
