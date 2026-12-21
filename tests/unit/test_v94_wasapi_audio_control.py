from __future__ import annotations

import os
from typing import Any

import pytest

from jarvis.tools import audio_control
from jarvis.tools.audio_control import (
    AUDIO_AUDIBLE_PEAK_THRESHOLD,
    DEFAULT_MEDIA_PROCESSES,
    _compute_media_summary,
    ensure_media_audible,
    mute_media_deterministically,
    probe_windows_audio_state,
)


def _make_state(
    *,
    ok: bool = True,
    supported: bool = True,
    master_volume_pct: int = 60,
    master_muted: bool = False,
    system_peak: float = 0.0,
    media_sessions: list[dict[str, Any]] | None = None,
    error: str = "",
) -> dict[str, Any]:
    sessions = list(media_sessions) if media_sessions is not None else []
    media_muted, media_volume_pct, media_peak, media_audible = _compute_media_summary(
        master_muted=master_muted,
        system_peak=system_peak,
        media_sessions=sessions,
    )
    return {
        "ok": ok,
        "supported": supported,
        "master_volume_pct": master_volume_pct,
        "master_muted": master_muted,
        "system_peak": system_peak,
        "media_sessions": sessions,
        "media_muted": media_muted,
        "media_volume_pct": media_volume_pct,
        "media_peak": media_peak,
        "media_audible": media_audible,
        "error": error,
    }


def _chrome_session(
    *,
    state: int = 1,
    volume_pct: int = 100,
    muted: bool = False,
    peak: float = 0.0,
) -> dict[str, Any]:
    return {
        "pid": 1234,
        "process": "chrome.exe",
        "state": state,
        "volume_pct": volume_pct,
        "muted": muted,
        "peak": peak,
    }


class _PlayerSim:
    """Simulates YouTube mute x pause x internal volume + OS/session audio state."""

    def __init__(
        self,
        *,
        yt_muted: bool = False,
        yt_paused: bool = False,
        yt_volume_pct: int = 100,
        master_muted: bool = False,
        master_volume_pct: int = 60,
        session_muted: bool = False,
        session_volume_pct: int = 100,
        has_session: bool = True,
        stuck_silent: bool = False,
    ) -> None:
        self.yt_muted = yt_muted
        self.yt_paused = yt_paused
        self.yt_volume_pct = yt_volume_pct
        self.master_muted = master_muted
        self.master_volume_pct = master_volume_pct
        self.session_muted = session_muted
        self.session_volume_pct = session_volume_pct
        self.has_session = has_session
        self.stuck_silent = stuck_silent
        self.keys: list[str] = []
        self.focus_calls: int = 0
        self.sys_calls: list[dict[str, Any]] = []
        self.app_calls: list[dict[str, Any]] = []

    def focus(self) -> bool:
        self.focus_calls += 1
        return True

    def send_hotkey(self, key: str) -> bool:
        self.keys.append(key)
        if key == "m":
            self.yt_muted = not self.yt_muted
        elif key == "k":
            self.yt_paused = not self.yt_paused
        elif key == "up":
            self.yt_volume_pct = min(100, self.yt_volume_pct + 5)
        return True

    def probe(self, process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES, *, sample_ms: int = 180) -> dict[str, Any]:
        emitting = (
            not self.stuck_silent
            and not self.yt_paused
            and not self.yt_muted
            and self.yt_volume_pct > 0
            and not self.master_muted
            and self.master_volume_pct > 0
            and not self.session_muted
            and self.session_volume_pct > 0
        )
        peak = 0.25 if emitting else 0.0
        sessions = (
            [
                _chrome_session(
                    state=1 if not self.yt_paused else 0,
                    volume_pct=self.session_volume_pct,
                    muted=self.session_muted,
                    peak=peak,
                )
            ]
            if self.has_session
            else []
        )
        return _make_state(
            master_volume_pct=self.master_volume_pct,
            master_muted=self.master_muted,
            system_peak=peak,
            media_sessions=sessions,
        )

    def set_system(
        self,
        *,
        mute: bool | None = None,
        volume_pct: int | None = None,
        delta_pct: int | None = None,
    ) -> dict[str, Any]:
        self.sys_calls.append({"mute": mute, "volume_pct": volume_pct, "delta_pct": delta_pct})
        before = self.probe()
        if volume_pct is not None:
            self.master_volume_pct = max(0, min(100, volume_pct))
        elif delta_pct is not None:
            self.master_volume_pct = max(0, min(100, self.master_volume_pct + delta_pct))
        if mute is not None:
            self.master_muted = mute
        after = self.probe()
        return {
            "ok": True,
            "master_volume_pct": after["master_volume_pct"],
            "master_muted": after["master_muted"],
            "before": before,
            "after": after,
            "error": "",
        }

    def set_app(
        self,
        process_names: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES,
        *,
        mute: bool | None = None,
        volume_pct: int | None = None,
    ) -> dict[str, Any]:
        self.app_calls.append({"mute": mute, "volume_pct": volume_pct})
        if not self.has_session:
            return {"ok": True, "affected": 0, "sessions": [], "error": ""}
        if mute is not None:
            self.session_muted = mute
        if volume_pct is not None:
            self.session_volume_pct = max(0, min(100, volume_pct))
        return {
            "ok": True,
            "affected": 1,
            "sessions": [
                {
                    "pid": 1234,
                    "process": "chrome.exe",
                    "state": 1 if not self.yt_paused else 0,
                    "volume_pct": self.session_volume_pct,
                    "muted": self.session_muted,
                }
            ],
            "error": "",
        }


