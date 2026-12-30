from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from jarvis.agents.supervisor import DEFAULT_SPECIALISTS
from jarvis.app import build_runtime
from jarvis.core.contracts import DataSensitivity, RiskLevel
from jarvis.core.router import ModelRouter
from jarvis.providers.decision import (
    GeminiDecisionProvider,
    build_document_input_block,
    build_image_input_block,
)
from jarvis.providers.llm import GeminiProvider
from jarvis.voice.live_session import LiveVoiceBridge


class _MemorySecrets:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self._data = dict(data or {})

    def set_secret(self, name: str, value: str) -> None:
        self._data[name] = value

    def get_secret(self, name: str) -> str | None:
        return self._data.get(name)

    def delete_secret(self, name: str) -> bool:
        return self._data.pop(name, None) is not None

    def list_secret_names(self) -> list[str]:
        return list(self._data.keys())


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeHttpClient:
    def __init__(self, responses: list[_FakeResp]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResp:
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if self._responses:
            return self._responses.pop(0)
        return _FakeResp(500, {"error": {"message": "no_more_mock_responses"}})

    def close(self) -> None:
        pass


class _StubLLM:
    def __init__(self, name: str, kind: str = "cloud", ok: bool = True) -> None:
        self.name = name
        self.kind = kind
        self._ok = ok
        self.received_calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 12.0,
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        self.received_calls.append(
            {"prompt": prompt, "model": model, "thinking_level": thinking_level}
        )
        if not self._ok:
            return {"ok": False, "error": f"{self.name} failed"}
        return {"ok": True, "provider": self.name, "model": model or "default", "text": f"reply:{self.name}"}


def test_decision_provider_noul_choice_and_visual_blocks() -> None:
    secrets = _MemorySecrets({"GEMINI_API_KEY": "test-key-123"})
    prov = GeminiDecisionProvider(secrets=secrets)
    fake_http = _FakeHttpClient(
        [
            _FakeResp(
                200,
                {
                    "answers": {
                        "route": {
                            "type": "choice",
                            "choice": "coding",
                            "probabilities": {"coding": 0.91, "browser": 0.06, "other": 0.03},
                            "confidence": 0.91,
                        }
                    },
                    "usage": {"total_input_tokens": 80, "total_output_tokens": 0},
                },
            ),
            _FakeResp(
                200,
                {
                    "answers": {
                        "visual_check": {"type": "noul", "noul": 0.88, "confidence": 0.88}
                    },
                    "usage": {"total_input_tokens": 250, "total_output_tokens": 0},
                },
            ),
        ]
    )
    prov._http_client = fake_http  # type: ignore[assignment]

    triage = prov.triage_choice(
        "Corrige el bug en router.py y corre pytest",
        instructions="Selecciona el especialista adecuado.",
        criteria={"coding": "Edición de código y tests", "browser": "Web", "other": "Otros"},
        min_confidence=0.7,
    )
    assert triage["ok"] is True
    assert triage["choice"] == "coding"
    assert triage["fallback_used"] is False
    assert fake_http.calls[0]["url"].endswith("/v1beta/decisions")
    assert fake_http.calls[0]["json"]["model"] == "gemini-decision-2"

    vis = prov.verify_visual_condition(
        b"\xff\xd8\xff\xe0FAKEJPEG",
        instructions="¿Aparece el botón Guardar visible sin solapamientos?",
        threshold=0.75,
        resolution="high",
    )
    assert vis["ok"] is True
    assert vis["passed"] is True
    assert vis["probability"] == 0.88
    sent_input = fake_http.calls[1]["json"]["input"]
    assert sent_input[0]["type"] == "image"
    assert sent_input[0]["resolution"] == "high"

    pdf_block = build_document_input_block(b"%PDF-1.4 mock", resolution="medium")
    assert pdf_block["type"] == "document"
    assert pdf_block["mime_type"] == "application/pdf"
    img_block = build_image_input_block(b"PNG", mime_type="image/png", resolution="ultra_high")
    assert img_block["resolution"] == "ultra_high"


def test_router_tier_models_and_cross_model_critic() -> None:
    gem = _StubLLM("gemini", kind="cloud")
    codex = _StubLLM("openai_compatible", kind="hybrid")
    tier_cfg = {
        "execute": {"thinking_level": "medium", "models": {"gemini": "gemini-helium"}},
        "plan": {"thinking_level": "high", "models": {"gemini": "gemini-4-neon"}},
        "critic": {
            "thinking_level": "high",
            "priority": ["openai_compatible", "gemini"],
            "models": {"gemini": "gemini-4-carbon"},
        },
    }
    router = ModelRouter(
        {"gemini": gem, "openai_compatible": codex},
        priority=["gemini", "openai_compatible"],
        tier_routing=tier_cfg,
    )

    r_plan = router.route_and_generate("Diseña arquitectura v99", task_tier="plan")
    assert r_plan["ok"] is True
    assert r_plan["provider"] == "gemini"
    assert gem.received_calls[-1]["model"] == "gemini-4-neon"
    assert gem.received_calls[-1]["thinking_level"] == "high"

    r_exec = router.route_and_generate("Implementa ticket", task_tier="execute")
    assert r_exec["ok"] is True
    assert gem.received_calls[-1]["model"] == "gemini-helium"
    assert gem.received_calls[-1]["thinking_level"] == "medium"

    r_critic = router.route_and_generate(
        "Audita el diff",
        task_tier="critic",
        exclude_providers={"gemini"},
    )
    assert r_critic["ok"] is True
    assert r_critic["provider"] == "openai_compatible"
    assert r_critic["cross_model_review"] is True


def test_router_decision_respects_privacy_and_offline() -> None:
    secrets = _MemorySecrets({"GEMINI_API_KEY": "test-key"})
    dec = GeminiDecisionProvider(secrets=secrets)
    dec._http_client = _FakeHttpClient(  # type: ignore[assignment]
        [
            _FakeResp(429, {"error": {"message": "rate limit"}}),
            _FakeResp(
                200,
                {
                    "answers": {"ok_q": {"type": "noul", "noul": 0.95, "confidence": 0.95}},
                    "usage": {"total_input_tokens": 50, "total_output_tokens": 0},
                },
            ),
        ]
    )
    router = ModelRouter(
        {},
        priority=[],
        offline_only=False,
        allow_cloud_for_private=False,
        decision_provider=dec,
        sleep_fn=lambda _: None,
    )

    blocked = router.route_decision(
        "secreto bancario",
        {"ok_q": {"type": "noul", "instructions": "¿Es válido?"}},
        sensitivity=DataSensitivity.PRIVATE,
    )
    assert blocked["ok"] is False
    assert "PRIVATE" in blocked["error"]

    ok_res = router.route_decision(
        "texto de workspace",
        {"ok_q": {"type": "noul", "instructions": "¿Es válido?"}},
        sensitivity=DataSensitivity.WORKSPACE,
    )
    assert ok_res["ok"] is True
    assert ok_res["output_tokens"] == 0

    router.offline_only = True
    off_res = router.route_decision(
        "texto",
        {"ok_q": {"type": "noul", "instructions": "¿Es válido?"}},
    )
    assert off_res["ok"] is False
    assert "offline" in off_res["error"].lower()


def test_gemini_provider_thinking_level_optional_backward_compat() -> None:
    secrets = _MemorySecrets({"GEMINI_API_KEY": "test-key"})
    prov = GeminiProvider(secrets=secrets, model="gemini-3.1-flash-lite")
    fake_http = _FakeHttpClient(
        [
            _FakeResp(200, {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "hola"}]}]}),
            _FakeResp(200, {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "plan"}]}]}),
        ]
    )
    prov._http_client = fake_http  # type: ignore[assignment]

    r1 = prov.generate("di hola")
    assert r1["ok"] is True
    assert fake_http.calls[0]["json"]["model"] == "gemini-3.1-flash-lite"
    assert "generation_config" not in fake_http.calls[0]["json"]

    r2 = prov.generate("planifica", model="gemini-4-neon", thinking_level="high")
    assert r2["ok"] is True
    assert r2["model"] == "gemini-4-neon"
    assert fake_http.calls[1]["json"]["model"] == "gemini-4-neon"
    assert fake_http.calls[1]["json"]["generation_config"] == {"thinking_level": "high"}


