from __future__ import annotations

import ctypes
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

import jarvis.tools.browser as browser_mod
import jarvis.tools.windows_control as win_mod
from jarvis.tools.browser import (
    PLATFORM_SHORTCUTS,
    _open_url_in_existing_chrome_window,
    _resolve_launch_chrome_profile,
    _resolve_target_url,
    focus_chrome_foreground,
    title_matches_url_host,
)
from jarvis.tools.windows_control import (
    INPUT_MOUSE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    VK_MENU,
    _ensure_dpi_awareness,
    _focus_hwnd_win32,
    perform_click_at,
    smooth_move_cursor,
)
from jarvis.vision.capture import ScreenCaptureService


def _make_chrome_enum_user32(
    *,
    windows: list[tuple[int, str]],
    fg_hwnd: int = 999,
    direct_succeeds: bool = True,
    attach_succeeds: bool = False,
    vk_menu_succeeds: bool = False,
    iconic_hwnds: set[int] | None = None,
    minimal: bool = False,
) -> tuple[Any, dict[str, Any]]:
    title_map = dict(windows)
    state: dict[str, Any] = {
        "fg_hwnd": fg_hwnd,
        "attached": False,
        "alt_down": False,
        "restored": [],
        "brought_top": [],
        "set_fg_calls": [],
        "attach_calls": [],
        "keybd_calls": [],
    }
    iconic = set(iconic_hwnds or ())

    class _BaseFakeUser32:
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
            return hwnd in iconic

        def ShowWindow(self, hwnd: int, cmd: int) -> bool:
            state["restored"].append((hwnd, cmd))
            iconic.discard(hwnd)
            return True

        def SetForegroundWindow(self, hwnd: int) -> bool:
            state["set_fg_calls"].append(hwnd)
            if direct_succeeds:
                state["fg_hwnd"] = hwnd
                return True
            if attach_succeeds and state["attached"]:
                state["fg_hwnd"] = hwnd
                return True
            if vk_menu_succeeds and state["alt_down"]:
                state["fg_hwnd"] = hwnd
                return True
            return False

        def keybd_event(self, vk: int, scan: int, flags: int, extra: int) -> None:
            state["keybd_calls"].append((vk, scan, flags, extra))
            if vk == VK_MENU:
                state["alt_down"] = flags == 0

    if minimal:
        return _BaseFakeUser32(), state

    class _FullFakeUser32(_BaseFakeUser32):
        def BringWindowToTop(self, hwnd: int) -> bool:
            state["brought_top"].append(hwnd)
            return True

        def GetForegroundWindow(self) -> int:
            return int(state["fg_hwnd"])

        def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: Any) -> int:
            if pid_ptr is not None:
                pid_ptr._obj.value = 4000 + int(hwnd)
            return 2000 + int(hwnd)

        def AttachThreadInput(self, cur_tid: int, other_tid: int, attach: bool) -> bool:
            state["attach_calls"].append((int(cur_tid), int(other_tid), bool(attach)))
            state["attached"] = bool(attach)
            return True

    return _FullFakeUser32(), state


