from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import jarvis.core.orchestrator as orch_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import DataSensitivity, OperatingMode, UserRequest
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import GeminiProvider
from jarvis.security.secrets import DPAPISecretStore
from jarvis.tools.browser import _web_search_fast_http
from jarvis.ui.indicator import DesktopIndicatorWidget
from jarvis.ui.minimal_orb import MinimalistOrbWidget
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v77") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


class _FakeHttpResp:
    def __init__(self, status_code: int = 200, text: str = "", json_data: dict | None = None) -> None:
        self.status_code = status_code
        self.text = text
        self._json = json_data or {}

    def json(self) -> dict:
        return self._json


class _FakeSearchHttpClient:
    def __init__(self, *, captcha: bool = False) -> None:
        self.captcha = captcha

    def get(self, url: str, timeout: float = 4.5) -> _FakeHttpResp:  # noqa: ARG002
        if "duckduckgo.com" in url:
            if self.captcha:
                return _FakeHttpResp(200, text="<html><body>Please verify you are human captcha</body></html>")
            ddg_html = (
                '<html><body>'
                '<a rel="nofollow" class="result__a" href="https://duckduckgo.com/y.js?ad_domain=spam.test">Sponsored Ad Link</a>'
                '<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fgemini4">Gemini 4 Official Release</a>'
                '<a class="result__snippet">Google Gemini 4 documentation and SDK reference.</a>'
                '</body></html>'
            )
            return _FakeHttpResp(200, text=ddg_html)
        if "news.google.com" in url:
            rss_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<rss version="2.0"><channel>'
                '<item>'
                '<title>Google Flow y Veo 3 llegan a creadores - Tech News</title>'
                '<link>https://news.google.com/rss/articles/flow-veo3</link>'
                '<pubDate>Sat, 12 Dec 2026 12:00:00 GMT</pubDate>'
                '<source>Tech News</source>'
                '</item>'
                '</channel></rss>'
            )
            return _FakeHttpResp(200, text=rss_xml)
        if "wikipedia.org" in url:
            return _FakeHttpResp(
                200,
                json_data={
                    "query": {
                        "search": [
                            {"title": "Inteligencia artificial", "snippet": "Rama de la <b>informática</b>."}
                        ]
                    }
                },
            )
        return _FakeHttpResp(404)


def test_fast_http_web_search_parses_results_and_respects_captcha() -> None:
    res = _web_search_fast_http("Gemini 4", max_results=6, http_client=_FakeSearchHttpClient())
    assert res["ok"] is True
    assert res["engine"] == "fast_http"
    assert res["count"] >= 3
    assert all("y.js" not in r["url"] for r in res["results"])
    assert res["results"][0]["url"] == "https://example.com/gemini4"
    assert any(r.get("source") == "google_news" for r in res["results"])
    assert any("wikipedia.org" in r["url"] for r in res["results"])

    # Mock CAPTCHA without News/Wikipedia results -> cleanly reports blocked_by_captcha
    class _CaptchaOnly:
        def get(self, url: str, timeout: float = 4.5) -> _FakeHttpResp:  # noqa: ARG002
            if "duckduckgo.com" in url:
                return _FakeHttpResp(200, text="captcha verify you are human")
            if "news.google.com" in url:
                return _FakeHttpResp(200, text="<rss><channel></channel></rss>")
            return _FakeHttpResp(200, json_data={"query": {"search": []}})

    blk = _web_search_fast_http("algo", max_results=4, http_client=_CaptchaOnly())
    assert blk["ok"] is False
    assert blk["blocked_by_captcha"] is True


def test_should_verify_question_online_classifier() -> None:
    assert orch_mod._should_verify_question_online("Hola") is False
    assert orch_mod._should_verify_question_online("Gracias!") is False
    assert orch_mod._should_verify_question_online("Cómo estás") is False
    assert orch_mod._should_verify_question_online("¿Existe Gemini 4 Flash hoy?") is True
    assert orch_mod._should_verify_question_online("Qué es Google Flow Veo 3.1") is True
    assert orch_mod._should_verify_question_online("Investiga las últimas novedades de Python 3.13") is True


def test_gemini_provider_google_search_grounding_and_citations(tmp_path: Path) -> None:
    secrets = DPAPISecretStore(tmp_path / "sec.dpapi")
    secrets.set_secret("GEMINI_API_KEY", "test-key-xyz")
    prov = GeminiProvider(secrets=secrets, model="gemini-3.1-flash-lite")

    calls: list[dict] = []

    class _MockClient:
        def post(self, url: str, headers: dict, json: dict, timeout: float = 12.0) -> _FakeHttpResp:  # noqa: ARG002
            calls.append({"url": url, "json": json})
            return _FakeHttpResp(
                200,
                json_data={
                    "steps": [
                        {"type": "google_search_call", "arguments": {"queries": ["gemini 4"]}},
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Gemini 4 está disponible oficialmente.",
                                    "annotations": [
                                        {
                                            "type": "url_citation",
                                            "url": "https://aistudio.google.com/docs",
                                            "title": "Google AI Studio",
                                        }
                                    ],
                                }
                            ],
                        },
                    ]
                },
            )

    prov._http_client = _MockClient()  # type: ignore[assignment]
    out = prov.generate("¿Existe Gemini 4?", enable_web_search=True)
    assert out["ok"] is True
    assert out["web_grounded"] is True
    assert out["citations"] == [{"title": "Google AI Studio", "url": "https://aistudio.google.com/docs"}]
    assert calls[0]["url"].endswith("/v1beta/interactions")
    assert calls[0]["json"]["tools"] == [{"type": "google_search"}]


