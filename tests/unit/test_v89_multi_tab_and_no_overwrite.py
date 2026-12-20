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
    browser_mod.reset_browser_open_state()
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


def test_open_browser_url_schema_exposes_urls_array(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec, _spawned = _make_browser_spec(tmp_path, monkeypatch)
    assert spec.spec.parameters_schema.get("urls") == "array"


def test_sequential_opens_within_cooldown_never_overwrite_loading_blank_tab(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []
    clock = {"now": 100.0}

    monkeypatch.setattr(browser_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    # Simulate real bug: YouTube is still loading, so Chrome title stays "Nueva pestaña - Google Chrome"
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "Nueva pestaña - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 7788)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 7788)

    try:
        # 1st site (YouTube) at t=100.0 reuses the blank New Tab via Ctrl+L
        res1 = spec.handler({"url": "youtube"})
        assert res1["opened"] == "https://www.youtube.com"
        assert res1["tab_mode"] == "reused_blank_tab"
        assert hotkeys == ["ctrl+l", "enter"]
        assert pasted == ["https://www.youtube.com"]
        assert browser_mod._LAST_BLANK_TAB_REUSE_TS == 100.0

        # 2nd site (Facebook) 0.2s later while title is STILL "Nueva pestaña" MUST use Ctrl+T (never Ctrl+L!)
        clock["now"] = 100.2
        res2 = spec.handler({"url": "facebook"})
        assert res2["opened"] == "https://www.facebook.com"
        assert res2["tab_mode"] == "new_tab_same_window"
        assert hotkeys == ["ctrl+l", "enter", "ctrl+t", "enter"]
        assert pasted == ["https://www.youtube.com", "https://www.facebook.com"]

        # 3rd site (X) 0.4s later also uses Ctrl+T
        clock["now"] = 100.4
        res3 = spec.handler({"url": "x"})
        assert res3["opened"] == "https://x.com/messages"
        assert res3["tab_mode"] == "new_tab_same_window"
        assert hotkeys == ["ctrl+l", "enter", "ctrl+t", "enter", "ctrl+t", "enter"]
        assert pasted == [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com/messages",
        ]
        assert spawned_cmds == []

        # Once cooldown (>= 4.0s) has elapsed, a genuine blank New Tab may be reused via Ctrl+L again
        clock["now"] = 104.5
        res4 = spec.handler({"url": "github"})
        assert res4["opened"] == "https://github.com"
        assert res4["tab_mode"] == "reused_blank_tab"
        assert hotkeys[-2:] == ["ctrl+l", "enter"]
        assert browser_mod._LAST_BLANK_TAB_REUSE_TS == 104.5

        # reset_browser_open_state clears both cooldown timestamp and recent-open cache
        browser_mod.reset_browser_open_state()
        assert browser_mod._LAST_BLANK_TAB_REUSE_TS == 0.0
        assert browser_mod._RECENT_BROWSER_OPENS == {}
    finally:
        browser_mod.reset_browser_open_state()


def test_allow_blank_reuse_false_always_opens_fresh_tab_via_ctrl_t(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    browser_mod.reset_browser_open_state()
    hotkeys: list[str] = []
    pasted: list[str] = []

    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "New Tab - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 8811)

    try:
        res = browser_mod._open_url_in_existing_chrome_window(
            "https://www.facebook.com",
            allow_blank_reuse=False,
        )
        assert res["reused_window"] is True
        assert res["tab_mode"] == "new_tab_same_window"
        assert hotkeys == ["ctrl+t", "enter"]
        assert pasted == ["https://www.facebook.com"]
        assert browser_mod._LAST_BLANK_TAB_REUSE_TS == 0.0
    finally:
        browser_mod.reset_browser_open_state()


def test_batch_urls_with_chrome_already_open_on_active_page_opens_all_3_via_ctrl_t_zero_popen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []
    sleeps: list[float] = []
    focus_calls = 0

    def _fake_focus(title_hint: str = "") -> bool:
        nonlocal focus_calls
        focus_calls += 1
        return True

    monkeypatch.setattr(browser_mod.time, "sleep", lambda s: sleeps.append(float(s)))
    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", _fake_focus)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "Gmail - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 0)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda _pid: False)
    monkeypatch.setattr(browser_mod.psutil, "process_iter", lambda _attrs=None: [])

    try:
        res = spec.handler({"urls": ["youtube", "facebook", "x"]})
        expected_urls = [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com/messages",
        ]
        assert res["opened"] == expected_urls[0]
        assert res["opened_urls"] == expected_urls
        assert res["count"] == 3
        assert res["reused_window"] is True
        assert res["focused"] is True
        assert res["deduplicated"] is False
        assert focus_calls == 1
        assert spawned_cmds == []
        assert hotkeys == ["ctrl+t", "enter", "ctrl+t", "enter", "ctrl+t", "enter"]
        assert pasted == expected_urls
        assert sleeps.count(0.15) == 2

        ver = spec.verifier({"urls": ["youtube", "facebook", "x"]}, res)
        assert ver.verified is True
        assert ver.evidence["reused_window"] is True
        assert ver.evidence["opened_urls"] == expected_urls
        assert ver.evidence["count"] == 3
    finally:
        browser_mod.reset_browser_open_state()


def test_batch_urls_with_chrome_on_blank_tab_reuses_first_and_uses_ctrl_t_for_rest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome reuse test")

    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    hotkeys: list[str] = []
    pasted: list[str] = []
    focus_calls = 0

    def _fake_focus(title_hint: str = "") -> bool:
        nonlocal focus_calls
        focus_calls += 1
        return True

    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", _fake_focus)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: "Nueva pestaña - Google Chrome")
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 9090)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 9090)

    try:
        res = spec.handler({"urls": ["youtube", "facebook", "x"]})
        expected_urls = [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com/messages",
        ]
        assert res["opened_urls"] == expected_urls
        assert res["count"] == 3
        assert res["reused_window"] is True
        assert res["deduplicated"] is False
        assert focus_calls == 1
        assert spawned_cmds == []
        # Tab 1 reuses blank New Tab (Ctrl+L); Tabs 2 & 3 MUST use Ctrl+T (never overwriting YouTube!)
        assert hotkeys == ["ctrl+l", "enter", "ctrl+t", "enter", "ctrl+t", "enter"]
        assert pasted == expected_urls
        assert res["tab_modes"] == ["reused_blank_tab", "new_tab_same_window", "new_tab_same_window"]

        ver = spec.verifier({"urls": ["youtube", "facebook", "x"]}, res)
        assert ver.verified is True
    finally:
        browser_mod.reset_browser_open_state()


