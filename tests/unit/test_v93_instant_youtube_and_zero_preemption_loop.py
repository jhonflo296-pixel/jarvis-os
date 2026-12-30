from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.browser as browser_mod
import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as win_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import LiveVoiceBridge


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v93") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_stub_runtime(tmp_path: Path) -> Any:
    vs = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    return SimpleNamespace(
        data_dir=tmp_path,
        voice=vs,
        secrets=SimpleNamespace(get_secret=lambda _k: "fake_key"),
        store=SimpleNamespace(
            query_memory=lambda *_a, **_kw: [],
            format_recent_dialogue_context=lambda **_kw: "",
            append_conversation_turn=lambda **_kw: None,
        ),
        learning=SimpleNamespace(recall_for_prompt=lambda **_kw: []),
        hermes=SimpleNamespace(
            progressive_disclosure_index=lambda **_kw: [],
            profile=SimpleNamespace(compact_summary=lambda **_kw: []),
        ),
        capture=SimpleNamespace(screen_enabled=False, last_window_title="", is_window_excluded=lambda _t: False),
        event_bus=SimpleNamespace(
            subscribe=lambda *_a, **_kw: "sub_v93",
            unsubscribe=lambda *_a, **_kw: None,
            publish=lambda *_a, **_kw: None,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


def _yt_html(payload: dict[str, Any]) -> str:
    return (
        "<!doctype html><html><head></head><body>"
        f"<script>var ytInitialData = {json.dumps(payload)};</script>"
        "</body></html>"
    )


def test_resolve_direct_youtube_watch_url_filters_shorts_ads_and_short_clips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "contents": {
            "twoColumnSearchResultsRenderer": {
                "primaryContents": {
                    "sectionListRenderer": {
                        "contents": [
                            {
                                "adSlotRenderer": {
                                    "videoRenderer": {
                                        "videoId": "ADVID123456",
                                        "title": {"runs": [{"text": "Anuncio Pagado"}]},
                                        "lengthText": {"simpleText": "3:30"},
                                        "navigationEndpoint": {
                                            "commandMetadata": {"webCommandMetadata": {"url": "/watch?v=ADVID123456"}}
                                        },
                                    }
                                }
                            },
                            {
                                "videoRenderer": {
                                    "videoId": "SHORT123456",
                                    "title": {"runs": [{"text": "Short musical"}]},
                                    "lengthText": {"simpleText": "0:45"},
                                    "navigationEndpoint": {
                                        "commandMetadata": {"webCommandMetadata": {"url": "/shorts/SHORT123456"}}
                                    },
                                }
                            },
                            {
                                "videoRenderer": {
                                    "videoId": "LIVE1234567",
                                    "title": {"runs": [{"text": "Transmision sin duracion"}]},
                                    "navigationEndpoint": {
                                        "commandMetadata": {"webCommandMetadata": {"url": "/watch?v=LIVE1234567"}}
                                    },
                                }
                            },
                            {
                                "videoRenderer": {
                                    "videoId": "TEASER12345",
                                    "title": {"runs": [{"text": "Teaser 25s"}]},
                                    "lengthText": {"simpleText": "0:25"},
                                    "navigationEndpoint": {
                                        "commandMetadata": {"webCommandMetadata": {"url": "/watch?v=TEASER12345"}}
                                    },
                                }
                            },
                            {
                                "videoRenderer": {
                                    "videoId": "LONGVID0001",
                                    "title": {"runs": [{"text": "Linkin Park - Numb (Official Video)"}]},
                                    "lengthText": {"simpleText": "3:07"},
                                    "navigationEndpoint": {
                                        "commandMetadata": {"webCommandMetadata": {"url": "/watch?v=LONGVID0001"}}
                                    },
                                }
                            },
                            {
                                "videoRenderer": {
                                    "videoId": "LONGVID0002",
                                    "title": {"simpleText": "Musica Chill Mix 2 Horas"},
                                    "lengthText": {"simpleText": "2:00:00"},
                                    "navigationEndpoint": {
                                        "commandMetadata": {"webCommandMetadata": {"url": "/watch?v=LONGVID0002"}}
                                    },
                                }
                            },
                        ]
                    }
                }
            }
        }
    }

    fake_http = SimpleNamespace(
        get=lambda *_a, **_kw: SimpleNamespace(status_code=200, text=_yt_html(payload))
    )
    monkeypatch.setattr(vis_mod, "_LAST_RESOLVED_YT_VIDEO_ID", "")

    # Deterministic selection prefers first non-Short, non-ad video >= 60s
    res_det = vis_mod.resolve_direct_youtube_watch_url("Linkin Park", randomize=False, http_client=fake_http)
    assert res_det is not None
    assert res_det["video_id"] == "LONGVID0001"
    assert res_det["url"] == "https://www.youtube.com/watch?v=LONGVID0001"
    assert res_det["title"] == "Linkin Park - Numb (Official Video)"
    assert res_det["duration"] == "3:07"

    # Random selection avoids repeating _LAST_RESOLVED_YT_VIDEO_ID when alternatives exist
    res_rand = vis_mod.resolve_direct_youtube_watch_url("musica chill", randomize=True, http_client=fake_http)
    assert res_rand is not None
    assert res_rand["video_id"] == "LONGVID0002"
    assert res_rand["url"] == "https://www.youtube.com/watch?v=LONGVID0002"

    # Graceful None on HTTP error
    err_http = SimpleNamespace(get=lambda *_a, **_kw: SimpleNamespace(status_code=503, text=""))
    assert vis_mod.resolve_direct_youtube_watch_url("rock", http_client=err_http) is None


def test_extract_youtube_play_query_es_en_results_url_and_platform_guards() -> None:
    ext = vis_mod._extract_youtube_play_query

    # Spanish generic / random (must NEVER leak "chrome" or "perfil" into the YouTube query!)
    q1 = ext("Abre Google Chrome, entra en cualquier perfil, ve a YouTube y reproduce cualquier música", "https://www.youtube.com")
    assert q1 is not None
    assert q1[0]
    assert "chrome" not in q1[0].lower()
    assert "perfil" not in q1[0].lower()
    assert q1[1] is True

    direct_search = vis_mod.build_direct_media_search_url(
        "Abre Google Chrome, entra en cualquier perfil, ve a YouTube y reproduce cualquier música aleatoria"
    )
    assert direct_search is not None
    assert "chrome" not in direct_search.lower()
    assert "perfil" not in direct_search.lower()

    # Old tab title must NOT falsely confirm navigation to the new video
    assert (
        vis_mod._is_youtube_watch_ready_title(
            "musica chill - YouTube - Google Chrome",
            expected_title="Mix Electrónica Chill 2026",
            prev_title="musica chill - YouTube - Google Chrome",
        )
        is False
    )
    assert (
        vis_mod._is_youtube_watch_ready_title(
            "Mix Electrónica Chill 2026 - YouTube - Google Chrome",
            expected_title="Mix Electrónica Chill 2026",
            prev_title="musica chill - YouTube - Google Chrome",
        )
        is True
    )

    # Spanish specific
    q2 = ext("pon Linkin Park en YouTube", "")
    assert q2 is not None
    assert "linkin park" in q2[0].lower()
    assert q2[1] is False

    # English click-on-first-video goal with quoted query
    q3 = ext("Click on the first video in the YouTube search results for 'musica chill'.", "")
    assert q3 is not None
    assert q3[0].lower() == "musica chill"

    # English generic random music
    q4 = ext("Go to YouTube and play any music", "https://www.youtube.com")
    assert q4 is not None
    assert q4[0]
    assert q4[1] is True

    # Results URL extracts search_query directly
    q5 = ext("Click the first video", "https://www.youtube.com/results?search_query=jazz+suave")
    assert q5 is not None
    assert q5[0].lower() == "jazz suave"

    # Already a direct watch URL -> None
    assert ext("play music", "https://www.youtube.com/watch?v=LONGVID0001") is None

    # Pause control or other platforms -> None
    assert ext("pausa el video en YouTube", "https://www.youtube.com") is None
    assert ext("pon lo-fi en Spotify", "") is None
    assert ext("reproduce Matrix en Netflix", "") is None


def test_results_title_and_zero_click_english_goal_guards() -> None:
    # Exact log title that slipped past v92
    assert (
        vis_mod._is_youtube_results_window_title(
            "youtube.com/results?search_query=musica+chill - Google Chrome"
        )
        is True
    )
    assert (
        vis_mod._is_youtube_results_window_title(
            "musica chill - YouTube - Google Chrome",
            "",
            query_hint="musica chill",
        )
        is True
    )
    assert (
        vis_mod._is_youtube_results_window_title(
            "Mix Música Chill 2026 - YouTube - Google Chrome",
            "",
            query_hint="musica chill",
        )
        is False
    )

    en_goal = "Click on the first video in the YouTube search results for 'musica chill'."
    assert vis_mod._is_media_play_goal(en_goal) is True
    assert (
        vis_mod._needs_media_video_click(
            en_goal,
            [{"step": 1, "action": "open_url", "url": "https://www.youtube.com/results?search_query=musica+chill", "screen_changed": True}],
            window_title="youtube.com/results?search_query=musica+chill - Google Chrome",
        )
        is True
    )
    assert (
        vis_mod._needs_media_video_click(
            en_goal,
            [{"step": 1, "action": "open_url", "url": "https://www.youtube.com/watch?v=LONGVID0001", "screen_changed": True}],
            window_title="Mix Música Chill 2026 - YouTube - Google Chrome",
            start_url="https://www.youtube.com/watch?v=LONGVID0001",
        )
        is False
    )


def test_operate_screen_and_web_direct_watch_completes_in_one_step_and_respects_extra_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    synthetic_verifier,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v93_direct_watch"), offline=True)
    decisions = synthetic_verifier(rt, lambda frame, title: "Chill Lofi" in title)
    try:
        opened_urls: list[str] = []
        decide_calls: list[str] = []

        monkeypatch.setattr(
            vis_mod,
            "resolve_direct_youtube_watch_url",
            lambda query, *, randomize=False, **_kw: {
                "video_id": "LONGVID0001",
                "title": "Chill Lofi Mix 2026",
                "duration": "1:02:10",
                "url": "https://www.youtube.com/watch?v=LONGVID0001",
                "query": query,
            },
        )
        monkeypatch.setattr(
            vis_mod,
            "_open_url_for_operator",
            lambda url, _p="", **_kw: opened_urls.append(url) or {"opened": url, "reused_window": True},
        )
        monkeypatch.setattr(vis_mod, "_focus_target_environment", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "_focus_any_browser_or_previous_window", lambda **_kw: {"ok": True})
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Chill Lofi Mix 2026 - YouTube - Google Chrome")
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            vis_mod,
            "decide_next_visual_step",
            lambda *_a, **_kw: decide_calls.append("called")
            or {"ok": True, "status": "completed", "blocker_type": "none", "action": "done", "thought": "Pantalla completa lista."},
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
                "window_title": "Chill Lofi Mix 2026 - YouTube - Google Chrome",
            },
        )

        # 1. Pure playback goal -> opens direct /watch?v= URL and finishes in 1 step WITHOUT calling Vision loop
        res, _, _ = rt.executor.execute_step(
            task_id="t_v93_direct",
            step_id="s1",
            correlation_id="c1",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube y reproduce cualquier música aleatoria",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok is True
        out = res.output
        assert out["status"] == "completed"
        assert out["direct_watch_resolved"] is True
        assert out["video_url"] == "https://www.youtube.com/watch?v=LONGVID0001"
        assert out["steps_completed"] == 1
        assert opened_urls == ["https://www.youtube.com/watch?v=LONGVID0001"]
        assert decide_calls == []

        # 2. Goal with extra post-play action ("pantalla completa") -> still proceeds into Vision loop
        res_extra, _, _ = rt.executor.execute_step(
            task_id="t_v93_extra",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Abre YouTube, reproduce música chill y ponlo en pantalla completa",
                "start_url": "https://www.youtube.com",
                "resolve_direct_video": True,
                "dry_run": True,
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res_extra.ok is True
        assert res_extra.output["status"] == "completed"
        assert res_extra.output.get("direct_watch_resolved") is not True
        assert len(decide_calls) >= 1
        assert decisions == []
    finally:
        rt.shutdown()


def test_open_or_focus_app_chrome_passes_last_used_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if win_mod.os.name != "nt":
        pytest.skip("Windows Chrome profile launch test")

    lad = tmp_path / "lad_v93"
    ls_path = lad / "Google" / "Chrome" / "User Data" / "Local State"
    ls_path.parent.mkdir(parents=True, exist_ok=True)
    ls_path.write_text(
        json.dumps(
            {
                "profile": {
                    "last_used": "Profile 1",
                    "last_active_profiles": ["Profile 1"],
                    "info_cache": {
                        "Default": {"name": "Default", "user_name": "other@example.com"},
                        "Profile 1": {"name": "1Jhon", "user_name": "jhonflo296@gmail.com"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    popens: list[list[str]] = []

    monkeypatch.setenv("LOCALAPPDATA", str(lad))
    monkeypatch.setattr(browser_mod, "CHROME_EXE", fake_chrome)
    monkeypatch.setattr(
        win_mod,
        "_resolve_installed_app_launch_target",
        lambda *_a, **_kw: ("exe", str(fake_chrome)),
    )
    monkeypatch.setattr(
        win_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: popens.append(list(cmd)) or SimpleNamespace(pid=4242),
    )

    reg = InMemoryToolRegistry()
    win_mod.register_advanced_windows_tools(reg, workspace_root=tmp_path)
    spec = reg.get("open_or_focus_app")
    assert spec is not None

    res = spec.handler({"app_name": "Google Chrome", "windows_override": [], "start_apps_override": [], "dry_run": False})
    assert res["ok"] is True
    assert res["mode"] == "launched_application"
    assert res["profile_directory"] == "Profile 1"
    assert res["profile_label"] == "jhonflo296@gmail.com"
    assert popens == [[str(fake_chrome), "--profile-directory=Profile 1"]]


@pytest.mark.asyncio
async def test_live_voice_blocks_same_turn_preemption_storm_and_allows_new_user_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 500.0}
        started = asyncio.Event()
        release = asyncio.Event()
        safety_stops: list[float] = []
        dispatched: list[dict[str, Any]] = []

        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda *_a, **_kw: safety_stops.append(clock["now"]))

        async def _fake_dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            dispatched.append({"name": name, "args": dict(args)})
            started.set()
            await release.wait()
            return {
                "ok": True,
                "status": "completed",
                "visual_decision_verified": True,
                "steps_completed": 1,
                "summary_es": "Reproduciendo música chill en YouTube.",
            }

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        # Simulate active user turn #1
        with bridge._visual_op_lock:
            bridge._user_turn_seq = 1

        t1 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {"action": "run", "goal": "Go to YouTube and search for 'musica chill'"},
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Rephrased overlapping model calls in the SAME user turn -> ZERO preemptions, exact 4-key already_running!
        expected_dup = {
            "ok": True,
            "status": "already_running",
            "deduplicated": True,
            "summary_es": "Ya estoy ejecutando esa acción en pantalla en este momento.",
        }
        clock["now"] = 502.0
        r2 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Click on the first video in the YouTube search results"},
        )
        clock["now"] = 508.5  # even past _VISUAL_DEDUP_WINDOW_S within the same user turn!
        r3 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Open YouTube and play random music"},
        )
        assert r2 == expected_dup
        assert r3 == expected_dup
        assert safety_stops == []
        assert len(dispatched) == 1

        # Complete run #1
        release.set()
        r1 = await asyncio.wait_for(t1, timeout=2.0)
        assert r1["ok"] is True and r1["status"] == "completed"

        # Rapid post-completion YouTube retry within 8.0s on the SAME user turn -> deduplicated!
        clock["now"] = 514.0
        r_post = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Search for another chill song on YouTube"},
        )
        assert r_post["deduplicated"] is True
        assert r_post["already_done_do_not_repeat"] is True
        assert len(dispatched) == 1

        # Genuinely NEW user turn via submit_text_command increments _user_turn_seq -> executes cleanly!
        bridge.submit_text_command("Ahora pon rock clásico en YouTube")
        assert bridge._user_turn_seq == 2
        clock["now"] = 515.0
        r_new_turn = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Pon rock clásico en YouTube"},
        )
        assert r_new_turn["ok"] is True
        assert r_new_turn.get("deduplicated") is not True
        assert len(dispatched) == 2
    finally:
        bridge.stop()
