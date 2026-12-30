from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.tools.visual_agent as vis_mod
import jarvis.voice.live_session as live_mod
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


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
            subscribe=lambda *_a, **_kw: "sub_v92",
            unsubscribe=lambda *_a, **_kw: None,
            publish=lambda *_a, **_kw: None,
        ),
        logger=SimpleNamespace(info=lambda *_a, **_kw: None, warning=lambda *_a, **_kw: None),
        router=SimpleNamespace(offline_only=False),
        audit=SimpleNamespace(record=lambda *_a, **_kw: None),
    )


def test_normalize_visual_start_url_and_window_title_host_matching() -> None:
    norm = LiveVoiceBridge._normalize_visual_start_url
    assert norm("") == ""
    assert norm("   ") == ""
    assert norm("HTTPS://WWW.YouTube.COM/") == "https://youtube.com"
    assert norm("https://www.youtube.com") == "https://youtube.com"
    assert norm("https://youtube.com/") == "https://youtube.com"
    assert (
        norm("https://www.youtube.com/results?search_query=m%C3%BAsica+variada")
        == norm("https://youtube.com/results/?search_query=m%C3%BAsica%20variada")
        == norm("https://www.youtube.com/results?search_query=música+variada")
    )
    assert (
        norm("https://www.youtube.com/watch?v=AbCdEf&t=30")
        == norm("https://youtube.com/watch?t=30&v=AbCdEf#player")
    )
    assert norm("http://localhost:3000/app/") == "http://localhost:3000/app"
    assert norm("https://www.spotify.com:443/") == "https://spotify.com"

    match = LiveVoiceBridge._window_title_matches_url_host
    # Positive matches across major platforms
    assert match("música variada - YouTube - Google Chrome", "https://www.youtube.com/results?search_query=m%C3%BAsica+variada") is True
    assert match("YouTube Music - Google Chrome", "https://music.youtube.com/search?q=lofi") is True
    assert match("Spotify – Web Player - Google Chrome", "https://open.spotify.com/search/rock") is True
    assert match("Facebook - Google Chrome", "https://www.facebook.com/") is True
    assert match("Instagram - Google Chrome", "https://www.instagram.com/direct/inbox/") is True
    assert match("Recibidos (4) - jhon@gmail.com - Gmail - Google Chrome", "https://mail.google.com/mail/u/0/#inbox") is True
    assert match("Home / X - Google Chrome", "https://x.com/home") is True
    assert match("X - Google Chrome", "https://x.com") is True
    assert match("Twitter - Google Chrome", "https://x.com/messages") is True
    assert match("Netflix - Google Chrome", "https://www.netflix.com/browse") is True
    assert match("Twitch - Google Chrome", "https://www.twitch.tv/directory") is True
    assert match("TikTok - Make Your Day - Google Chrome", "https://www.tiktok.com") is True
    assert match("Cloudflare Dashboard - Google Chrome", "https://dash.cloudflare.com/") is True

    # Negative guards: never false-match browser suffix, other sites, blank tabs, or non-Chrome windows
    assert match("Netflix - Google Chrome", "https://x.com") is False
    assert match("Dropbox - Google Chrome", "https://x.com") is False
    assert match("YouTube - Google Chrome", "https://www.google.com") is False
    assert match("Google - Google Chrome", "https://www.google.com") is True
    assert match("YouTube - Google Chrome", "https://mail.google.com") is False
    assert match("Nueva pestaña - Google Chrome", "https://www.youtube.com") is False
    assert match("YouTube - Bloc de notas", "https://www.youtube.com") is False
    assert match("", "https://www.youtube.com") is False


