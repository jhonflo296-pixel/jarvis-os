from __future__ import annotations

import json
import shutil
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import (
    LocalHeuristicPlannerProvider,
    _build_platform_media_url,
    _build_youtube_search_url,
)
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _is_media_play_goal,
    _is_youtube_results_window_title,
    _needs_media_video_click,
    _open_url_for_operator,
    _should_reject_unchanged_action_done,
    _title_matches_url_query,
    build_direct_media_search_url,
    decide_next_visual_step,
    reset_operator_url_cache,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v92") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _write_local_state(base_local_app_data: Path, payload: dict[str, Any]) -> Path:
    ls_path = base_local_app_data / "Google" / "Chrome" / "User Data" / "Local State"
    ls_path.parent.mkdir(parents=True, exist_ok=True)
    ls_path.write_text(json.dumps(payload), encoding="utf-8")
    return ls_path


def test_open_url_for_operator_dedups_search_urls_reuses_same_site_tab_and_preserves_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Windows single-window Chrome operator test")

    reset_operator_url_cache()
    popens: list[list[str]] = []
    combos: list[str] = []
    pasted: list[str] = []
    clock = {"now": 1000.0}
    fg_title = {"title": "YouTube - Google Chrome"}
    chrome_open = {"open": True}

    monkeypatch.setattr(vis_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vis_mod, "focus_chrome_foreground", lambda *_a, **_kw: chrome_open["open"])
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: fg_title["title"])
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda c: combos.append(c) or True)
    monkeypatch.setattr(
        vis_mod,
        "_paste_or_type_text",
        lambda txt, *, replace_text=False, prefer_paste=False: pasted.append(txt) or "clipboard_ctrl_v",
    )
    monkeypatch.setattr(
        vis_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: popens.append(list(cmd)) or SimpleNamespace(pid=7171),
    )
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    monkeypatch.setattr(vis_mod, "CHROME_EXE", fake_chrome)

    try:
        # 1. Direct query match helpers across platforms
        yt_search = "https://www.youtube.com/results?search_query=m%C3%BAsica+variada"
        assert _title_matches_url_query("música variada - YouTube - Google Chrome", yt_search) is True
        assert _title_matches_url_query("YouTube - Google Chrome", yt_search) is False
        assert _title_matches_url_query("rock clasico - YouTube - Google Chrome", yt_search) is False
        assert _title_matches_url_query(
            "Spotify – Search: lo-fi - Google Chrome",
            "https://open.spotify.com/search/lo-fi",
        ) is True
        assert _title_matches_url_query(
            "Billing | Cloudflare - Google Chrome",
            "https://dash.cloudflare.com/billing",
        ) is True

        # 2. Active Chrome tab ALREADY shows matching search results -> already_open=True, ZERO ctrl+t/ctrl+l/Popen
        fg_title["title"] = "música variada - YouTube - Google Chrome"
        r_dup_title = _open_url_for_operator(yt_search, dry_run=False)
        assert r_dup_title["reused_window"] is True
        assert r_dup_title["already_open"] is True
        assert r_dup_title["focused"] is True
        assert combos == [] and pasted == [] and popens == []

        # 3. Same website host with DIFFERENT search/sub-URL -> navigates IN PLACE (ctrl+l), ZERO ctrl+t!
        for site_title, next_url in (
            ("YouTube - Google Chrome", yt_search),
            ("Spotify – Web Player - Google Chrome", "https://open.spotify.com/search/jazz%20suave"),
            ("Facebook - Google Chrome", "https://www.facebook.com/search/videos/?q=cocina"),
            ("Instagram - Google Chrome", "https://www.instagram.com/explore/"),
            ("Netflix - Google Chrome", "https://www.netflix.com/search?q=matrix"),
            ("Twitch - Google Chrome", "https://www.twitch.tv/search?term=valorant"),
            ("TikTok - Google Chrome", "https://www.tiktok.com/search?q=gatos"),
            ("Inicio / X - Google Chrome", "https://x.com/messages"),
            ("Recibidos - Gmail - Google Chrome", "https://mail.google.com/mail/u/0/#sent"),
            ("Overview | Cloudflare - Google Chrome", "https://dash.cloudflare.com/billing"),
        ):
            combos.clear()
            pasted.clear()
            fg_title["title"] = site_title
            res_same_site = _open_url_for_operator(next_url, dry_run=False)
            assert res_same_site["reused_window"] is True, next_url
            assert res_same_site["already_open"] is False, next_url
            assert res_same_site["reused_same_site_tab"] is True, next_url
            assert res_same_site["reused_blank_tab"] is False, next_url
            assert combos == ["ctrl+l", "enter"], (site_title, next_url, combos)
            assert pasted == [next_url], (site_title, next_url, pasted)
            assert popens == []

        # 4. Exact normalized URL repeated within 15s while Chrome is still on that host -> already_open=True!
        combos.clear()
        pasted.clear()
        clock["now"] = 1005.0
        fg_title["title"] = "YouTube - Google Chrome"
        r_recent = _open_url_for_operator(
            "https://youtube.com/results?search_query=m%C3%BAsica%20variada",
            dry_run=False,
        )
        assert r_recent["reused_window"] is True
        assert r_recent["already_open"] is True
        assert combos == [] and pasted == [] and popens == []

        # After 15s window expires, navigating to YouTube search from homepage works in place again (ctrl+l)
        clock["now"] = 1016.0
        r_after_exp = _open_url_for_operator(yt_search, dry_run=False)
        assert r_after_exp["already_open"] is False
        assert r_after_exp["reused_same_site_tab"] is True
        assert combos == ["ctrl+l", "enter"]

        # 5. Cross-site navigation STILL opens ONE new tab in same window via ctrl+t
        combos.clear()
        pasted.clear()
        fg_title["title"] = "YouTube - Google Chrome"
        r_cross = _open_url_for_operator("https://mail.google.com", dry_run=False)
        assert r_cross["reused_window"] is True
        assert r_cross["reused_same_site_tab"] is False
        assert r_cross["reused_blank_tab"] is False
        assert combos == ["ctrl+t", "enter"]
        assert pasted == ["https://mail.google.com"]
        assert popens == []

        # 6. Fresh-launch fallback (no Chrome window open) preserves Profile 1 from Chrome Local State
        lad = tmp_path / "lad_v92"
        _write_local_state(
            lad,
            {
                "profile": {
                    "last_used": "Profile 1",
                    "last_active_profiles": ["Profile 1"],
                    "info_cache": {
                        "Default": {"name": "Default", "user_name": "other@example.com"},
                        "Profile 1": {"name": "1Jhon", "user_name": "jhonflo296@gmail.com"},
                    },
                }
            },
        )
        monkeypatch.setenv("LOCALAPPDATA", str(lad))
        chrome_open["open"] = False
        r_fresh = _open_url_for_operator("https://www.youtube.com/results?search_query=lofi", dry_run=False)
        assert r_fresh["reused_window"] is False
        assert r_fresh["profile_directory"] == "Profile 1"
        assert r_fresh["profile_label"] == "jhonflo296@gmail.com"
        assert len(popens) == 1
        assert "--profile-directory=Profile 1" in popens[0]
        assert popens[0][-1] == "https://www.youtube.com/results?search_query=lofi"
    finally:
        reset_operator_url_cache()