def test_focus_chrome_foreground_and_focus_hwnd_avoid_alt_menu_trap_and_fallback_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if browser_mod.os.name != "nt":
        pytest.skip("Win32 focus tests run on Windows")

    fake_k32 = SimpleNamespace(GetCurrentThreadId=lambda: 1001)
    chrome_windows = [(202, "YouTube - Google Chrome")]

    # 1. Direct SetForegroundWindow succeeds -> ZERO VK_MENU and ZERO AttachThreadInput
    u32_direct, st_direct = _make_chrome_enum_user32(
        windows=chrome_windows,
        fg_hwnd=999,
        direct_succeeds=True,
        iconic_hwnds={202},
    )
    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=u32_direct, kernel32=fake_k32), raising=False)
    assert focus_chrome_foreground("youtube") is True
    assert st_direct["restored"] == [(202, browser_mod.SW_RESTORE)]
    assert st_direct["set_fg_calls"] == [202]
    assert st_direct["brought_top"] == [202]
    assert st_direct["attach_calls"] == []
    assert st_direct["keybd_calls"] == []

    # Same clean no-Alt path for _focus_hwnd_win32
    u32_hwnd, st_hwnd = _make_chrome_enum_user32(
        windows=[(505, "Spotify")],
        fg_hwnd=999,
        direct_succeeds=True,
        iconic_hwnds={505},
    )
    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=u32_hwnd, kernel32=fake_k32), raising=False)
    assert _focus_hwnd_win32(505) is True
    assert st_hwnd["restored"] == [(505, win_mod.SW_RESTORE)]
    assert st_hwnd["set_fg_calls"] == [505]
    assert st_hwnd["brought_top"] == [505]
    assert st_hwnd["attach_calls"] == []
    assert st_hwnd["keybd_calls"] == []

    # 2. Direct fails -> AttachThreadInput succeeds, ALWAYS detaches in finally, ZERO VK_MENU
    u32_att, st_att = _make_chrome_enum_user32(
        windows=chrome_windows,
        fg_hwnd=888,
        direct_succeeds=False,
        attach_succeeds=True,
    )
    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=u32_att, kernel32=fake_k32), raising=False)
    assert focus_chrome_foreground() is True
    assert st_att["keybd_calls"] == []
    assert any(flag is True for _, _, flag in st_att["attach_calls"])
    assert any(flag is False for _, _, flag in st_att["attach_calls"])
    assert st_att["attached"] is False

    u32_att2, st_att2 = _make_chrome_enum_user32(
        windows=[(505, "App")],
        fg_hwnd=888,
        direct_succeeds=False,
        attach_succeeds=True,
    )
    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=u32_att2, kernel32=fake_k32), raising=False)
    assert _focus_hwnd_win32(505) is True
    assert st_att2["keybd_calls"] == []
    assert st_att2["attached"] is False
    assert sum(1 for _, _, f in st_att2["attach_calls"] if f is True) == sum(
        1 for _, _, f in st_att2["attach_calls"] if f is False
    )

    # 3. Direct AND AttachThreadInput both fail -> ONLY THEN fire VK_MENU fallback (down + up)
    u32_vk, st_vk = _make_chrome_enum_user32(
        windows=chrome_windows,
        fg_hwnd=888,
        direct_succeeds=False,
        attach_succeeds=False,
        vk_menu_succeeds=True,
    )
    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=u32_vk, kernel32=fake_k32), raising=False)
    assert focus_chrome_foreground() is True
    assert [(vk, flags) for vk, _, flags, _ in st_vk["keybd_calls"]] == [
        (VK_MENU, 0),
        (VK_MENU, browser_mod.KEYEVENTF_KEYUP),
    ]
    assert st_vk["alt_down"] is False

    u32_vk2, st_vk2 = _make_chrome_enum_user32(
        windows=[(505, "App")],
        fg_hwnd=888,
        direct_succeeds=False,
        attach_succeeds=False,
        vk_menu_succeeds=True,
    )
    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=u32_vk2, kernel32=fake_k32), raising=False)
    assert _focus_hwnd_win32(505) is True
    assert [(vk, flags) for vk, _, flags, _ in st_vk2["keybd_calls"]] == [
        (VK_MENU, 0),
        (VK_MENU, win_mod.KEYEVENTF_KEYUP),
    ]
    assert st_vk2["alt_down"] is False

    # 4. Minimal mocked user32 lacking GetForegroundWindow / BringWindowToTop / AttachThreadInput works cleanly
    u32_min, st_min = _make_chrome_enum_user32(
        windows=chrome_windows,
        direct_succeeds=True,
        minimal=True,
    )
    monkeypatch.setattr(browser_mod.ctypes, "windll", SimpleNamespace(user32=u32_min), raising=False)
    assert focus_chrome_foreground() is True
    assert _focus_hwnd_win32(202) is True
    assert st_min["keybd_calls"] == []
    assert _focus_hwnd_win32(0) is False


