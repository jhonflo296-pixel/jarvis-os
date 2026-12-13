from __future__ import annotations

import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import jarvis.tools.browser as browser_mod
from jarvis.app import build_runtime
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.tools.browser import _resolve_target_url
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v78") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _setup_mock_chrome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    spawned_cmds: list[list[str]] = []
    browser_mod.clear_recent_browser_opens()
    monkeypatch.setattr(browser_mod, "CHROME_EXE", fake_chrome)
    monkeypatch.setattr(browser_mod, "focus_chrome_foreground", lambda: True)
    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_mod.psutil, "pid_exists", lambda pid: pid == 42424)
    monkeypatch.setattr(
        browser_mod.subprocess,
        "Popen",
        lambda cmd, shell=False: spawned_cmds.append(list(cmd)) or SimpleNamespace(pid=42424),
    )
    return spawned_cmds


@pytest.mark.parametrize(
    ("goal", "expected_url", "expected_profile"),
    [
        ("Abre Google Chrome y entra en la página web neal.fun", "https://neal.fun", ""),
        ("Abre Google Chrome y entra en la página web You.com", "https://you.com", ""),
        ("Abre Google Chrome en la pestaña actual y entra en la página web together.ai", "https://together.ai", ""),
        ("Entra en la página web together.ai", "https://together.ai", ""),
        ("Abre Google Chrome y entra en la página web de OpenRouter", "https://openrouter.ai", ""),
        ("Abre Google Chrome y entra directamente a Together AI", "https://www.together.ai", ""),
        ("Abre Google Chrome en mi perfil chanchito y entra en la página web neal.fun", "https://neal.fun", "chanchito"),
        ("Abre https://www.instagram.com en Chrome", "https://www.instagram.com", ""),
        ("Abre https://discord.com en Chrome", "https://discord.com", ""),
        ("Abre https://web.telegram.org en Chrome", "https://web.telegram.org", ""),
        ("Abre https://github.com/mi-proyecto en Chrome", "https://github.com/mi-proyecto", ""),
        ("Abre https://www.icloud.com en Chrome", "https://www.icloud.com", ""),
    ],
)
def test_planner_opens_requested_websites_directly_in_one_step(
    goal: str,
    expected_url: str,
    expected_profile: str,
) -> None:
    planner = LocalHeuristicPlannerProvider()
    steps, complete = planner._plan_clauses(goal)
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "open_browser_url"
    assert steps[0]["arguments"]["url"] == expected_url
    assert steps[0]["arguments"]["profile_hint"] == expected_profile


def test_real_hardware_query_still_routes_to_telemetry() -> None:
    planner = LocalHeuristicPlannerProvider()
    steps, complete = planner._plan_clauses("Consulta el uso de CPU y RAM")
    assert complete is True
    assert len(steps) == 1
    assert steps[0]["tool_name"] == "get_hardware_telemetry"


