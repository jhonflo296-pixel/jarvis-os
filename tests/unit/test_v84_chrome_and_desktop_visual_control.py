from __future__ import annotations

import ctypes
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.browser as browser_mod
import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.visual_agent import (
    _VALID_OPERATOR_ACTIONS,
    _focus_target_environment,
    decide_next_visual_step,
    parse_visual_operator_step,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v84") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_fake_capture(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    window_title: str = "ChatGPT",
    screen_changed: bool = True,
) -> None:
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **_kw: {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fake-jpeg-1080p",
            "screen_changed": screen_changed,
            "window_title": window_title,
        },
    )


def test_focus_chrome_foreground_prioritizes_title_hint_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Win32 EnumWindows test runs on Windows")

    windows = [
        (101, "ChatGPT"),
        (202, "Nueva pestaña - Google Chrome"),
        (303, "Cloudflare Dashboard - Google Chrome"),
        (404, "Bloc de notas"),
    ]
    title_map = dict(windows)
    focused_hwnds: list[int] = []
    restored_hwnds: list[int] = []

    class _FakeUser32:
        def IsWindowVisible(self, hwnd: int) -> bool:
            return hwnd in title_map

        def GetWindowTextLengthW(self, hwnd: int) -> int:
            return len(title_map.get(hwnd, ""))

        def GetWindowTextW(self, hwnd: int, buf: Any, _n: int) -> int:
            txt = title_map.get(hwnd, "")
            buf.value = txt
            return len(txt)

        def EnumWindows(self, cb: Any, lp: int) -> bool:
            for hwnd, _title in windows:
                if not cb(hwnd, lp):
                    break
            return True

        def IsIconic(self, hwnd: int) -> bool:
            return hwnd == 303

        def ShowWindow(self, hwnd: int, _cmd: int) -> bool:
            restored_hwnds.append(hwnd)
            return True

        def keybd_event(self, *_a: Any) -> None:
            return None

        def SetForegroundWindow(self, hwnd: int) -> bool:
            focused_hwnds.append(hwnd)
            return True

    fake_u32 = _FakeUser32()
    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=fake_u32), raising=False)
    # Use direct Python callable wrapper when ctypes.WINFUNCTYPE passes int through c_void_p
    assert ctypes.c_void_p is not None

    assert browser_mod.focus_chrome_foreground(title_hint="cloudflare") is True
    assert focused_hwnds[-1] == 303
    assert restored_hwnds == [303]

    # Non-matching hint falls back to the first visible Chrome window (never desktop ChatGPT)
    assert browser_mod.focus_chrome_foreground(title_hint="ChatGPT") is True
    assert focused_hwnds[-1] == 202

    # Backwards compatible zero-argument call focuses first Chrome window
    assert browser_mod.focus_chrome_foreground() is True
    assert focused_hwnds[-1] == 202

    # No Chrome windows visible returns False
    windows[:] = [(101, "ChatGPT"), (404, "Bloc de notas")]
    title_map.clear()
    title_map.update(windows)
    assert browser_mod.focus_chrome_foreground(title_hint="ChatGPT") is False