def test_perform_click_at_sendinput_dpi_guard_exact_endpoint_and_mouse_event_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if win_mod.os.name != "nt":
        pytest.skip("Win32 SendInput click test runs on Windows")

    sent_flags: list[int] = []
    moved_xy: list[tuple[int, int]] = []
    sleeps: list[float] = []
    cursor_state = {"x": 15, "y": 25}

    class _SendInputUser32:
        def GetCursorPos(self, pt_ptr: Any) -> bool:
            pt_ptr._obj.x = cursor_state["x"]
            pt_ptr._obj.y = cursor_state["y"]
            return True

        def SetCursorPos(self, x: int, y: int) -> bool:
            cursor_state["x"] = int(x)
            cursor_state["y"] = int(y)
            moved_xy.append((int(x), int(y)))
            return True

        def SendInput(self, count: int, inp_ptr: Any, size: int) -> int:
            assert count == 1
            assert size == ctypes.sizeof(win_mod._INPUT)
            inp = inp_ptr._obj
            assert inp.type == INPUT_MOUSE
            sent_flags.append(int(inp.union.mi.dwFlags))
            return 1

    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=_SendInputUser32()), raising=False)
    monkeypatch.setattr(win_mod.time, "sleep", lambda s: sleeps.append(float(s)))

    # Mocked windll never invokes real DPI APIs
    assert _ensure_dpi_awareness() is False

    # smooth_move_cursor guarantees final iteration hits exact (tx, ty)
    end_xy = smooth_move_cursor(1377, 819, steps=7, duration_s=0.05)
    assert end_xy == (1377, 819)
    assert moved_xy[-1] == (1377, 819)

    # 1. Single left click via SendInput with 0.018s hold
    sent_flags.clear()
    sleeps.clear()
    ax, ay = perform_click_at(640, 360, action="click")
    assert (ax, ay) == (640, 360)
    assert sent_flags == [MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP]
    assert pytest.approx(0.018) in sleeps

    # 2. Double left click via SendInput with two pulses + 0.035s gap
    sent_flags.clear()
    sleeps.clear()
    perform_click_at(700, 420, action="double_click")
    assert sent_flags == [
        MOUSEEVENTF_LEFTDOWN,
        MOUSEEVENTF_LEFTUP,
        MOUSEEVENTF_LEFTDOWN,
        MOUSEEVENTF_LEFTUP,
    ]
    assert sleeps.count(pytest.approx(0.018)) >= 2
    assert pytest.approx(0.035) in sleeps

    # 3. Right click via SendInput
    sent_flags.clear()
    sleeps.clear()
    perform_click_at(800, 500, action="right_click")
    assert sent_flags == [MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP]
    assert pytest.approx(0.018) in sleeps

    # 4. Mocked user32 exposing ONLY mouse_event (no SendInput) falls back gracefully
    legacy_events: list[int] = []

    class _LegacyMouseEventUser32:
        def GetCursorPos(self, pt_ptr: Any) -> bool:
            pt_ptr._obj.x = cursor_state["x"]
            pt_ptr._obj.y = cursor_state["y"]
            return True

        def SetCursorPos(self, x: int, y: int) -> bool:
            cursor_state["x"] = int(x)
            cursor_state["y"] = int(y)
            return True

        def mouse_event(self, flags: int, _dx: int, _dy: int, _data: int, _extra: int) -> None:
            legacy_events.append(int(flags))

    monkeypatch.setattr(win_mod.ctypes, "windll", SimpleNamespace(user32=_LegacyMouseEventUser32()), raising=False)
    perform_click_at(500, 300, action="click")
    perform_click_at(500, 300, action="right_click")
    assert legacy_events == [
        MOUSEEVENTF_LEFTDOWN,
        MOUSEEVENTF_LEFTUP,
        MOUSEEVENTF_RIGHTDOWN,
        MOUSEEVENTF_RIGHTUP,
    ]