def test_open_chrome_for_social_reuses_existing_window_without_second_chrome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if vis_mod.os.name != "nt":
        pytest.skip("Windows Chrome social reuse test")

    reset_operator_url_cache()
    vis_mod.reset_outbound_send_history()
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    popens: list[list[str]] = []
    operator_opens: list[tuple[str, str]] = []

    monkeypatch.setattr(vis_mod, "CHROME_EXE", fake_chrome)
    monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        vis_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: popens.append(list(cmd)) or SimpleNamespace(pid=9901),
    )
    monkeypatch.setattr(
        vis_mod,
        "_open_url_for_operator",
        lambda url, prof="", **_kw: operator_opens.append((url, prof)) or {"opened": url, "reused_window": True},
    )
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "YouTube - Google Chrome")
    monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (int(x), int(y)))
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 123)
    monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *a, **kw: [{"name": "Chat con: Ana"}])
    monkeypatch.setattr(vis_mod, "send_unicode_text", lambda txt: len(txt.encode("utf-16-le")))
    monkeypatch.setattr(vis_mod, "send_vk_combo", lambda _k: True)

    cap = SimpleNamespace(
        capture_screen=lambda **_kw: {"ok": True, "width": 1920, "height": 1080, "jpeg_bytes": b"fake"},
        screen_enabled=True,
        last_window_title="YouTube - Google Chrome",
    )
    sec = SimpleNamespace(get_secret=lambda _k: "")
    reg = InMemoryToolRegistry()
    vis_mod.register_visual_agent_tools(reg, capture_service=cap, secrets=sec, data_dir=tmp_path)  # type: ignore[arg-type]
    spec = reg.get("send_social_message")
    assert spec is not None

    try:
        res = spec.handler(
            {
                "platform": "whatsapp",
                "message": "Hola desde v92",
                "dry_run": False,
                "window_title_override": "YouTube - Google Chrome",
                "grounding_override": {"found": True, "x_norm": 500, "y_norm": 900, "element_label": "Mensaje"},
            }
        )
        assert res["ok"] is True
        assert res["opened_chrome"] is True
        assert operator_opens == [("https://web.whatsapp.com", "")]
        assert popens == []
    finally:
        vis_mod.reset_outbound_send_history()
        reset_operator_url_cache()