def test_batch_urls_with_chrome_closed_launches_single_popen_with_all_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: False)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 51515)

    try:
        res = spec.handler({"urls": ["youtube", "facebook", "x"]})
        expected_urls = [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com/messages",
        ]
        assert res["opened"] == expected_urls[0]
        assert res["opened_urls"] == expected_urls
        assert res["count"] == 3
        assert res["reused_window"] is False
        assert res["focused"] is True
        assert res["pid"] == 51515
        assert res["deduplicated"] is False
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][1:] == expected_urls

        ver = spec.verifier({"urls": ["youtube", "facebook", "x"]}, res)
        assert ver.verified is True
        assert ver.evidence["opened_urls"] == expected_urls
        assert ver.evidence["count"] == 3
    finally:
        browser_mod.reset_browser_open_state()


def test_batch_urls_deduplicates_preserving_order_supports_profile_and_rejects_bad_schemes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, spawned_cmds = _make_browser_spec(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_mod, "_is_chrome_window_open", lambda: True)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 51515)

    try:
        # Explicit profile_hint launches ONE Chrome process with profile flag + deduplicated URLs in order
        res = spec.handler(
            {
                "urls": ["youtube", "https://youtube.com/", "facebook", "YOUTUBE", "x"],
                "profile_hint": "chanchito",
            }
        )
        expected_urls = [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com/messages",
        ]
        assert res["opened_urls"] == expected_urls
        assert res["count"] == 3
        assert res["reused_window"] is False
        assert res["profile_directory"] == "Profile 1"
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][1] == "--profile-directory=Profile 1"
        assert spawned_cmds[0][2:] == expected_urls
        assert spec.verifier({"urls": ["youtube", "facebook", "x"]}, res).verified is True

        # Disallowed URL scheme inside batch raises ValueError without spawning Chrome
        with pytest.raises(ValueError, match="http/https"):
            spec.handler({"urls": ["youtube", "javascript:alert(1)"]})
        with pytest.raises(ValueError, match="http/https"):
            spec.handler({"urls": ["file:///C:/Windows/win.ini", "facebook"]})
        assert len(spawned_cmds) == 1
    finally:
        browser_mod.reset_browser_open_state()