def test_orchestrator_factual_query_enforces_web_first_grounding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v77_orch"), offline=True)
    try:
        captured: dict = {}

        class _FakeGroundedCloud:
            name = "gemini"
            kind = "cloud"
            supports_web_search = True

            def is_available(self) -> bool:
                return True

            def generate(self, prompt: str, *, system: str = "", json_schema=None, enable_web_search: bool = False):  # noqa: ARG002
                captured["prompt"] = prompt
                captured["system"] = system
                captured["enable_web_search"] = enable_web_search
                return {"ok": True, "provider": "gemini", "model": "mock", "text": "Verificado en la web: sí existe.", "tokens": 0}

        monkeypatch.setattr(
            orch_mod,
            "_web_search_fast_http",
            lambda q, max_results=5, timeout_s=4.0: {
                "ok": True,
                "query": q,
                "count": 1,
                "results": [{"title": "Doc Oficial", "url": "https://example.org/doc", "snippet": "Confirmado en documentación."}],
            },
        )
        rt.router = ModelRouter({"gemini": _FakeGroundedCloud()}, priority=["gemini"], offline_only=False)
        rt.orchestrator.router = rt.router

        res_task = rt.orchestrator.run_mission(
            UserRequest(
                text="¿Existe la tecnología Quantum FooBar 2026?",
                source="cli",
                mode=OperatingMode.OPERATOR,
                sensitivity=DataSensitivity.WORKSPACE,
            )
        )
        assert res_task.status.value == "succeeded"
        assert captured["enable_web_search"] is True
        assert "EVIDENCIA WEB VERIFICADA EN TIEMPO REAL" in captured["prompt"]
        assert "Confirmado en documentación." in captured["prompt"]
        assert "VERIFICACIÓN WEB OBLIGATORIA" in captured["system"]

        # Explicit planner lookup triggers `web_search`
        plan_web = rt.planner.build_plan("t_ws", "Busca en la web sobre Gemini 4 Live API", {})
        assert len(plan_web.steps) == 1
        assert plan_web.steps[0].tool_name == "web_search"
    finally:
        rt.shutdown()


@pytest.mark.asyncio
async def test_live_voice_google_search_tools_and_minimal_orb_throttling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 4000
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)
    assert "VERIFICACIÓN WEB PRIMERO" in VOICE_LIVE_COMPACT_INSTRUCTION
    assert "CONFIRMACIÓN ÚNICA AL FINAL" in VOICE_LIVE_COMPACT_INSTRUCTION

    rt = build_runtime(_isolated_repo(tmp_path, "v77_voice"), offline=True)
    bridge = LiveVoiceBridge(rt, model="gemini-3.8-live")
    try:
        # Default disables native GoogleSearch to prevent 1011 quota failures on standard tiers
        default_tools = bridge._build_live_tools()
        assert not any(getattr(t, "google_search", None) is not None for t in default_tools)
        assert any(getattr(t, "function_declarations", None) is not None for t in default_tools)

        # Opt-in enables native GoogleSearch alongside function declarations
        bridge._enable_google_search_grounding = True
        search_tools = bridge._build_live_tools()
        assert any(getattr(t, "google_search", None) is not None for t in search_tools)
        assert any(getattr(t, "function_declarations", None) is not None for t in search_tools)

        import jarvis.tools.browser as br_mod

        monkeypatch.setattr(
            br_mod,
            "_web_search_fast_http",
            lambda q, max_results=6: {
                "ok": True,
                "query": q,
                "count": 1,
                "results": [{"title": "Google Flow", "url": "https://labs.google/fx/tools/flow", "snippet": "Studio oficial"}],
                "engine": "fast_http",
            },
        )
        ws_out = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "web_search", "arguments": {"query": "Google Flow", "max_results": 3}},
        )
        assert ws_out["ok"] is True and ws_out["engine"] == "fast_http"

        # Flat top-level `query` emitted by Gemini Live when `arguments` is omitted or empty
        ws_flat = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "web_search", "query": "Google Flow Veo 3", "arguments": {}},
        )
        assert ws_flat["ok"] is True and ws_flat["query"] == "Google Flow Veo 3"

        ws_json = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "web_search", "arguments_json": '{"query": "Gemini 3.8 Live"}'},
        )
        assert ws_json["ok"] is True and ws_json["query"] == "Gemini 3.8 Live"
    finally:
        bridge.stop()

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    orb = MinimalistOrbWidget(rt, on_expand=lambda: None)
    ind = DesktopIndicatorWidget(rt)
    try:
        # Adaptive low-FPS when idle vs faster when speaking
        rt.voice.gate.is_speaking = False
        rt.voice.gate.muted = False
        orb._tick()
        assert orb._cur_interval_ms == MinimalistOrbWidget.IDLE_TICK_MS

        rt.voice.gate.is_speaking = True
        rt.voice.gate.output_level = 0.8
        orb._tick()
        assert orb._cur_interval_ms == MinimalistOrbWidget.ACTIVE_TICK_MS

        # Persistence across restarts
        orb.set_orb_style("crest")
        orb.set_orb_size("small")
        orb2 = MinimalistOrbWidget(rt, on_expand=lambda: None)
        assert orb2.orb_style == "crest"
        assert orb2.orb_size_key == "small"
        orb2.close()

        assert ind.TICK_MS >= 50
        assert ind.SEGMENTS <= 48
    finally:
        ind.close()
        orb.close()
        rt.shutdown()