def test_should_reject_unchanged_action_done_catches_missed_click_after_open_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    # Unit contract: open_url(True) followed by click(False) MUST still reject hallucinated done!
    open_plus_missed = [
        {"step": 1, "action": "open_url", "screen_changed": True},
        {"step": 2, "action": "click", "screen_changed": False},
    ]
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en Agregar sitio en Cloudflare",
            open_plus_missed,
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is True
    )
    # Only open_url (no interactive steps yet) -> False (handled separately by media click guard)
    assert (
        _should_reject_unchanged_action_done(
            "Abre Cloudflare y haz clic en Agregar",
            [{"step": 1, "action": "open_url", "screen_changed": True}],
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )
    # Once a second click changes the screen -> False (allow completion)
    assert (
        _should_reject_unchanged_action_done(
            "Haz clic en Agregar sitio en Cloudflare",
            [*open_plus_missed, {"step": 3, "action": "click", "screen_changed": True}],
            has_override=False,
            dry_run=False,
            unchanged_retries=0,
        )
        is False
    )

    # End-to-end operate_screen_and_web with start_url + missed click + extra 0.28s SPA settle check
    rt = build_runtime(_isolated_repo(tmp_path, "v92_start_url_missed"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: len(clicks) == 2 and "Add a site | Cloudflare" in title)
    try:
        sleeps: list[float] = []
        clicks: list[tuple[int, int]] = []
        notes: list[str] = []

        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _p="", **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod, "_visual_interruptible_wait", lambda s: sleeps.append(float(s)) or True)

        cap_seq = [
            ("Overview | Cloudflare - Google Chrome", True),  # step 1 pre
            ("Overview | Cloudflare - Google Chrome", False),  # step 1 post 0.08s
            ("Overview | Cloudflare - Google Chrome", False),  # step 1 post 0.10s
            ("Overview | Cloudflare - Google Chrome", False),  # step 1 post 0.28s SPA settle
            ("Overview | Cloudflare - Google Chrome", False),  # step 2 pre (done rejected)
            ("Overview | Cloudflare - Google Chrome", False),  # step 3 pre
            ("Add a site | Cloudflare - Google Chrome", True),  # step 3 post 0.08s
            ("Add a site | Cloudflare - Google Chrome", True),  # step 4 pre
        ]
        cap_idx = {"i": 0}

        def _fake_cap(**_kw: Any) -> dict[str, Any]:
            t, ch = cap_seq[min(cap_idx["i"], len(cap_seq) - 1)]
            cap_idx["i"] += 1
            return {
                "ok": True,
                "blocked": False,
                "width": 1920,
                "height": 1080,
                "jpeg_bytes": b"fake",
                "screen_changed": ch,
                "window_title": t,
            }

        monkeypatch.setattr(rt.capture, "capture_screen", _fake_cap)

        scripted = [
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "x_norm": 300, "y_norm": 200, "px": 576, "py": 216, "has_coords": True, "element_label": "Add a site", "thought": "Clic inicial"},
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Listo."},
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "x_norm": 310, "y_norm": 210, "px": 595, "py": 227, "has_coords": True, "element_label": "Add a site", "thought": "Clic corregido"},
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Formulario Add a site abierto."},
        ]
        dec_idx = {"i": 0}

        def _fake_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            notes.append(str(kw.get("resume_note") or ""))
            out = scripted[min(dec_idx["i"], len(scripted) - 1)]
            dec_idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _fake_decide)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v92_miss",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Haz clic en Add a site en Cloudflare",
                "start_url": "https://dash.cloudflare.com",
                "speed": "turbo",
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.output["status"] == "completed"
        assert clicks == [(576, 216), (595, 227)]
        assert "cambio_pantalla=False" in notes[2]
        assert sleeps[:3] == [pytest.approx(0.08), pytest.approx(0.10), pytest.approx(0.28)]
        assert decisions == [True]
    finally:
        rt.shutdown()