def test_runtime_wires_decision_tool_live1_and_agents_workspace() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    rt = build_runtime(repo_root=repo_root, offline=True)
    try:
        spec = rt.registry.get_spec("evaluate_calibrated_decision")
        assert spec is not None
        assert spec.risk_level == RiskLevel.R0
        assert "evaluate_calibrated_decision" in DEFAULT_SPECIALISTS["critic"].allowed_tools
        assert "evaluate_calibrated_decision" in DEFAULT_SPECIALISTS["verification"].allowed_tools

        gem_cfg = rt.config.providers_raw["providers"]["gemini"]
        assert gem_cfg["live_model"] == "gemini-live-1"
        assert gem_cfg["decision_model"] == "gemini-decision-2"
        assert gem_cfg["execute_model"] == "gemini-helium"
        assert gem_cfg["plan_model"] == "gemini-4-neon"

        bridge_default = LiveVoiceBridge(rt)
        assert bridge_default.model == "gemini-live-1"
        bridge_legacy = LiveVoiceBridge(rt, model="gemini-3.8-live")
        assert bridge_legacy.model == "gemini-3.8-live"
    finally:
        rt.shutdown()

    # Validate .agents/ workspace artifacts & hooks contract
    agents_md_lines = (repo_root / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    assert len(agents_md_lines) <= 55

    hooks_cfg = json.loads((repo_root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    assert "nova-ruff-post-check" in hooks_cfg
    assert "nova-security-guard" in hooks_cfg

    guard_script = repo_root / ".agents" / "hooks" / "pre_security_guard.py"
    sec_payload = json.dumps(
        {
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": str(repo_root / "src" / "jarvis" / "security" / "policy.py")},
            }
        }
    )
    proc = subprocess.run(
        [sys.executable, str(guard_script)],
        input=sec_payload,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["decision"] == "force_ask"


def test_planner_uses_plan_tier_and_visual_decision2_helper() -> None:
    from jarvis.core.planner import CognitivePlanner
    from jarvis.tools.registry import InMemoryToolRegistry
    from jarvis.tools.visual_agent import _verify_visual_goal_with_decision2

    class _CaptureRouter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def route_and_generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"prompt": prompt, **kwargs})
            return {"ok": True, "json": {"steps": []}, "text": "{}"}

    cap_router = _CaptureRouter()
    planner = CognitivePlanner(cap_router, InMemoryToolRegistry())  # type: ignore[arg-type]
    plan = planner.build_plan("t_plan_tier", "Diseña una arquitectura distribuida paso a paso", {})
    assert plan.task_id == "t_plan_tier"
    assert len(cap_router.calls) == 1
    assert cap_router.calls[0]["task_tier"] == "plan"

    # Visual helper skips cleanly when api_key is empty (fail-open offline)
    skipped = _verify_visual_goal_with_decision2(b"\xff\xd8\xff\xe0", "abrir chrome", api_key="")
    assert skipped["ok"] is False
    assert skipped.get("skipped") is True

