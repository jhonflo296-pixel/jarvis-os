from __future__ import annotations

import json
import shutil
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v89") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_planner() -> tuple[CognitivePlanner, LocalHeuristicPlannerProvider]:
    heuristic = LocalHeuristicPlannerProvider()
    router = ModelRouter({"local_offline": heuristic}, priority=["local_offline"], offline_only=True)
    return CognitivePlanner(router, InMemoryToolRegistry()), heuristic


def test_extract_run_jarvis_tool_args_control_chrome_tabs_never_empty() -> None:
    # Site query without action -> infers action="goto" + target/tab_hint
    fb = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "query": "Facebook"},
    )
    assert fb["action"] == "goto"
    assert fb["target"] == "Facebook"
    assert fb["tab_hint"] == "Facebook"

    yt_phrase = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "query": "cambia a la pestaña de YouTube"},
    )
    assert yt_phrase["action"] == "goto"
    assert yt_phrase["target"] == "YouTube"
    assert yt_phrase["tab_hint"] == "YouTube"

    # Spanish/English action inference from query
    for q_text, expected_action in (
        ("siguiente", "next"),
        ("siguiente pestaña", "next"),
        ("anterior", "prev"),
        ("nueva pestaña", "new"),
        ("cerrar", "close"),
        ("refrescar", "refresh"),
        ("listar", "list"),
    ):
        mapped = LiveVoiceBridge._extract_run_jarvis_tool_args(
            "control_chrome_tabs",
            {"tool_name": "control_chrome_tabs", "query": q_text},
        )
        assert mapped["action"] == expected_action, (q_text, mapped)

    # Explicit action="goto" with target or tab_name
    explicit_goto = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "action": "goto", "tab_name": "Gmail"},
    )
    assert explicit_goto["action"] == "goto"
    assert explicit_goto["target"] == "Gmail"
    assert explicit_goto["tab_hint"] == "Gmail"

    # URL without action -> action="new" with url preserved
    with_url = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "url": "https://x.com"},
    )
    assert with_url["action"] == "new"
    assert with_url["url"] == "https://x.com"

    # Numeric index or "pestaña N" -> action="index"
    by_idx = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "index": 3},
    )
    assert by_idx["action"] == "index"
    assert by_idx["tab_index"] == 3
    assert by_idx["index"] == 3

    by_phrase_idx = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "query": "pestaña 2"},
    )
    assert by_phrase_idx["action"] == "index"
    assert by_phrase_idx["tab_index"] == 2

    # JSON arguments string
    from_json = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs", "arguments_json": '{"action": "goto", "target": "YouTube"}'},
    )
    assert from_json["action"] == "goto"
    assert from_json["target"] == "YouTube"
    assert from_json["tab_hint"] == "YouTube"

    # Completely empty args MUST NOT return {}
    empty = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "control_chrome_tabs",
        {"tool_name": "control_chrome_tabs"},
    )
    assert empty != {}
    assert empty["action"] == "list"


@pytest.mark.asyncio
async def test_open_chrome_profile_url_and_open_browser_url_forward_urls_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted_list = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "open_chrome_profile_url",
        {
            "tool_name": "open_chrome_profile_url",
            "arguments": {
                "urls": ["https://www.youtube.com", "https://www.facebook.com", "https://x.com"],
                "profile_hint": "chanchito",
            },
        },
    )
    assert extracted_list["urls"] == [
        "https://www.youtube.com",
        "https://www.facebook.com",
        "https://x.com",
    ]
    assert extracted_list["profile_hint"] == "chanchito"
    assert extracted_list["url_or_site"] == "https://www.youtube.com"

    extracted_browser = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "open_browser_url",
        {
            "tool_name": "open_browser_url",
            "urls": '["https://www.youtube.com", "https://www.facebook.com", "https://x.com"]',
        },
    )
    assert extracted_browser["urls"] == [
        "https://www.youtube.com",
        "https://www.facebook.com",
        "https://x.com",
    ]
    assert extracted_browser["url"] == "https://www.youtube.com"

    rt = build_runtime(_isolated_repo(tmp_path, "v89_urls_forward"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    captured: list[tuple[str, dict[str, Any]]] = []
    try:
        async def _fake_exec(
            tool_name: str,
            arguments: dict[str, Any],
            *,
            task_id: str = "",
            step_id: str = "s1",
            sync_fast: bool = False,
        ) -> Any:
            captured.append((tool_name, dict(arguments)))
            return SimpleNamespace(
                ok=True,
                output={"opened": arguments.get("url"), "opened_urls": arguments.get("urls", [])},
                verified=True,
                error=None,
            )

        monkeypatch.setattr(bridge, "_execute_via_executor", _fake_exec)
        res = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {
                "tool_name": "open_chrome_profile_url",
                "arguments": {
                    "urls": ["https://www.youtube.com", "https://www.facebook.com", "https://x.com"],
                    "profile_hint": "Default",
                },
            },
        )
        assert res["ok"] is True
        assert len(captured) == 1
        assert captured[0][0] == "open_browser_url"
        assert captured[0][1]["url"] == "https://www.youtube.com"
        assert captured[0][1]["urls"] == [
            "https://www.youtube.com",
            "https://www.facebook.com",
            "https://x.com",
        ]
        assert captured[0][1]["profile_hint"] == "Default"
    finally:
        bridge.stop()
        rt.shutdown()


def test_multi_site_extract_and_batch_plan_for_youtube_facebook_and_x() -> None:
    planner, heuristic = _make_planner()

    # Exact 3-site extraction in user order
    urls_3 = LocalHeuristicPlannerProvider._extract_web_targets("Abre YouTube, Facebook y X")
    assert urls_3 == [
        "https://www.youtube.com",
        "https://www.facebook.com",
        "https://x.com",
    ]

    # Exact 2-site extraction with X
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre Facebook y X") == [
        "https://www.facebook.com",
        "https://x.com",
    ]

    # Reordered 3-site extraction preserves exact user order
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre X, YouTube y Facebook") == [
        "https://x.com",
        "https://www.youtube.com",
        "https://www.facebook.com",
    ]

    # Direct x.com and twitter resolve cleanly to https://x.com
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre x.com") == ["https://x.com"]
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre Twitter") == ["https://x.com"]

    # Zero false positives on Ctrl+X, 2x, Esc x2, Excel, Firefox, Codex, math, or filenames
    for non_site in (
        "Ctrl+X",
        "Presiona Ctrl+X",
        "Presiona Ctrl+X en Chrome",
        "Ajusta el zoom a 2x",
        "Pulsa Esc x2",
        "Abre Excel",
        "Abre Firefox",
        "Abre Codex",
        "Abre x.py",
        "Resuelve x + 2 = 5",
        "Avísame en x minutos",
    ):
        extracted = LocalHeuristicPlannerProvider._extract_web_targets(non_site)
        assert "https://x.com" not in extracted, (non_site, extracted)

    # Full clause planning for "Abre YouTube, Facebook y X" preserves all 3 URLs in exact order
    assert planner.classify_intent("Abre YouTube, Facebook y X").requires_tools is True
    steps, ok = heuristic._plan_clauses("Abre YouTube, Facebook y X")
    assert ok is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_browser_url"
    assert steps[0]["arguments"]["url"] == "https://www.youtube.com"
    assert steps[0]["arguments"]["urls"] == [
        "https://www.youtube.com",
        "https://www.facebook.com",
        "https://x.com",
    ]

    # Profile hint cascades cleanly into multi-site batch step
    steps_prof, ok_prof = heuristic._plan_clauses(
        "Abre Chrome en mi perfil chanchito y entra a YouTube, Facebook y X"
    )
    assert ok_prof is True and len(steps_prof) == 1
    assert steps_prof[0]["tool_name"] == "open_browser_url"
    assert steps_prof[0]["arguments"]["profile_hint"] == "chanchito"
    assert steps_prof[0]["arguments"]["urls"] == [
        "https://www.youtube.com",
        "https://www.facebook.com",
        "https://x.com",
    ]