def _wire_sim(monkeypatch: pytest.MonkeyPatch, sim: _PlayerSim) -> None:
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", sim.probe)
    monkeypatch.setattr(audio_control, "set_system_audio_state", sim.set_system)
    monkeypatch.setattr(audio_control, "set_app_audio_state", sim.set_app)


def test_media_summary_rules() -> None:
    # Master muted always implies media_muted=True and media_audible=False
    mm, mv, mp, ma = _compute_media_summary(
        master_muted=True,
        system_peak=0.5,
        media_sessions=[_chrome_session(state=1, volume_pct=80, muted=False, peak=0.4)],
    )
    assert (mm, mv, mp, ma) == (True, 80, 0.4, False)

    # Inactive muted session should not mark an active unmuted session as muted
    mm, mv, mp, ma = _compute_media_summary(
        master_muted=False,
        system_peak=0.2,
        media_sessions=[
            _chrome_session(state=0, volume_pct=50, muted=True, peak=0.0),
            _chrome_session(state=1, volume_pct=90, muted=False, peak=0.15),
        ],
    )
    assert (mm, mv, mp, ma) == (False, 50, 0.15, True)

    # All matching sessions muted -> media_muted=True
    mm, mv, mp, ma = _compute_media_summary(
        master_muted=False,
        system_peak=0.0,
        media_sessions=[_chrome_session(state=0, volume_pct=40, muted=True, peak=0.0)],
    )
    assert (mm, mv, mp, ma) == (True, 40, 0.0, False)

    # No matching sessions -> volume defaults to 100 and falls back to system_peak
    mm, mv, mp, ma = _compute_media_summary(
        master_muted=False,
        system_peak=AUDIO_AUDIBLE_PEAK_THRESHOLD + 0.01,
        media_sessions=[],
    )
    assert mm is False
    assert mv == 100
    assert mp > AUDIO_AUDIBLE_PEAK_THRESHOLD
    assert ma is True


