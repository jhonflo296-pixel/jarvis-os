"""Unit tests for v142 universal Win32 focus verification & stale-STOP auto-clear."""

from __future__ import annotations

from typing import Any

from jarvis.tools import visual_agent as vis_mod
from jarvis.tools import windows_control as wc


class TestUniversalFocusVerification:
    def test_exact_match_returns_true(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 1001)
        assert wc.verify_foreground_hwnd(1001) is True
        assert wc._canvas_focus_ok(1001) is True

    def test_same_pid_aux_window_returns_true(self, monkeypatch: Any) -> None:
        # Simulates Win11 Paint / Chrome / Office opening an auxiliary toolbar/flyout HWND in the same PID
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 2002)
        monkeypatch.setattr(wc, "_get_hwnd_root", lambda _h, _f: 0)
        monkeypatch.setattr(wc, "_get_hwnd_pid", lambda h: 4242 if h in (1001, 2002) else 9999)
        assert wc.verify_foreground_hwnd(1001) is True
        assert wc._canvas_focus_ok(1001) is True

    def test_owned_popup_root_owner_returns_true(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 3003)
        monkeypatch.setattr(wc, "_get_hwnd_root", lambda h, flag: 1001 if (h == 3003 and flag == 3) else 0)
        monkeypatch.setattr(wc, "_get_hwnd_pid", lambda _h: 0)
        assert wc.verify_foreground_hwnd(1001) is True

    def test_different_pid_strictly_rejected(self, monkeypatch: Any) -> None:
        # Real Alt-Tab to a different app MUST still fail closed as focus_lost
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 5005)
        monkeypatch.setattr(wc, "_get_hwnd_root", lambda _h, _f: 0)
        monkeypatch.setattr(wc, "_get_hwnd_pid", lambda h: 1111 if h == 1001 else 2222)
        assert wc.verify_foreground_hwnd(1001) is False
        assert wc._canvas_focus_ok(1001) is False

    def test_transient_zero_redraw_blip_recovers_when_alive(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 0)
        monkeypatch.setattr(wc, "_hwnd_is_alive", lambda h: h == 1001)
        assert wc.verify_foreground_hwnd(1001) is True

    def test_zero_rejected_when_window_closed(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: 0)
        monkeypatch.setattr(wc, "_hwnd_is_alive", lambda _h: False)
        assert wc.verify_foreground_hwnd(1001) is False

    def test_transient_zero_switches_to_other_pid_rejected(self, monkeypatch: Any) -> None:
        seq = iter([0, 7007])
        monkeypatch.setattr(wc, "get_foreground_hwnd", lambda: next(seq))
        monkeypatch.setattr(wc, "_hwnd_is_alive", lambda _h: True)
        monkeypatch.setattr(wc, "_get_hwnd_root", lambda _h, _f: 0)
        monkeypatch.setattr(wc, "_get_hwnd_pid", lambda h: 1111 if h == 1001 else 3333)
        assert wc.verify_foreground_hwnd(1001) is False


class TestStaleStopAutoClear:
    def test_fresh_stop_blocks_while_stale_stop_clears(self, monkeypatch: Any) -> None:
        vis_mod.clear_visual_safety_stop()
        try:
            vis_mod._VISUAL_SAFETY_STOP_EVENT.set()
            vis_mod._VISUAL_SAFETY_STOP_TS = 100.0

            # Fresh stop (< 2.0s) MUST NOT clear automatically
            monkeypatch.setattr(vis_mod.time, "perf_counter", lambda: 100.5)
            assert vis_mod._maybe_clear_stale_visual_stop({}) is False
            assert vis_mod.is_visual_safety_stop_set() is True

            # Stale stop (>= 2.0s) clears cleanly for a fresh user command
            monkeypatch.setattr(vis_mod.time, "perf_counter", lambda: 105.0)
            assert vis_mod._maybe_clear_stale_visual_stop({}) is True
            assert vis_mod.is_visual_safety_stop_set() is False
        finally:
            vis_mod.clear_visual_safety_stop()
