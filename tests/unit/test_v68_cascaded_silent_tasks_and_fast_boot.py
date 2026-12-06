from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from jarvis.app import build_runtime
from jarvis.providers.llm import (
    AnthropicProvider,
    GeminiProvider,
    LocalHeuristicPlannerProvider,
    OpenAICompatibleProvider,
)
from jarvis.security.secrets import DPAPISecretStore
from jarvis.tools.browser import resolve_chrome_profile
from jarvis.voice.live_session import VOICE_LIVE_COMPACT_INSTRUCTION, LiveVoiceBridge


def _isolated_repo(tmp_path: Path) -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / "jarvis_v68"
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def test_cascaded_chrome_profile_and_sites_merge_into_direct_steps() -> None:
    planner = LocalHeuristicPlannerProvider()

    # Exact real-world voice command with redundant "Abre Google Chrome" + alias + target site
    steps1, ok1 = planner._plan_clauses(
        "Abre Google Chrome, entra a mi perfil predeterminado al chanchito y entra a Facebook"
    )
    assert ok1 is True and len(steps1) == 1
    assert steps1[0]["tool_name"] == "open_browser_url"
    assert steps1[0]["arguments"] == {"url": "https://www.facebook.com", "profile_hint": "chanchito"}

    # Default Chrome profile + target site
    steps2, ok2 = planner._plan_clauses(
        "Abre Google Chrome en mi perfil predeterminado y abre Facebook"
    )
    assert ok2 is True and len(steps2) == 1
    assert steps2[0]["tool_name"] == "open_browser_url"
    assert steps2[0]["arguments"] == {"url": "https://www.facebook.com", "profile_hint": "Default"}

    # Multiple websites share the chosen Chrome profile in parallel
    steps3, ok3 = planner._plan_clauses(
        "Abre Chrome en mi perfil chanchito, abre Facebook y abre YouTube"
    )
    assert ok3 is True and len(steps3) == 2
    assert [(s["arguments"]["url"], s["arguments"]["profile_hint"]) for s in steps3] == [
        ("https://www.facebook.com", "chanchito"),
        ("https://www.youtube.com", "chanchito"),
    ]

    # Mixed website + native desktop app cascade
    steps4, ok4 = planner._plan_clauses("Abre Facebook y abre Calculadora")
    assert ok4 is True and len(steps4) == 2
    assert steps4[0]["tool_name"] == "open_browser_url"
    assert steps4[0]["arguments"]["url"] == "https://www.facebook.com"
    assert steps4[1]["tool_name"] == "open_application"
    assert steps4[1]["arguments"]["app"] == "calc"

    # Chrome-only command still opens Chrome with requested profile
    steps5, ok5 = planner._plan_clauses("Abre Chrome en mi perfil chanchito")
    assert ok5 is True and len(steps5) == 1
    assert steps5[0]["arguments"] == {"url": "https://www.google.com", "profile_hint": "chanchito"}


def test_resolve_chrome_profile_supports_predeterminado_and_chanchito() -> None:
    fake_profiles = {
        "Default": {"name": "Tu Chrome", "gaia_name": "Richie", "user_name": "richie@unsch.edu.pe"},
        "Profile 1": {"name": "Jhon", "gaia_name": "Jhon", "user_name": "jhonflo296@gmail.com"},
    }
    assert resolve_chrome_profile("predeterminado", profiles_map=fake_profiles) == ("Default", "richie@unsch.edu.pe")
    assert resolve_chrome_profile("chanchito", profiles_map=fake_profiles) == ("Profile 1", "jhonflo296@gmail.com")


@pytest.mark.asyncio
async def test_execute_jarvis_mission_runs_silently_without_intermediate_narration(tmp_path: Path) -> None:
    assert "execute_jarvis_mission" not in LiveVoiceBridge._ASYNC_NARRATED_RESEARCH_TOOLS
    assert "EJECUCIÓN SILENCIOSA" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "CONFIRMACIÓN ÚNICA AL FINAL" in VOICE_LIVE_COMPACT_INSTRUCTION

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    bridge.running = True
    try:
        sent_texts: list[str] = []
        sent_responses: list[Any] = []

        class _FakeSession:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "text" in kwargs:
                    sent_texts.append(str(kwargs["text"]))

            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                sent_responses.extend(function_responses)

        fake_call = SimpleNamespace(
            id="call_cascade_1",
            name="execute_jarvis_mission",
            args={"instruction": "Consulta el estado del hardware"},
        )
        await bridge._handle_tool_batch(_FakeSession(), asyncio.Lock(), [fake_call])

        # No intermediate "investigando_en_segundo_plano" ack or progress speech was injected
        assert sent_texts == []
        assert len(sent_responses) == 1
        result = sent_responses[0].response["result"]
        assert result["status"] == "succeeded"
        assert "investigando_en_segundo_plano" not in str(result)
    finally:
        bridge.stop()
        rt.shutdown()


def test_providers_and_live_bridge_use_lazy_http_clients(tmp_path: Path) -> None:
    secrets = DPAPISecretStore(tmp_path / "secrets.dpapi")
    g = GeminiProvider(secrets=secrets, model="gemini-3.1-flash-lite")
    o = OpenAICompatibleProvider(secrets=secrets)
    a = AnthropicProvider(secrets=secrets)
    try:
        assert g._http_client is None
        assert o._http_client is None
        assert a._http_client is None

        # Safe no-op close before creation
        g.close()
        o.close()
        a.close()

        # Accessing _http lazily initializes Client once
        assert isinstance(g._http, httpx.Client)
        assert g._http_client is not None
    finally:
        g.close()
        o.close()
        a.close()

    rt = build_runtime(_isolated_repo(tmp_path), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        assert bridge._http_client is None
        assert isinstance(bridge._http, httpx.Client)
        assert bridge._http_client is not None
    finally:
        bridge.stop()
        rt.shutdown()