def test_capture_compute_change_ratio_detects_localized_dark_mode_clicks_and_ignores_static_noise() -> None:
    svc = ScreenCaptureService(screen_enabled=True)

    # Baseline 1920x1080 dark-mode YouTube canvas
    base = Image.new("RGB", (1920, 1080), color=(15, 15, 15))
    c0, r0 = svc._compute_change_ratio(base)
    assert c0 is True and r0 == 1.0

    # Identical frame -> False, 0.0
    c_same, r_same = svc._compute_change_ratio(base.copy())
    assert c_same is False and r_same == 0.0

    # Subtle uniform dark-mode compression jitter (±4 gray levels) -> False
    rng = np.random.default_rng(42)
    noisy_arr = np.clip(np.asarray(base, dtype=np.int16) + rng.integers(-4, 5, size=(1080, 1920, 3)), 0, 255).astype(
        np.uint8
    )
    noisy_img = Image.fromarray(noisy_arr, mode="RGB")
    c_noise, r_noise = svc._compute_change_ratio(noisy_img)
    assert c_noise is False and r_noise < 0.015

    # Reset baseline to clean dark frame, then simulate tiny 18x18 blinking cursor -> False
    svc._compute_change_ratio(base.copy())
    tiny_cursor = base.copy()
    ImageDraw.Draw(tiny_cursor).rectangle([1850, 1040, 1868, 1058], fill=(240, 240, 240))
    c_tiny, _r_tiny = svc._compute_change_ratio(tiny_cursor)
    assert c_tiny is False

    # Reset baseline, then simulate a localized dark-mode YouTube player bar / play card change (~2.8% area, +85 brightness)
    # Global mean diff is only ~0.009 (< 0.012), yet localized patch detector catches it reliably!
    svc._compute_change_ratio(base.copy())
    clicked_bar = base.copy()
    ImageDraw.Draw(clicked_bar).rectangle([200, 960, 1400, 1020], fill=(105, 105, 105))
    c_local, r_local = svc._compute_change_ratio(clicked_bar)
    assert c_local is True
    assert r_local >= 0.018

    # Large screen transition remains True with high ratio
    bright = base.copy()
    ImageDraw.Draw(bright).rectangle([0, 0, 1400, 900], fill=(235, 235, 235))
    c_big, r_big = svc._compute_change_ratio(bright)
    assert c_big is True and r_big > 0.1