def test_ensure_media_audible_four_mute_pause_states(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. unmuted + playing -> 0 keys, unchanged
    sim1 = _PlayerSim(yt_muted=False, yt_paused=False)
    _wire_sim(monkeypatch, sim1)
    res1 = ensure_media_audible(focus_browser_fn=sim1.focus, send_hotkey_fn=sim1.send_hotkey, step_wait_s=0.0)
    assert res1["ok"] is True
    assert res1["audible"] is True
    assert res1["changed"] is False
    assert res1["actions"] == []
    assert sim1.keys == []
    assert sim1.focus_calls == 0

    # 2. muted + playing -> single 'm'
    sim2 = _PlayerSim(yt_muted=True, yt_paused=False)
    _wire_sim(monkeypatch, sim2)
    res2 = ensure_media_audible(focus_browser_fn=sim2.focus, send_hotkey_fn=sim2.send_hotkey, step_wait_s=0.0)
    assert res2["ok"] is True
    assert res2["audible"] is True
    assert res2["changed"] is True
    assert sim2.keys == ["m"]
    assert sim2.focus_calls == 1

    # 3. unmuted + paused -> 'm', 'k', 'm' (no oscillation beyond recovery)
    sim3 = _PlayerSim(yt_muted=False, yt_paused=True)
    _wire_sim(monkeypatch, sim3)
    res3 = ensure_media_audible(focus_browser_fn=sim3.focus, send_hotkey_fn=sim3.send_hotkey, step_wait_s=0.0)
    assert res3["ok"] is True
    assert res3["audible"] is True
    assert res3["changed"] is True
    assert sim3.keys == ["m", "k", "m"]

    # 4. muted + paused -> 'm', 'k'
    sim4 = _PlayerSim(yt_muted=True, yt_paused=True)
    _wire_sim(monkeypatch, sim4)
    res4 = ensure_media_audible(focus_browser_fn=sim4.focus, send_hotkey_fn=sim4.send_hotkey, step_wait_s=0.0)
    assert res4["ok"] is True
    assert res4["audible"] is True
    assert res4["changed"] is True
    assert sim4.keys == ["m", "k"]


def test_ensure_media_audible_os_master_mute_and_zero_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = _PlayerSim(master_muted=True, master_volume_pct=0, yt_muted=False, yt_paused=False)
    _wire_sim(monkeypatch, sim)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        min_master_pct=42,
        step_wait_s=0.0,
    )
    assert res["ok"] is True
    assert res["audible"] is True
    assert res["changed"] is True
    assert sim.sys_calls == [{"mute": False, "volume_pct": 42, "delta_pct": None}]
    assert sim.keys == []
    assert res["after"]["master_volume_pct"] == 42
    assert res["after"]["master_muted"] is False


def test_ensure_media_audible_chrome_session_mute_and_low_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = _PlayerSim(session_muted=True, session_volume_pct=5, yt_muted=False, yt_paused=False)
    _wire_sim(monkeypatch, sim)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        min_app_pct=90,
        step_wait_s=0.0,
    )
    assert res["ok"] is True
    assert res["audible"] is True
    assert res["changed"] is True
    assert sim.app_calls == [{"mute": False, "volume_pct": 90}]
    assert sim.keys == []


def test_ensure_media_audible_youtube_internal_volume_zero_sends_up_x6(monkeypatch: pytest.MonkeyPatch) -> None:
    # Step 4 sends 'up' x6 after steps 1-3 fail to produce peak > threshold.
    probes = iter(
        [
            _make_state(master_volume_pct=65, system_peak=0.0, media_sessions=[_chrome_session(peak=0.0)]),
            _make_state(master_volume_pct=65, system_peak=0.0, media_sessions=[_chrome_session(peak=0.0)]),
            _make_state(master_volume_pct=65, system_peak=0.0, media_sessions=[_chrome_session(peak=0.0)]),
            _make_state(master_volume_pct=65, system_peak=0.0, media_sessions=[_chrome_session(peak=0.0)]),
            _make_state(master_volume_pct=65, system_peak=0.18, media_sessions=[_chrome_session(peak=0.18)]),
        ]
    )
    sent: list[str] = []
    monkeypatch.setattr(audio_control, "probe_windows_audio_state", lambda *a, **kw: next(probes))

    res = ensure_media_audible(send_hotkey_fn=sent.append, step_wait_s=0.0)
    assert res["ok"] is True
    assert res["audible"] is True
    assert res["changed"] is True
    assert sent == ["m", "k", "m", "up", "up", "up", "up", "up", "up"]
    assert "hotkey:up:x6" in res["actions"]


def test_ensure_media_audible_persistent_failure_reports_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = _PlayerSim(stuck_silent=True, master_volume_pct=55)
    _wire_sim(monkeypatch, sim)

    res = ensure_media_audible(focus_browser_fn=sim.focus, send_hotkey_fn=sim.send_hotkey, step_wait_s=0.0)
    assert res["ok"] is True
    assert res["audible"] is False
    assert res["changed"] is True
    assert sim.keys == ["m", "k", "m", "up", "up", "up", "up", "up", "up"]
    assert "55%" in res["summary_es"]
    assert "0.0000" in res["summary_es"]