@pytest.mark.parametrize(
    ("goal", "expected_query_substr"),
    [
        ("Pon una música relajante en YouTube", "relajante"),
        ("Reproduce lofi en YouTube", "lofi"),
        ("Pon música cualquiera en YouTube", "mix"),
        ("Abre YouTube y pon una música relajante", "relajante"),
    ],
)
def test_youtube_music_and_video_play_routes_to_single_turbo_visual_step(
    goal: str,
    expected_query_substr: str,
) -> None:
    planner, heuristic = _make_planner()
    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"

    steps, ok = heuristic._plan_clauses(goal)
    assert ok is True
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    args = steps[0]["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args["max_steps"] == 12
    assert args["goal"] == goal
    start_url = str(args.get("start_url") or "")
    assert start_url.startswith("https://www.youtube.com/results?search_query=")
    decoded_q = urllib.parse.unquote_plus(start_url.split("search_query=", 1)[1]).lower()
    assert expected_query_substr in decoded_q


@pytest.mark.parametrize(
    ("goal", "expect_yt_hint"),
    [
        ("Pausa el video en YouTube", True),
        ("Pausa el video", False),
        ("Páusalo", False),
        ("Pausa los videos", False),
    ],
)
def test_youtube_and_video_pause_routes_directly_to_turbo_visual_step_without_opening_new_tab(
    goal: str,
    expect_yt_hint: bool,
) -> None:
    planner, heuristic = _make_planner()
    intent = planner.classify_intent(goal)
    assert intent.requires_tools is True
    assert intent.name == "task_execution"

    steps, ok = heuristic._plan_clauses(goal)
    assert ok is True
    assert len(steps) == 1, (goal, steps)
    assert steps[0]["tool_name"] == "operate_screen_and_web"
    args = steps[0]["arguments"]
    assert args["action"] == "run"
    assert args["mode"] == "act"
    assert args["speed"] == "turbo"
    assert args["goal"] == goal
    assert "start_url" not in args
    assert args.get("focus_browser") is True
    if expect_yt_hint:
        assert args.get("browser_title_hint") == "youtube"


def test_media_routing_preserves_web_search_perception_pause_and_casual_chat() -> None:
    planner, heuristic = _make_planner()

    s_web, ok_w = heuristic._plan_clauses("Busca en la web cómo reproducir audio en Python")
    assert ok_w is True and len(s_web) == 1
    assert s_web[0]["tool_name"] == "web_search"

    s_perc, ok_p = heuristic._plan_clauses("Pausa la percepción")
    assert ok_p is True and len(s_perc) == 1
    assert s_perc[0]["tool_name"] != "operate_screen_and_web"

    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False


def test_live_voice_prompt_budgets_and_youtube_tab_rules() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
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

    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "YOUTUBE / MULTIMEDIA" in instr
        assert "steps_completed==0" in instr
        assert "ya está sonando" in instr
        assert "control_chrome_tabs" in instr
        assert "nunca `{}`" in instr
