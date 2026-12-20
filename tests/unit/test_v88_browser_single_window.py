from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.browser as browser_mod
from jarvis.tools.registry import InMemoryToolRegistry


def _make_browser_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[list[str]]]:
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    spawned_cmds: list[list[str]] = []
    browser_mod.clear_recent_browser_opens()
    monkeypatch.setattr(browser_mod, "CHROME_EXE", fake_chrome)
    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        browser_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: spawned_cmds.append(list(cmd)) or SimpleNamespace(pid=51515),
    )
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)
    spec = reg.get("open_browser_url")
    assert spec is not None
    return spec, spawned_cmds


def test_existing_chrome_window_reused_via_ctrl_t_with_zero_popen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []

    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 7788)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 7788)

    try:
        res = spec.handler({"url": "https://mail.google.com"})
        assert res["opened"] == "https://mail.google.com"
        assert res["reused_window"] is True
        assert res["focused"] is True
        assert res["pid"] == 7788
        assert res["deduplicated"] is False
        assert res["tab_mode"] == "new_tab_same_window"
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+t", "enter"]
        assert pasted == ["https://mail.google.com"]

        ver = spec.verifier({"url": "https://mail.google.com"}, res)
        assert ver.verified is True
        assert ver.evidence["reused_window"] is True
    finally:
        browser_mod.clear_recent_browser_opens()


@pytest.mark.parametrize(
    "blank_title",
    [
        "Nueva pestaña - Google Chrome",
        "New Tab - Google Chrome",
    ],
)
def test_blank_new_tab_reused_in_place_via_ctrl_l(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank_title: str,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []

    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: blank_title)
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 9901)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 9901)

    try:
        res = spec.handler({"url": "gmail"})
        assert res["opened"] == "https://mail.google.com"
        assert res["reused_window"] is True
        assert res["focused"] is True
        assert res["pid"] == 9901
        assert res["tab_mode"] == "reused_blank_tab"
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+l", "enter"]
        assert pasted == ["https://mail.google.com"]

        ver = spec.verifier({"url": "gmail"}, res)
        assert ver.verified is True
    finally:
        browser_mod.clear_recent_browser_opens()


def test_explicit_profile_hint_still_launches_with_profile_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    reuse_calls: list[str] = []

    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(
        browser_mod,
        "_open_url_in_existing_chrome_window",
        lambda url: reuse_calls.append(url) or {"reused_window": True, "focused": True, "pid": 111},
    )
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 51515)

    try:
        res = spec.handler({"url": "https://mail.google.com", "profile_hint": "chanchito"})
        assert res["reused_window"] is False
        assert res["profile_directory"] == "Profile 1"
        assert reuse_calls == []
        assert len(spawned_cmds) == 1
        assert "--profile-directory=Profile 1" in spawned_cmds[0]
        assert spawned_cmds[0][-1] == "https://mail.google.com"

        ver = spec.verifier({"url": "https://mail.google.com", "profile_hint": "chanchito"}, res)
        assert ver.verified is True
    finally:
        browser_mod.clear_recent_browser_opens()


def test_no_chrome_window_open_falls_back_to_popen_and_reuse_false_bypasses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 51515)

    try:
        # 1. No visible Chrome window -> fallback to Popen
        monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: False)
        res1 = spec.handler({"url": "https://github.com"})
        assert res1["reused_window"] is False
        assert res1["pid"] == 51515
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][-1] == "https://github.com"
        assert spec.verifier({"url": "https://github.com"}, res1).verified is True

        # 2. Chrome open, but reuse_window=False -> launch via Popen
        monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
        res2 = spec.handler({"url": "https://openai.com", "reuse_window": False})
        assert res2["reused_window"] is False
        assert len(spawned_cmds) == 2
        assert spawned_cmds[1][-1] == "https://openai.com"

        # 3. Chrome open, but tab reuse fails -> graceful fallback to Popen
        monkeypatch.setattr(
            browser_mod,
            "_open_url_in_existing_chrome_window",
            lambda _url: {"reused_window": False, "focused": False, "pid": 0},
        )
        res3 = spec.handler({"url": "https://anthropic.com"})
        assert res3["reused_window"] is False
        assert len(spawned_cmds) == 3
        assert spawned_cmds[2][-1] == "https://anthropic.com"
    finally:
        browser_mod.clear_recent_browser_opens()


def test_deduplication_and_verify_browser_open_with_reused_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []

    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "Inbox - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    # Simulate pid=0 and no psutil chrome matches to verify reused_window+focused passes verifier cleanly
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 0)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda _pid: False)
    monkeypatch.setattr(browser_mod.psutil, "process_iter", lambda _attrs=None: [])

    try:
        res1 = spec.handler({"url": "https://www.mail.google.com/"})
        assert res1["deduplicated"] is False
        assert res1["reused_window"] is True
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+t", "enter"]
        assert spec.verifier({"url": "https://www.mail.google.com/"}, res1).verified is True

        # Rapid duplicate call must deduplicate without opening another tab or spawning Chrome
        res2 = spec.handler({"url": "https://mail.google.com"})
        assert res2["deduplicated"] is True
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+t", "enter"]
        assert spec.verifier({"url": "https://mail.google.com"}, res2).verified is True

        # force_reopen=True bypasses deduplication and opens cleanly in the same window
        res3 = spec.handler({"url": "https://mail.google.com", "force_reopen": True})
        assert res3["deduplicated"] is False
        assert res3["reused_window"] is True
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+t", "enter", "ctrl+t", "enter"]

        # Unfocused failure with no Chrome running returns verified=False
        bad_ver = spec.verifier({}, {"opened": "https://mail.google.com", "pid": 0, "reused_window": False, "focused": False})
        assert bad_ver.verified is False
    finally:
        browser_mod.clear_recent_browser_opens()


def test_is_chrome_window_open_inspects_visible_win32_windows_without_launching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Win32 EnumWindows test runs on Windows")

    windows: list[tuple[int, str]] = [
        (100, "Bloc de notas"),
        (200, "Gmail - Google Chrome"),
    ]
    title_map = dict(windows)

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

        def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: Any) -> int:
            pid_ptr._obj.value = 4321 if hwnd == 200 else 1111
            return 1

    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=_FakeUser32()), raising=False)
    assert browser_mod._is_chrome_window_open() is True
    assert browser_mod._find_visible_chrome_hwnd_and_pid() == (200, 4321, "Gmail - Google Chrome")

    # Without Chrome visible -> returns False
    windows[:] = [(100, "Bloc de notas"), (300, "Terminal")]
    title_map.clear()
    title_map.update(windows)
    assert browser_mod._is_chrome_window_open() is False
    assert browser_mod._find_visible_chrome_hwnd_and_pid() == (0, 0, "")