def test_platform_shortcuts_title_matches_url_host_and_same_site_inplace_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_shortcuts = {
        "youtube music": "https://music.youtube.com",
        "soundcloud": "https://soundcloud.com",
        "vimeo": "https://vimeo.com",
        "kick": "https://kick.com",
        "prime video": "https://www.primevideo.com",
        "disney+": "https://www.disneyplus.com",
        "disney plus": "https://www.disneyplus.com",
    }
    for key, url in expected_shortcuts.items():
        assert PLATFORM_SHORTCUTS[key] == url
        assert _resolve_target_url(key, "") == url

    # Host matching positive cases
    assert title_matches_url_host("YouTube - Google Chrome", "https://www.youtube.com/results?search_query=rock") is True
    assert title_matches_url_host("Mix Lo-Fi - YouTube Music - Google Chrome", "https://music.youtube.com/watch?v=1") is True
    assert title_matches_url_host("Spotify – Web Player - Google Chrome", "https://open.spotify.com/search/jazz") is True
    assert title_matches_url_host("Stream on SoundCloud - Google Chrome", "https://soundcloud.com/discover") is True
    assert title_matches_url_host("Facebook - Google Chrome", "https://www.facebook.com/messages") is True
    assert title_matches_url_host("Instagram - Google Chrome", "https://www.instagram.com/reels/") is True
    assert title_matches_url_host("Recibidos (4) - Gmail - Google Chrome", "https://mail.google.com/mail/u/0/#inbox") is True
    assert title_matches_url_host("WhatsApp - Google Chrome", "https://web.whatsapp.com") is True
    assert title_matches_url_host("Telegram Web - Google Chrome", "https://web.telegram.org/k/") is True
    assert title_matches_url_host("Inicio / X - Google Chrome", "https://x.com/explore") is True
    assert title_matches_url_host("Twitter - Google Chrome", "https://x.com/messages") is True
    assert title_matches_url_host("Netflix - Google Chrome", "https://www.netflix.com/browse") is True
    assert title_matches_url_host("Twitch - Google Chrome", "https://www.twitch.tv/directory") is True
    assert title_matches_url_host("TikTok - Google Chrome", "https://www.tiktok.com/explore") is True
    assert title_matches_url_host("Cloudflare Dashboard - Google Chrome", "https://dash.cloudflare.com/") is True
    assert title_matches_url_host("Kick | Live - Google Chrome", "https://kick.com/browse") is True
    assert title_matches_url_host("Disney+ | Películas - Google Chrome", "https://www.disneyplus.com/home") is True

    # Host matching negative / anti-false-positive cases
    assert title_matches_url_host("Nueva pestaña - Google Chrome", "https://www.youtube.com") is False
    assert title_matches_url_host("YouTube - Google Chrome", "https://music.youtube.com") is False
    assert title_matches_url_host("YouTube - Google Chrome", "https://www.google.com") is False
    assert title_matches_url_host("Netflix - Google Chrome", "https://x.com/messages") is False
    assert title_matches_url_host("YouTube / X-Men Trailer - Google Chrome", "https://x.com/home") is False
    assert title_matches_url_host("Kickstarter Projects - Google Chrome", "https://kick.com") is False

    # _resolve_launch_chrome_profile stays cleanly importable and safe under mocked subprocess.Popen
    monkeypatch.setattr(browser_mod.subprocess, "Popen", lambda *_a, **_kw: SimpleNamespace(pid=1))
    assert _resolve_launch_chrome_profile("", "", "default") == ("", "default")

    if browser_mod.os.name != "nt":
        pytest.skip("Win32 Chrome window reuse test runs on Windows")

    browser_mod.reset_browser_open_state()
    hotkeys: list[str] = []
    pasted: list[str] = []
    fg_box = {"title": "YouTube - Google Chrome"}

    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda title_hint="": True)
    monkeypatch.setattr(browser_mod, "_get_foreground_window_title", lambda: fg_box["title"])
    monkeypatch.setattr(browser_mod, "_send_browser_hotkey", lambda combo: hotkeys.append(combo) or True)
    monkeypatch.setattr(browser_mod, "_paste_url_into_address_bar", lambda url: pasted.append(url) or True)
    monkeypatch.setattr(browser_mod, "_get_active_chrome_pid", lambda: 7070)

    try:
        # Default allow_same_site_inplace=False preserves ctrl+t contract
        res_default = _open_url_in_existing_chrome_window("https://www.youtube.com/results?search_query=rock")
        assert res_default["reused_window"] is True
        assert res_default["tab_mode"] == "new_tab_same_window"
        assert hotkeys == ["ctrl+t", "enter"]

        # Same-site URLs with allow_same_site_inplace=True reuse current tab via ctrl+l
        same_site_cases = [
            ("YouTube - Google Chrome", "https://www.youtube.com/results?search_query=lofi"),
            ("Spotify – Web Player - Google Chrome", "https://open.spotify.com/search/jazz"),
            ("Facebook - Google Chrome", "https://www.facebook.com/watch"),
            ("Inicio / X - Google Chrome", "https://x.com/home"),
            ("Netflix - Google Chrome", "https://www.netflix.com/browse"),
        ]
        for fg_title, url in same_site_cases:
            hotkeys.clear()
            pasted.clear()
            fg_box["title"] = fg_title
            res = _open_url_in_existing_chrome_window(url, allow_same_site_inplace=True)
            assert res["reused_window"] is True
            assert res["tab_mode"] == "reused_same_site_tab"
            assert hotkeys == ["ctrl+l", "enter"]
            assert pasted == [url]

        # Cross-site URLs still open a fresh tab via ctrl+t even when allow_same_site_inplace=True
        cross_site_cases = [
            ("YouTube - Google Chrome", "https://mail.google.com"),
            ("Spotify – Web Player - Google Chrome", "https://www.netflix.com"),
            ("Netflix - Google Chrome", "https://x.com/messages"),
        ]
        for fg_title, url in cross_site_cases:
            hotkeys.clear()
            pasted.clear()
            fg_box["title"] = fg_title
            res = _open_url_in_existing_chrome_window(url, allow_same_site_inplace=True)
            assert res["reused_window"] is True
            assert res["tab_mode"] == "new_tab_same_window"
            assert hotkeys == ["ctrl+t", "enter"]
            assert pasted == [url]
    finally:
        browser_mod.reset_browser_open_state()