def test_ensure_media_audible_dry_run_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = _PlayerSim(master_muted=True, yt_muted=True)
    _wire_sim(monkeypatch, sim)

    res = ensure_media_audible(
        focus_browser_fn=sim.focus,
        send_hotkey_fn=sim.send_hotkey,
        dry_run=True,
        step_wait_s=0.0,
    )
    assert res["ok"] is True
    assert res["audible"] is False
    assert res["changed"] is False
    assert sim.keys == []
    assert sim.sys_calls == []
    assert sim.app_calls == []
    assert sim.focus_calls == 0


def test_mute_media_deterministically_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    # Already silent -> 0 keys, 0 app calls
    sim_silent = _PlayerSim(yt_paused=True)
    _wire_sim(monkeypatch, sim_silent)
    res_silent = mute_media_deterministically(
        focus_browser_fn=sim_silent.focus,
        send_hotkey_fn=sim_silent.send_hotkey,
        step_wait_s=0.0,
    )
    assert res_silent["ok"] is True
    assert res_silent["muted"] is True
    assert res_silent["audible"] is False
    assert res_silent["changed"] is False
    assert res_silent["actions"] == []
    assert sim_silent.keys == []
    assert sim_silent.app_calls == []

    # Audible with matching session -> mutes app session, 0 keys
    sim_app = _PlayerSim(has_session=True, yt_muted=False, yt_paused=False)
    _wire_sim(monkeypatch, sim_app)
    res_app = mute_media_deterministically(
        focus_browser_fn=sim_app.focus,
        send_hotkey_fn=sim_app.send_hotkey,
        mute_app_session=True,
        step_wait_s=0.0,
    )
    assert res_app["ok"] is True
    assert res_app["muted"] is True
    assert res_app["audible"] is False
    assert res_app["changed"] is True
    assert sim_app.app_calls == [{"mute": True, "volume_pct": None}]
    assert sim_app.keys == []

    # No identifiable process session -> single 'm', zero oscillation
    sim_hotkey = _PlayerSim(has_session=False, yt_muted=False, yt_paused=False)
    _wire_sim(monkeypatch, sim_hotkey)
    res_hotkey = mute_media_deterministically(
        focus_browser_fn=sim_hotkey.focus,
        send_hotkey_fn=sim_hotkey.send_hotkey,
        mute_app_session=True,
        step_wait_s=0.0,
    )
    assert res_hotkey["ok"] is True
    assert res_hotkey["muted"] is True
    assert res_hotkey["audible"] is False
    assert res_hotkey["changed"] is True
    assert sim_hotkey.focus_calls == 1
    assert sim_hotkey.keys == ["m"]


def test_probe_windows_audio_state_non_windows_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_control.os, "name", "posix")
    res = probe_windows_audio_state()
    assert res["ok"] is True
    assert res["supported"] is False
    assert res["media_audible"] is False
    assert res["media_sessions"] == []


@pytest.mark.skipif(os.name != "nt", reason="Windows-only read-only WASAPI check")
def test_probe_windows_audio_state_real_readonly_windows() -> None:
    res = probe_windows_audio_state(sample_ms=100)
    expected_keys = {
        "ok",
        "supported",
        "master_volume_pct",
        "master_muted",
        "system_peak",
        "media_sessions",
        "media_muted",
        "media_volume_pct",
        "media_peak",
        "media_audible",
        "error",
    }
    assert expected_keys.issubset(res.keys())
    assert res["supported"] is True
    assert isinstance(res["ok"], bool)
    assert res["ok"] is True, f"WASAPI probe failed: {res['error']}"
    assert 0 <= res["master_volume_pct"] <= 100
    assert isinstance(res["master_muted"], bool)
    assert res["system_peak"] >= 0.0
    assert isinstance(res["media_sessions"], list)
    assert 0 <= res["media_volume_pct"] <= 100
    assert isinstance(res["media_audible"], bool)
    assert res["media_audible"] == (
        (not res["master_muted"]) and (res["media_peak"] > AUDIO_AUDIBLE_PEAK_THRESHOLD)
    )
    for sess in res["media_sessions"]:
        assert {"pid", "process", "state", "volume_pct", "muted", "peak"}.issubset(sess.keys())
        assert 0 <= sess["volume_pct"] <= 100
        assert sess["peak"] >= 0.0