@pytest.mark.asyncio
async def test_bilingual_es_en_inflight_dedup_via_matching_start_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        started = asyncio.Event()
        release = asyncio.Event()
        dispatched: list[dict[str, Any]] = []
        safety_stops: list[float] = []

        monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda *_a, **_kw: safety_stops.append(time.monotonic()))

        async def _fake_dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            dispatched.append({"name": name, "args": dict(args)})
            started.set()
            await release.wait()
            return {"ok": True, "visual_decision_verified": True, "status": "completed", "steps_completed": 1, "summary_es": "YouTube abierto."}

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        t1 = asyncio.create_task(
            bridge._run_voice_tool_body(
                "operate_screen_and_web",
                {
                    "action": "run",
                    "mode": "act",
                    "speed": "turbo",
                    "goal": "Abrir YouTube en una nueva pestaña.",
                    "start_url": "https://www.youtube.com",
                },
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert bridge._visual_op_inflight is True

        # 2.5s-style bilingual EN duplicate with same start_url -> MUST dedup without preempting!
        res_en = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "mode": "act",
                "speed": "turbo",
                "goal": "Open YouTube in a new tab.",
                "start_url": "https://youtube.com/",
            },
        )
        assert res_en == {
            "ok": True,
            "status": "already_running",
            "deduplicated": True,
            "summary_es": "Ya estoy ejecutando esa acción en pantalla en este momento.",
        }
        assert safety_stops == []
        assert len(dispatched) == 1

        release.set()
        res1 = await asyncio.wait_for(t1, timeout=2.0)
        assert res1["ok"] is True and res1["status"] == "completed"
        assert bridge._visual_op_inflight is False
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_post_completion_rapid_refire_dedup_cooldown_and_new_goal_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    assert bridge._VISUAL_POST_DONE_DEDUP_WINDOW_S == pytest.approx(3.5)
    try:
        clock = {"now": 1000.0}
        dispatched: list[dict[str, Any]] = []
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: "música variada - YouTube - Google Chrome")

        async def _fake_dispatch(name: str, args: dict[str, Any]) -> dict[str, Any]:
            dispatched.append(dict(args))
            return {
                "ok": True,
                "status": "completed",
                "visual_decision_verified": True,
                "steps_completed": 2,
                "summary_es": "Reproduciendo música variada en YouTube.",
            }

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        # 1. First run completes at t=1000.0
        res1 = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Pon música variada en YouTube",
                "start_url": "https://www.youtube.com/results?search_query=m%C3%BAsica+variada",
            },
        )
        assert res1["ok"] is True and res1["status"] == "completed"
        assert res1.get("deduplicated") is not True
        assert len(dispatched) == 1

        # 2. Rapid bilingual re-fire 0.8s later with same start_url -> deduplicated, NOT re-dispatched!
        clock["now"] = 1000.8
        res_dup_url = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Play varied music on YouTube",
                "start_url": "https://youtube.com/results/?search_query=m%C3%BAsica%20variada",
            },
        )
        assert res_dup_url["ok"] is True
        assert res_dup_url["status"] == "completed"
        assert res_dup_url["deduplicated"] is True
        assert res_dup_url["already_done_do_not_repeat"] is True
        assert len(dispatched) == 1

        # 3. Rapid re-fire 1.4s later with same goal (no start_url) and prior steps_completed=2 -> deduplicated!
        clock["now"] = 1001.4
        res_dup_goal = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "pon musica variada en youtube",
            },
        )
        assert res_dup_goal["deduplicated"] is True
        assert res_dup_goal["already_done_do_not_repeat"] is True
        assert len(dispatched) == 1

        # 4. Genuinely different new goal within 3.5s -> MUST execute normally!
        clock["now"] = 1002.0
        res_diff = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Abre mi correo en Gmail y revisa mensajes nuevos",
                "start_url": "https://mail.google.com",
            },
        )
        assert res_diff["ok"] is True
        assert res_diff.get("deduplicated") is not True
        assert len(dispatched) == 2

        # 5. Same goal/URL AFTER 3.5s cooldown expires -> MUST execute normally!
        clock["now"] = 1006.0
        res_after = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Abre mi correo en Gmail y revisa mensajes nuevos",
                "start_url": "https://mail.google.com",
            },
        )
        assert res_after["ok"] is True
        assert res_after.get("deduplicated") is not True
        assert len(dispatched) == 3
    finally:
        bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_status", "site_url", "fg_title"),
    [
        (
            "yielded_to_user",
            "https://www.youtube.com/results?search_query=m%C3%BAsica+variada",
            "música variada - YouTube - Google Chrome",
        ),
        (
            "unverified",
            "https://open.spotify.com/search/lofi",
            "Spotify – Web Player - Google Chrome",
        ),
        (
            "yielded_to_user",
            "https://www.facebook.com/",
            "Facebook - Google Chrome",
        ),
    ],
)
async def test_redundant_start_url_stripped_on_retry_when_site_already_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_status: str,
    site_url: str,
    fg_title: str,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    assert bridge._VISUAL_SAME_URL_STRIP_WINDOW_S == pytest.approx(25.0)
    try:
        clock = {"now": 2000.0}
        fg_box = {"title": fg_title}
        dispatched: list[dict[str, Any]] = []
        statuses = [first_status, "completed", "completed", "completed", "completed"]

        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(live_mod, "get_foreground_window_title", lambda: fg_box["title"])

        async def _fake_dispatch(_name: str, args: dict[str, Any]) -> dict[str, Any]:
            idx = len(dispatched)
            dispatched.append(dict(args))
            st = statuses[min(idx, len(statuses) - 1)]
            out: dict[str, Any] = {"ok": st != "unverified", "status": st, "steps_completed": 1}
            if idx == 0:
                out["steps_log"] = [{"step": 1, "action": "open_url", "url": site_url}]
            return out

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        # 1. First run opens start_url and stops with yielded_to_user / unverified
        await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Reproduce contenido en el sitio", "start_url": site_url},
        )
        assert len(dispatched) == 1
        assert dispatched[0]["start_url"] == site_url

        # 2. Retry 0.8s later while Chrome is ALREADY on that host -> start_url stripped + focus_browser=True!
        clock["now"] = 2000.8
        caller_args = {"action": "run", "goal": "Haz clic en el primer resultado", "start_url": site_url}
        res_retry = await bridge._run_voice_tool_body("operate_screen_and_web", caller_args)
        assert res_retry["status"] == "completed"
        assert len(dispatched) == 2
        assert "start_url" not in dispatched[1]
        assert "url" not in dispatched[1]
        assert dispatched[1]["focus_browser"] is True
        # Original caller dict is never mutated
        assert caller_args["start_url"] == site_url

        # 3. Explicit profile_hint MUST preserve start_url (never stripped)
        clock["now"] = 2005.0
        await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {
                "action": "run",
                "goal": "Abrir en perfil chanchito",
                "start_url": site_url,
                "profile_hint": "chanchito",
            },
        )
        assert len(dispatched) == 3
        assert dispatched[2]["start_url"] == site_url

        # 4. Different foreground Chrome site MUST preserve start_url
        clock["now"] = 2010.0
        fg_box["title"] = "Recibidos - Gmail - Google Chrome"
        await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Volver al sitio", "start_url": site_url},
        )
        assert len(dispatched) == 4
        assert dispatched[3]["start_url"] == site_url

        # 5. After 25.0s strip window expires, start_url is preserved even if title matches
        clock["now"] = 2040.0
        fg_box["title"] = fg_title
        await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Reabrir tras expirar ventana", "start_url": site_url},
        )
        assert len(dispatched) == 5
        assert dispatched[4]["start_url"] == site_url
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_suppress_screen_until_bumped_after_successful_visual_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        clock = {"now": 500.0}
        monkeypatch.setattr(live_mod.time, "monotonic", lambda: clock["now"])

        results = [
            {"ok": True, "visual_decision_verified": True, "status": "completed", "steps_completed": 1},
            {"ok": False, "status": "failed", "error": "boom"},
        ]
        idx = {"i": 0}

        async def _fake_dispatch(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
            out = results[idx["i"]]
            idx["i"] += 1
            return out

        monkeypatch.setattr(bridge, "_dispatch_delegated_tool", _fake_dispatch)

        assert bridge._suppress_screen_until == 0.0
        res_ok = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Reproduce video en YouTube"},
        )
        assert res_ok["ok"] is True
        assert bridge._suppress_screen_until == pytest.approx(501.8)

        # Failed run must NOT bump _suppress_screen_until further
        clock["now"] = 510.0
        res_fail = await bridge._run_voice_tool_body(
            "operate_screen_and_web",
            {"action": "run", "goal": "Otro objetivo distinto"},
        )
        assert res_fail["ok"] is False
        assert bridge._suppress_screen_until == pytest.approx(501.8)
    finally:
        bridge.stop()