def test_unresolved_site_intent_defers_instead_of_opening_blank_google(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v78_unresolved"), offline=True)
    try:
        planner = LocalHeuristicPlannerProvider()
        assert planner.try_fast_plan("Abre Google Chrome y entra en la página web de Suno", rt.registry) is None
        assert planner.try_fast_plan("Abre Google Chrome en la página de Midjourney", rt.registry) is None

        intent = rt.planner.classify_intent("Entra en la página web Suno")
        assert intent.requires_tools is True

        # Pure Chrome launch without a site still defaults cleanly to google.com
        steps_bare, ok_bare = planner._plan_clauses("Abre Google Chrome")
        assert ok_bare is True and len(steps_bare) == 1
        assert steps_bare[0]["arguments"]["url"] == "https://www.google.com"
    finally:
        rt.shutdown()


def test_extract_web_targets_ignores_local_files_and_emails_and_deduplicates_hosts() -> None:
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre main.py") == []
    assert LocalHeuristicPlannerProvider._extract_web_targets("Lee notas.txt") == []
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre Chrome en jhonflo296@gmail.com") == []
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre Chrome en jhonflo296@gmail.com y abre gmail") == ["https://mail.google.com"]

    # Same domain referenced via bare domain + known brand/path must collapse to a single URL
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre youtube.com") == ["https://youtube.com"]
    assert LocalHeuristicPlannerProvider._extract_web_targets("Abre instagram.com/reels") == ["https://instagram.com/reels"]


def test_resolve_target_url_does_not_misroute_x_substring_in_domains() -> None:
    assert _resolve_target_url("perplexity.ai", "") == "https://perplexity.ai"
    assert _resolve_target_url("example.com", "") == "https://example.com"
    assert _resolve_target_url("neal.fun", "") == "https://neal.fun"
    assert _resolve_target_url("x", "") == "https://x.com/messages"
    assert _resolve_target_url("google flow", "") == "https://labs.google/fx/tools/flow"
    assert _resolve_target_url("openrouter", "") == "https://openrouter.ai"


@pytest.mark.asyncio
async def test_live_voice_open_chrome_profile_url_accepts_query_and_prompt_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert "NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "EJECUCIÓN SILENCIOSA" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "CONFIRMACIÓN ÚNICA AL FINAL" in VOICE_LIVE_COMPACT_INSTRUCTION

    spawned_cmds = _setup_mock_chrome(tmp_path, monkeypatch)

    rt = build_runtime(_isolated_repo(tmp_path, "v78_voice"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        out = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "open_chrome_profile_url", "query": "https://together.ai"},
        )
        assert out["ok"] is True
        assert out["verified"] is True
        assert out["output"]["opened"] == "https://together.ai"
        assert len(spawned_cmds) == 1
        assert spawned_cmds[0][-1] == "https://together.ai"
    finally:
        browser_mod.clear_recent_browser_opens()
        bridge.stop()
        rt.shutdown()


def test_open_browser_url_deduplicates_rapid_duplicate_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned_cmds = _setup_mock_chrome(tmp_path, monkeypatch)
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)
    spec = reg.get("open_browser_url")
    assert spec is not None
    try:
        res1 = spec.handler({"url": "https://www.icloud.com", "profile_hint": ""})
        assert res1["deduplicated"] is False
        assert len(spawned_cmds) == 1

        # Rapid duplicate call with equivalent URL (without www + trailing slash) must NOT spawn Chrome again
        res2 = spec.handler({"url": "https://icloud.com/", "profile_hint": ""})
        assert res2["deduplicated"] is True
        assert len(spawned_cmds) == 1
        assert spec.verifier({"url": "https://icloud.com/", "profile_hint": ""}, res2).verified is True

        # Different URL immediately opens cleanly
        res3 = spec.handler({"url": "https://chatgpt.com", "profile_hint": ""})
        assert res3["deduplicated"] is False
        assert len(spawned_cmds) == 2

        # Explicit force_reopen bypasses deduplication when intentionally requested
        res4 = spec.handler({"url": "https://www.icloud.com", "profile_hint": "", "force_reopen": True})
        assert res4["deduplicated"] is False
        assert len(spawned_cmds) == 3

        browser_mod.clear_recent_browser_opens()
        res5 = spec.handler({"url": "https://www.icloud.com", "profile_hint": ""})
        assert res5["deduplicated"] is False
        assert len(spawned_cmds) == 4
    finally:
        browser_mod.clear_recent_browser_opens()


@pytest.mark.asyncio
async def test_live_voice_execute_jarvis_mission_dedup_screen_suppress_and_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned_cmds = _setup_mock_chrome(tmp_path, monkeypatch)
    rt = build_runtime(_isolated_repo(tmp_path, "v78_mission_dedup"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        assert bridge._suppress_screen_until == 0.0
        res1 = await bridge._run_voice_tool_body(
            "execute_jarvis_mission",
            {"instruction": "Abre https://chatgpt.com en Chrome"},
        )
        assert res1["ok"] is True
        assert res1["status"] == "succeeded"
        assert res1["already_done_do_not_repeat"] is True
        assert "Sitio web abierto en Chrome: https://chatgpt.com" in res1["response"]
        assert bridge._suppress_screen_until > time.monotonic()
        assert len(spawned_cmds) == 1

        # Second identical call emitted ~1s later by live model returns cached success with 0 extra Chrome opens
        res2 = await bridge._run_voice_tool_body(
            "execute_jarvis_mission",
            {"instruction": "  abre   https://chatgpt.com en chrome "},
        )
        assert res2["ok"] is True
        assert res2["deduplicated"] is True
        assert res2["already_done_do_not_repeat"] is True
        assert len(spawned_cmds) == 1
    finally:
        browser_mod.clear_recent_browser_opens()
        bridge.stop()
        rt.shutdown()


def test_register_and_verify_non_empty_registry_contract() -> None:
    reg = InMemoryToolRegistry()
    browser_mod.register_browser_tools(reg)
    assert reg.get_spec("open_browser_url") is not None