def test_youtube_and_multiplatform_media_playback_guards_and_prompt_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    # Keep test_v89 contract intact: build_direct_media_search_url returns None for Spotify
    assert build_direct_media_search_url("pon una música relajante en Spotify") is None
    assert build_direct_media_search_url("pon música variada en YouTube") == (
        "https://www.youtube.com/results?search_query=m%C3%BAsica+variada"
    )

    yt_url = "https://www.youtube.com/results?search_query=m%C3%BAsica+variada"
    assert _is_youtube_results_window_title("YouTube - Google Chrome") is True
    assert _is_youtube_results_window_title("(3) YouTube - Google Chrome") is True
    assert _is_youtube_results_window_title("música variada - YouTube - Google Chrome", yt_url) is True
    assert _is_youtube_results_window_title("Mix Música Variada 2026 | Éxitos - YouTube - Google Chrome", yt_url) is False
    assert _is_youtube_results_window_title("Spotify - Google Chrome") is False

    # _is_media_play_goal covers all media platforms and rejects pause/non-play goals
    for play_goal in (
        "pon una música variada en YouTube",
        "pon una música relajante en Spotify",
        "pon jazz en YouTube Music",
        "reproduce lo-fi en SoundCloud",
        "pon Valorant en Twitch",
        "reproduce Matrix en Netflix",
        "pon un video de gatos en TikTok",
        "reproduce un video de cocina en Facebook",
    ):
        assert _is_media_play_goal(play_goal) is True, play_goal

    for non_play in (
        "pausa el video en YouTube",
        "abre Spotify",
        "lee los comentarios en YouTube",
        "revisa mis suscripciones en Netflix",
    ):
        assert _is_media_play_goal(non_play) is False, non_play

    # _needs_media_video_click rejects YouTube done when still on results title OR missed clicks
    open_step = {"step": 1, "action": "open_url", "url": yt_url, "screen_changed": True}
    missed_click = {"step": 2, "action": "click", "screen_changed": False}
    hover_click = {"step": 2, "action": "click", "screen_changed": True}
    assert _needs_media_video_click("pon música variada en YouTube", [open_step]) is True
    assert _needs_media_video_click(
        "pon música variada en YouTube",
        [open_step, hover_click],
        window_title="música variada - YouTube - Google Chrome",
        start_url=yt_url,
    ) is True
    assert _needs_media_video_click(
        "pon música variada en YouTube",
        [open_step, missed_click],
        window_title="Mix Música Variada 2026 - YouTube - Google Chrome",
        start_url=yt_url,
    ) is True
    assert _needs_media_video_click(
        "pon música variada en YouTube",
        [open_step, hover_click],
        window_title="Mix Música Variada 2026 - YouTube - Google Chrome",
        start_url=yt_url,
    ) is False

    # Multi-platform media play (Spotify, SoundCloud, etc.) rejects nav-only or missed clicks
    sp_open = {"step": 1, "action": "open_url", "url": "https://open.spotify.com/search/lo-fi", "screen_changed": True}
    assert _needs_media_video_click("pon lo-fi en Spotify", [sp_open]) is True
    assert _needs_media_video_click("pon lo-fi en Spotify", [sp_open, missed_click]) is True
    assert _needs_media_video_click("pon lo-fi en Spotify", [sp_open, hover_click]) is False

    # Prompt Rule 6 & Rule 7 contain universal single-window and title-click/unmute directives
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
                            {"type": "text", "text": '{"status": "continue", "action": "click", "x_norm": 400, "y_norm": 350, "element_label": "Título del video"}'}
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    step = decide_next_visual_step(b"fake", 1920, 1080, "pon música en Spotify", api_key="test-key")
    assert step["ok"] is True
    prompt = captured_prompts[0]
    for tok in (
        "UNA SOLA VENTANA",
        "navigate_tab",
        "REGLAS DE VIDEO / YOUTUBE / MULTIMEDIA",
        "youtube.com/results",
        "Saltar anuncio",
        "hotkey='k'",
        "hotkey='m'",
        "space",
        "0 pasos",
        "TÍTULO de texto",
        "Spotify",
        "SoundCloud",
        "Netflix",
    ):
        assert tok in prompt, f"Missing prompt token: {tok}"

    # End-to-end Spotify play rejects premature done after open_url, clicks Play, then completes
    rt = build_runtime(_isolated_repo(tmp_path, "v92_spotify"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: sp_clicks == [(806, 389)] and "Spotify" in title)
    try:
        sp_clicks: list[tuple[int, int]] = []
        sp_notes: list[str] = []
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _p="", **_kw: {"opened": url, "reused_window": True},
        )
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
                "window_title": "Spotify – Search: lo-fi - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: sp_clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        sp_script = [
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Abierto."},
            {"ok": True, "status": "continue", "blocker_type": "none", "action": "click", "x_norm": 420, "y_norm": 360, "px": 806, "py": 389, "has_coords": True, "element_label": "Play lo-fi", "thought": "Reproduciendo."},
            {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Lo-fi sonando en Spotify."},
        ]
        sp_idx = {"i": 0}

        def _sp_decide(*_a: Any, **kw: Any) -> dict[str, Any]:
            sp_notes.append(str(kw.get("resume_note") or ""))
            out = sp_script[min(sp_idx["i"], len(sp_script) - 1)]
            sp_idx["i"] += 1
            return out

        monkeypatch.setattr(vis_mod, "decide_next_visual_step", _sp_decide)
        res_sp, _, _ = rt.executor.execute_step(
            task_id="t_v92_sp",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "pon lo-fi en Spotify",
                "start_url": "https://open.spotify.com/search/lo-fi",
                "speed": "turbo",
                "dry_run": False,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_sp.ok and res_sp.output["status"] == "completed"
        assert sp_clicks == [(806, 389)]
        assert "REPRODUCCIÓN" in sp_notes[1]
        assert decisions == [True]
    finally:
        rt.shutdown()


def test_os_clamped_cursor_does_not_false_yield_while_real_takeover_still_yields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v92_cursor_clamp"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: p_idx["i"] >= 2 and "Panel" in title)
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
                "window_title": "Panel - Google Chrome",
            },
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        # Case 1: OS clamps SetCursorPos (pre=(200,200), post=(204,203) <= 12px away) -> MUST NOT false-yield!
        pos_seq = [(200, 200), (204, 203), (204, 203), (204, 203), (204, 203)]
        p_idx = {"i": 0}

        def _clamped_pos() -> tuple[int, int]:
            val = pos_seq[min(p_idx["i"], len(pos_seq) - 1)]
            p_idx["i"] += 1
            return val

        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", _clamped_pos)
        res_ok, _, _ = rt.executor.execute_step(
            task_id="t_v92_clamp_ok",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Clic en botón bloqueado por DPI",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Botón"},
                    {"status": "completed", "action": "done", "thought": "Completado sin falso yield."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_ok.ok and res_ok.output["status"] == "completed"

        # Case 2: User genuinely yanks physical mouse far away (pre=(200,200), post=(1500,900)) -> MUST yield!
        yank_seq = [(200, 200), (1500, 900), (1500, 900)]
        y_idx = {"i": 0}

        def _yanked_pos() -> tuple[int, int]:
            val = yank_seq[min(y_idx["i"], len(yank_seq) - 1)]
            y_idx["i"] += 1
            return val

        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", _yanked_pos)
        res_yield, _, _ = rt.executor.execute_step(
            task_id="t_v92_real_yield",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Clic interrumpido por usuario",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Botón"},
                    {"status": "completed", "action": "done"},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert not res_yield.ok and not res_yield.verified and res_yield.output["status"] == "yielded_to_user"
        assert decisions == [True]
    finally:
        rt.shutdown()


def test_clean_step_free_autonomous_cursor_and_default_live_overlay_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v92_clean_cursor"), offline=True)
    clicks = []
    decisions = synthetic_verifier(rt, lambda frame, title: clicks == [(960, 540)])
    cursor_events: list[dict[str, Any]] = []
    guidance_events: list[dict[str, Any]] = []
    sub_c = rt.event_bus.subscribe("agent.cursor", lambda _t, p: cursor_events.append(dict(p)))
    sub_g = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(dict(p)))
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
                "window_title": "YouTube - Google Chrome",
            },
        )
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _p="", **_kw: {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_navigate_chrome_tab_url", lambda url, **_kw: url)
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_get_physical_cursor_pos", lambda: None)
        monkeypatch.setattr(vis_mod, "perform_click_at", lambda x, y, **_kw: clicks.append((int(x), int(y))) or (int(x), int(y)))
        monkeypatch.setattr(vis_mod.time, "sleep", lambda _s: None)

        res, _, _ = rt.executor.execute_step(
            task_id="t_v92_clean",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Operar sin etiquetas de paso",
                "start_url": "https://www.youtube.com",
                "speed": "turbo",
                "dry_run": False,
                "override_steps": [
                    {"status": "continue", "action": "open_url", "url": "https://open.spotify.com"},
                    {"status": "continue", "action": "navigate_tab", "url": "https://open.spotify.com/search/jazz"},
                    {"status": "continue", "action": "open_app", "app_name": "Notepad"},
                    {"status": "continue", "action": "click", "x_norm": 500, "y_norm": 500, "element_label": "Play"},
                    {"status": "completed", "action": "done", "thought": "Listo."},
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.output["status"] == "completed"
        # Default live_overlay is False -> ZERO guidance callouts emitted during autonomous act!
        assert [e for e in guidance_events if e.get("action") == "show"] == []
        # Cursor thinking events carry clean empty label (zero "Paso X/Y: evaluando", zero "Abriendo ...", zero "Navegando ...")
        thinking_labels = [str(e.get("label") or "") for e in cursor_events if e.get("state") == "thinking"]
        assert thinking_labels
        assert all(lbl == "" for lbl in thinking_labels), thinking_labels
        assert not any("Paso " in str(e.get("label") or "") for e in cursor_events)
        assert decisions == [True]
    finally:
        rt.event_bus.unsubscribe(sub_c)
        rt.event_bus.unsubscribe(sub_g)
        rt.shutdown()


@pytest.mark.parametrize(
    ("goal", "expected_prefix", "expected_query_substr"),
    [
        ("Pon una música en Spotify", "https://open.spotify.com/search/", "música"),
        ("Pon música relajante en Spotify", "https://open.spotify.com/search/", "relajante"),
        ("Reproduce lo-fi en SoundCloud", "https://soundcloud.com/search?q=", "lo-fi"),
        ("Pon jazz en YouTube Music", "https://music.youtube.com/search?q=", "jazz"),
        ("Pon Valorant en Twitch", "https://www.twitch.tv/search?term=", "valorant"),
        ("Pon una película de acción en Netflix", "https://www.netflix.com/search?q=", "acción"),
        ("Pon un video de gatitos en TikTok", "https://www.tiktok.com/search?q=", "gatitos"),
        ("Pon un video de cocina en Facebook", "https://www.facebook.com/search/videos/?q=", "cocina"),
        ("Pon música variada en YouTube", "https://www.youtube.com/results?search_query=", "variada"),
    ],
)
def test_llm_multiplatform_media_routing_and_direct_urls(
    goal: str,
    expected_prefix: str,
    expected_query_substr: str,
) -> None:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    planner = CognitivePlanner(router, InMemoryToolRegistry())

    assert _build_youtube_search_url("Pon una música relajante en YouTube") == (
        "https://www.youtube.com/results?search_query=m%C3%BAsica+relajante"
    )
    direct = _build_platform_media_url(goal)
    assert direct is not None and direct.startswith(expected_prefix), (goal, direct)

    steps, ok = heuristic._plan_clauses(goal)
    assert ok is True and len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    args = steps[0]["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    start_url = str(args.get("start_url") or "")
    assert start_url.startswith(expected_prefix), (goal, start_url)
    decoded = urllib.parse.unquote_plus(start_url).lower()
    assert expected_query_substr in decoded, (goal, decoded)
    # Casual chat stays non-tool
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False


def test_llm_merge_browser_and_visual_cascade_collapses_all_sites_and_preserves_messaging() -> None:
    heuristic = LocalHeuristicPlannerProvider()

    for compound_goal, expected_prefix in (
        ("Abre Spotify y luego pon lo-fi", "https://open.spotify.com/search/"),
        ("Abre YouTube y luego pon música relajante", "https://www.youtube.com/results?search_query="),
        ("Abre SoundCloud; reproduce jazz", "https://soundcloud.com/search?q="),
        ("Abre Chrome, abre Netflix y luego pon Matrix", "https://www.netflix.com/search?q="),
        ("Abre Spotify y luego pon música relajante en Spotify", "https://open.spotify.com/search/"),
    ):
        steps, ok = heuristic._plan_clauses(compound_goal)
        assert ok is True and len(steps) == 1, (compound_goal, steps)
        assert steps[0]["tool_name"] == "operate_screen_and_web"
        assert str(steps[0]["arguments"].get("start_url") or "").startswith(expected_prefix), (compound_goal, steps)

    # Direct cascade merge: same-site open_browser_url + operate_screen_and_web with deeper start_url -> 1 step
    collapsed = heuristic._merge_browser_and_visual_cascade(
        [
            {
                "step_id": "c1_s1",
                "tool_name": "open_browser_url",
                "arguments": {"url": "https://open.spotify.com"},
                "depends_on": [],
            },
            {
                "step_id": "c2_s1",
                "tool_name": "operate_screen_and_web",
                "arguments": {
                    "action": "run",
                    "goal": "pon jazz en Spotify",
                    "start_url": "https://open.spotify.com/search/jazz",
                },
                "depends_on": ["c1_s1"],
            },
        ],
        full_goal="Abre Spotify y luego pon jazz en Spotify",
    )
    assert len(collapsed) == 1
    assert collapsed[0]["tool_name"] == "operate_screen_and_web"
    assert collapsed[0]["arguments"]["start_url"] == "https://open.spotify.com/search/jazz"

    # Social messaging on Facebook is NOT hijacked by media play routing
    msg_steps, msg_ok = heuristic._plan_clauses("Pon un mensaje en Facebook a Ana diciendo hola")
    assert msg_ok is True and len(msg_steps) == 1
    assert msg_steps[0]["tool_name"] == "send_social_message"

    msg2_steps, msg2_ok = heuristic._plan_clauses("Ponle hola en Facebook")
    assert msg2_ok is True and len(msg2_steps) == 1
    assert msg2_steps[0]["tool_name"] == "send_social_message"