def test_control_chrome_tabs_navigate_and_goto_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v84_tabs"), offline=True)
    try:
        focus_calls: list[str] = []
        combos: list[str] = []
        pasted: list[tuple[str, bool, bool]] = []
        popens: list[Any] = []
        clicks: list[tuple[int, int]] = []
        call_order: list[str] = []

        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": focus_calls.append(title_hint) or call_order.append(f"focus:{title_hint}") or True)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda combo: combos.append(combo) or True)
        monkeypatch.setattr(
            vis_mod,
            "_paste_or_type_text",
            lambda text, *, replace_text=False, prefer_paste=False: pasted.append((text, replace_text, prefer_paste)) or "clipboard_ctrl_v",
        )
        monkeypatch.setattr(vis_mod.subprocess, "Popen", lambda *a, **kw: popens.append((a, kw)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            vis_mod,
            "perform_click_at",
            lambda x, y, **_kw: clicks.append((x, y)) or (x, y),
        )

        # 1. Invalid schemes / missing URL rejected even in dry_run
        for bad_url in ("javascript:alert(1)", "file:///C:/Windows/win.ini", "data:text/html,hi", ""):
            res_bad, _, _ = rt.executor.execute_step(
                task_id="t_nav_bad",
                step_id="s1",
                correlation_id="c1",
                tool_name="control_chrome_tabs",
                arguments={"action": "navigate", "url": bad_url, "dry_run": True},
                mode=OperatingMode.OPERATOR,
            )
            assert res_bad.ok is False
            assert focus_calls == []
            assert combos == []
            assert popens == []

        # 2. Valid dry_run navigate validates & resolves URL without touching Win32 or spawning windows
        res_dry, _, _ = rt.executor.execute_step(
            task_id="t_nav_dry",
            step_id="s1",
            correlation_id="c2",
            tool_name="control_chrome_tabs",
            arguments={"action": "navigate", "url": "together.ai", "dry_run": True},
            mode=OperatingMode.OPERATOR,
        )
        assert res_dry.ok and res_dry.verified
        assert res_dry.output["action"] == "navigate"
        assert res_dry.output["url"] == "https://together.ai"
        assert res_dry.output["dry_run"] is True
        assert focus_calls == []
        assert combos == []
        assert pasted == []
        assert popens == []

        # 3. Live navigate focuses Chrome, sends ctrl+l, pastes URL with prefer_paste=True, presses enter
        _make_fake_capture(monkeypatch, rt, window_title="ChatGPT - Google Chrome")
        res_live, _, _ = rt.executor.execute_step(
            task_id="t_nav_live",
            step_id="s1",
            correlation_id="c3",
            tool_name="control_chrome_tabs",
            arguments={"action": "navigate", "url": "https://chatgpt.com", "tab_hint": "ChatGPT", "dry_run": False},
            mode=OperatingMode.OPERATOR,
        )
        assert res_live.ok and res_live.verified
        assert res_live.output["url"] == "https://chatgpt.com"
        assert focus_calls == ["ChatGPT"]
        assert combos == ["ctrl+l", "enter"]
        assert pasted == [("https://chatgpt.com", False, True)]
        assert popens == []

        # 4. action='goto' focuses Chrome with title_hint BEFORE screen capture
        focus_calls.clear()
        call_order.clear()
        monkeypatch.setattr(
            rt.capture,
            "capture_screen",
            lambda **_kw: call_order.append("capture") or {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake-jpeg",
                "screen_changed": True,
                "window_title": "Binance - Google Chrome",
            },
        )
        res_goto, _, _ = rt.executor.execute_step(
            task_id="t_goto",
            step_id="s1",
            correlation_id="c4",
            tool_name="control_chrome_tabs",
            arguments={
                "action": "goto",
                "tab_hint": "Binance",
                "dry_run": False,
                "grounding_override": {"found": True, "x_norm": 400, "y_norm": 30, "element_label": "Binance"},
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_goto.ok and res_goto.verified
        assert focus_calls == ["Binance"]
        assert call_order[0] == "focus:Binance"
        assert "capture" in call_order[1:]
        assert clicks == [(768, 32)]
    finally:
        rt.shutdown()


def test_focus_target_environment_dual_desktop_and_chrome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Win32 focus test runs on Windows")

    chrome_focuses: list[str] = []
    hwnd_focuses: list[int] = []
    popens: list[list[str]] = []
    startfiles: list[str] = []

    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda title_hint="": chrome_focuses.append(title_hint) or True)
    monkeypatch.setattr(vis_mod, "_focus_hwnd_win32", lambda hwnd: hwnd_focuses.append(hwnd) or True)
    monkeypatch.setattr(vis_mod.subprocess, "Popen", lambda cmd, shell=False: popens.append(list(cmd)) or SimpleNamespace(pid=1234))
    monkeypatch.setattr(vis_mod.os, "startfile", lambda p: startfiles.append(str(p)), raising=False)
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

    # Existing native window -> focuses HWND, never touches Chrome
    monkeypatch.setattr(vis_mod, "_enum_visible_windows", lambda: [{"hwnd": 555, "title": "ChatGPT"}])
    res_win = _focus_target_environment(target_app="ChatGPT", focus_browser=True, dry_run=False)
    assert res_win["ok"] is True
    assert res_win["mode"] == "focused_desktop_window"
    assert hwnd_focuses == [555]
    assert chrome_focuses == []

    # Closed desktop appx -> launches via explorer.exe shell:AppsFolder\<id>, never touches Chrome
    monkeypatch.setattr(vis_mod, "_enum_visible_windows", lambda: [{"hwnd": 111, "title": "Google - Google Chrome"}])
    monkeypatch.setattr(
        vis_mod,
        "_resolve_installed_app_launch_target",
        lambda name: ("appx", "OpenAI.Codex_2p2nqsd0c76g0!App") if name == "ChatGPT" else ("lnk", r"C:\Users\Public\Desktop\Word.lnk"),
    )
    res_appx = _focus_target_environment(target_app="ChatGPT", dry_run=False)
    assert res_appx["ok"] is True
    assert res_appx["target_kind"] == "appx"
    assert popens == [["explorer.exe", "shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!App"]]
    assert chrome_focuses == []

    res_lnk = _focus_target_environment(target_app="Word", dry_run=False)
    assert res_lnk["ok"] is True and res_lnk["target_kind"] == "lnk"
    assert startfiles == [r"C:\Users\Public\Desktop\Word.lnk"]
    assert chrome_focuses == []

    # Browser focus with title_hint routes to focus_chrome_foreground(title_hint=...)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "ChatGPT")
    res_br = _focus_target_environment(focus_browser=True, browser_title_hint="Cloudflare", dry_run=False)
    assert res_br["ok"] is True
    assert chrome_focuses == ["Cloudflare"]


def test_operate_screen_and_web_desktop_target_app_never_focuses_chrome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v84_desktop"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: "ChatGPT" in title and "Codex" not in title and bool(hwnd_focus_calls) and not chrome_focus_calls)
    try:
        spec = rt.registry.get_spec("operate_screen_and_web")
        assert spec is not None
        assert spec.parameters_schema.get("target_app") == "string"

        chrome_focus_calls: list[Any] = []
        hwnd_focus_calls: list[int] = []
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *a, **kw: chrome_focus_calls.append((a, kw)) or True)
        monkeypatch.setattr(vis_mod, "_enum_visible_windows", lambda: [{"hwnd": 888, "title": "ChatGPT"}])
        monkeypatch.setattr(vis_mod, "_focus_hwnd_win32", lambda hwnd: hwnd_focus_calls.append(hwnd) or True)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (x, y))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
        _make_fake_capture(monkeypatch, rt, window_title="ChatGPT")

        # 1. Pause with target_app='ChatGPT' keeps target_app and NEVER calls focus_chrome_foreground
        res_pause, _, _ = rt.executor.execute_step(
            task_id="t_v84_desk_pause",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Escribe un prompt en la aplicación de escritorio de ChatGPT sin abrir Google Chrome",
                "target_app": "ChatGPT",
                "dry_run": False,
                "max_steps": 4,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 400, "y_norm": 850, "element_label": "Prompt", "thought": "Enfocar caja"},
                    {
                        "status": "awaiting_user_input",
                        "blocker_type": "login_required",
                        "user_action_prompt": "Inicia sesión en la app ChatGPT y dime 'listo'.",
                    },
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_pause.ok and res_pause.verified
        assert res_pause.output["status"] == "awaiting_user_input"
        assert res_pause.output["target_app"] == "ChatGPT"
        assert chrome_focus_calls == []
        if vis_mod.os.name == "nt":
            assert hwnd_focus_calls == [888]

        # 2. Resume inherits target_app='ChatGPT', completes cleanly, still NEVER focuses Chrome
        res_done, _, _ = rt.executor.execute_step(
            task_id="t_v84_desk_resume",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "action": "resume",
                "resume_note": "Listo",
                "dry_run": False,
                "override_steps": [
                    {"status": "completed", "action": "done", "thought": "Operado dentro de la app ChatGPT."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_done.ok and res_done.verified
        assert res_done.output["status"] == "completed"
        assert res_done.output["target_app"] == "ChatGPT"
        assert chrome_focus_calls == []

        # 3. Progress state (max_steps exhausted) includes target_app='ChatGPT'
        res_prog, _, _ = rt.executor.execute_step(
            task_id="t_v84_desk_prog",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Trabajar en la ventana independiente de Codex",
                "target_app": "ChatGPT",
                "dry_run": True,
                "max_steps": 1,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Nuevo chat"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_prog.ok and res_prog.output["status"] == "in_progress"
        assert res_prog.output["target_app"] == "ChatGPT"
        assert chrome_focus_calls == []

        # 4. Desktop goal hint without target_app prevents 'sin abrir Google Chrome' from focusing Chrome
        res_hint, _, _ = rt.executor.execute_step(
            task_id="t_v84_hint",
            step_id="s1",
            correlation_id="c3",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Haz clic en nuevo chat en Codex sin abrir Google Chrome",
                "dry_run": False,
                "override_steps": [{"status": "completed", "action": "done", "thought": "Listo en Codex."}],
            },
            mode=OperatingMode.OPERATOR,
        )
        # The capture still belongs to ChatGPT. A claimed Codex action is not proof.
        assert not res_hint.ok and not res_hint.verified
        assert res_hint.output["status"] == "unverified"
        assert chrome_focus_calls == []

        # 5. interact_with_screen with target_app='ChatGPT' also avoids Chrome
        res_int, _, _ = rt.executor.execute_step(
            task_id="t_v84_int",
            step_id="s1",
            correlation_id="c4",
            tool_name="interact_with_screen",
            arguments={
                "goal": "Clic en enviar",
                "target_description": "Botón enviar",
                "target_app": "ChatGPT",
                "focus_browser": True,
                "dry_run": False,
                "grounding_override": {"found": True, "x_norm": 800, "y_norm": 900, "element_label": "Enviar"},
            },
            mode=OperatingMode.OPERATOR,
        )
        # The static capture provides no evidence of delivery.
        assert not res_int.ok and not res_int.verified
        assert res_int.output["target_app"] == "ChatGPT"
        assert res_int.output["status"] == "unverified"
        assert chrome_focus_calls == []
        assert decisions == [True, False]
    finally:
        rt.shutdown()


def test_operate_screen_and_web_mixed_open_app_navigate_tab_click_done_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "open_app" in _VALID_OPERATOR_ACTIONS
    assert "navigate_tab" in _VALID_OPERATOR_ACTIONS

    parsed_app = parse_visual_operator_step(
        {"status": "continue", "action": "open_app", "app_name": "ChatGPT", "thought": "Abrir app"},
        1920,
        1080,
    )
    assert parsed_app["ok"] is True
    assert parsed_app["action"] == "open_app"
    assert parsed_app["app_name"] == "ChatGPT"

    parsed_nav = parse_visual_operator_step(
        {"status": "continue", "action": "navigate_tab", "url": "https://claude.ai", "thought": "Navegar"},
        1920,
        1080,
    )
    assert parsed_nav["ok"] is True
    assert parsed_nav["action"] == "navigate_tab"
    assert parsed_nav["url"] == "https://claude.ai"

    # Credential/CAPTCHA guard remains intact on decide_next_visual_step
    guarded = decide_next_visual_step(
        b"",
        1920,
        1080,
        "Entrar a cuenta",
        api_key="",
        override_result={
            "status": "continue",
            "action": "type_text",
            "x_norm": 500,
            "y_norm": 500,
            "element_label": "Contraseña",
            "text": "secret",
        },
    )
    assert guarded["status"] == "awaiting_user_input"
    assert guarded["blocker_type"] == "credentials_required"

    rt = build_runtime(_isolated_repo(tmp_path, "v84_mixed"), offline=True)
    events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.cursor", lambda _t, p: events.append(p))
    try:
        _make_fake_capture(monkeypatch, rt, window_title="ChatGPT", screen_changed=True)
        win32_calls: list[str] = []
        monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *a, **kw: win32_calls.append("chrome") or True)
        monkeypatch.setattr(vis_mod, "_focus_hwnd_win32", lambda _h: win32_calls.append("hwnd") or True)
        monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: win32_calls.append(f"vk:{c}") or True)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda *_a, **_kw: win32_calls.append("click") or (0, 0))
        monkeypatch.setattr(vis_mod.subprocess, "Popen", lambda *a, **kw: win32_calls.append("popen"))

        res_mixed, _, _ = rt.executor.execute_step(
            task_id="t_v84_mixed",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abrir ChatGPT en escritorio, luego navegar pestaña a claude.ai y hacer clic",
                "dry_run": True,
                "max_steps": 6,
                "override_steps": [
                    {"status": "continue", "action": "open_app", "app_name": "ChatGPT", "thought": "Abrir ChatGPT"},
                    {"status": "continue", "action": "navigate_tab", "url": "https://claude.ai", "thought": "Ir a Claude en pestaña"},
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Prompt", "thought": "Clic"},
                    {"status": "completed", "action": "done", "thought": "Flujo mixto completado."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_mixed.ok and res_mixed.verified
        out = res_mixed.output
        assert out["status"] == "completed"
        assert out["steps_completed"] == 3
        assert [s["action"] for s in out["steps_log"]] == ["open_app", "navigate_tab", "click"]
        assert out["steps_log"][0]["app_name"] == "ChatGPT"
        assert out["steps_log"][1]["url"] == "https://claude.ai"
        assert win32_calls == []
        assert events[-1]["state"] == "idle"

        # navigate_tab in override_steps still rejects javascript: even with dry_run=True
        res_bad_nav, _, _ = rt.executor.execute_step(
            task_id="t_v84_bad_nav",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Probar bloqueo XSS en navigate_tab",
                "dry_run": True,
                "max_steps": 2,
                "override_steps": [
                    {"status": "continue", "action": "navigate_tab", "url": "javascript:alert(1)", "thought": "XSS"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_bad_nav.ok is False
        assert res_bad_nav.error is not None
        assert "http/https" in res_bad_nav.error.message.lower()

        # decide_next_visual_step HTTP prompt exposes open_app, navigate_tab, and target_app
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
                                    "text": '{"status": "continue", "action": "open_app", "app_name": "ChatGPT", "thought": "Abrir app"}',
                                }
                            ],
                        }
                    ]
                },
            )

        monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
        res_http = decide_next_visual_step(
            b"fake-img",
            1920,
            1080,
            "Abrir ChatGPT y navegar",
            api_key="test-key",
            target_app="ChatGPT",
        )
        assert res_http["ok"] is True
        assert res_http["action"] == "open_app"
        assert res_http["app_name"] == "ChatGPT"
        assert captured_prompts
        assert "open_app" in captured_prompts[0]
        assert "navigate_tab" in captured_prompts[0]
        assert "ChatGPT" in captured_prompts[0]
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()