def test_v92_live_voice_budgets_28_tokens_and_silent_directive_rules(tmp_path: Path) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    mandatory_28 = (
        "Eres NOVA",
        "EJECUCIÓN SILENCIOSA",
        "CONFIRMACIÓN ÚNICA AL FINAL",
        "VERIFICACIÓN WEB PRIMERO",
        "NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA",
        "control_laptop_system",
        "supervised_self_improve",
        "NO interrogues",
        "como inteligencia artificial no puedo dar opiniones",
        "No tengo la capacidad de reír",
        "operate_screen_and_web",
        "no tengo cursor",
        "guide_on_screen",
        'mode="guide"',
        "escalate_last_guide",
        "steer",
        "Esc",
        "open_or_focus_app",
        "target_app",
        "start_url",
        "control_chrome_tabs",
        "es un acceso directo al navegador",
        "Skydive",
        "SkyDrive",
        "OneDrive",
        "web_search",
        "no puedo acceder",
        "suscripciones",
    )
    assert len(mandatory_28) == 28
    for tok in mandatory_28:
        assert tok in VOICE_LIVE_COMPACT_INSTRUCTION, f"Missing compact token: {tok}"

    rt = _make_stub_runtime(tmp_path)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")  # type: ignore[arg-type]
    try:
        rt.voice.set_skydive_silent_mode(False, source="test")
        normal_instr = bridge._build_live_system_instruction("Richie")
        assert "MODO SKYDIVE SILENCIOSO ACTIVO" not in normal_instr

        rt.voice.set_skydive_silent_mode(True, source="test")
        silent_instr = bridge._build_live_system_instruction("Richie")
        assert "MODO SKYDIVE SILENCIOSO ACTIVO" in silent_instr
        # Existing v91 directives preserved
        assert "modo pizarra" in silent_instr
        assert "guide_on_screen" in silent_instr
        assert 'control_chrome_tabs(action="new")' in silent_instr
        assert "abre una nueva pestaña" in silent_instr
        assert "¿Qué?" in silent_instr
        assert "Mhm." in silent_instr
        # New v92 directives: no duplicate start_url/tab when already open + verify playback before "Listo"
        assert "start_url" in silent_instr
        assert "YouTube, Spotify, Facebook" in silent_instr
        assert "pestaña activa" in silent_instr
        assert "reproduciéndose" in silent_instr
        assert '"Listo"' in silent_instr
    finally:
        bridge.stop()
