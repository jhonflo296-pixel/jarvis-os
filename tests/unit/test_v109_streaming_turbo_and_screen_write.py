from __future__ import annotations

import inspect
import json
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import jarvis.core.orchestrator as orch_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    DataSensitivity,
    OperatingMode,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
)
from jarvis.core.desktop_turn import DesktopTurn, bind_turn
from jarvis.core.orchestrator import (
    MissionOrchestrator,
    _format_guide_on_screen_result,
    _format_step_pill_label,
    _select_conversational_tier,
)
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import (
    GeminiProvider,
    LocalHeuristicPlannerProvider,
    _extract_clean_desktop_app_name,
    _filter_negated_steps,
    parse_screen_guidance_request,
)
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(REPO_ROOT / "configs" / fname, root / "configs" / fname)
    return root


class _FakeSecrets:
    def __init__(self, key: str = "test-gemini-key") -> None:
        self._key = key

    def get_secret(self, name: str) -> str | None:
        return self._key if name == "GEMINI_API_KEY" else None

    def set_secret(self, name: str, value: str) -> None:  # noqa: ARG002
        return None


class _FakeStreamResponse:
    def __init__(
        self,
        lines: list[str | bytes],
        *,
        status_code: int = 200,
        chunk_delay_s: float = 0.0,
        on_line_yielded: Any = None,
    ) -> None:
        self.status_code = status_code
        self._lines = lines
        self._chunk_delay_s = chunk_delay_s
        self._on_line_yielded = on_line_yielded
        self.headers: dict[str, str] = {}
        self.text = ""

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def iter_lines(self):
        for idx, line in enumerate(self._lines):
            if self._chunk_delay_s > 0:
                time.sleep(self._chunk_delay_s)
            if callable(self._on_line_yielded):
                self._on_line_yielded(idx, line)
            yield line


class _FakePostResponse:
    def __init__(self, body: dict[str, Any], *, status_code: int = 200) -> None:
        self.status_code = status_code
        self._body = body
        self.headers: dict[str, str] = {}
        self.text = json.dumps(body)

    def json(self) -> dict[str, Any]:
        return self._body


class _FakeHttpClient:
    def __init__(
        self,
        *,
        stream_lines: list[str | bytes] | None = None,
        stream_status: int = 200,
        stream_delay_s: float = 0.0,
        on_line_yielded: Any = None,
        post_reply: str = "Respuesta fallback completa.",
        post_status: int = 200,
        post_delay_s: float = 0.0,
    ) -> None:
        self.stream_lines = stream_lines if stream_lines is not None else []
        self.stream_status = stream_status
        self.stream_delay_s = stream_delay_s
        self.on_line_yielded = on_line_yielded
        self.post_reply = post_reply
        self.post_status = post_status
        self.post_delay_s = post_delay_s
        self.stream_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeStreamResponse:
        self.stream_calls.append({"method": method, "url": url, **kwargs})
        return _FakeStreamResponse(
            self.stream_lines,
            status_code=self.stream_status,
            chunk_delay_s=self.stream_delay_s,
            on_line_yielded=self.on_line_yielded,
        )

    def post(self, url: str, **kwargs: Any) -> _FakePostResponse:
        self.post_calls.append({"url": url, **kwargs})
        if self.post_delay_s > 0:
            time.sleep(self.post_delay_s)
        return _FakePostResponse(
            {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": self.post_reply}],
                    }
                ]
            },
            status_code=self.post_status,
        )


def _sse_chunk(parts: list[dict[str, Any]]) -> str:
    return "data: " + json.dumps({"candidates": [{"content": {"parts": parts}}]}, ensure_ascii=False)


def _make_orchestrator_with_router(
    tmp_path: Path,
    router: ModelRouter,
    *,
    metrics: MetricsRegistry | None = None,
) -> tuple[MissionOrchestrator, BoundedEventBus, MetricsRegistry]:
    bus = BoundedEventBus()
    reg = InMemoryToolRegistry()
    eff_metrics = metrics or MetricsRegistry()
    executor = SafeToolExecutor(
        registry=reg,
        policy=DeterministicPolicyEngine(sandbox=PathSandbox([tmp_path]), approvals=ApprovalManager()),
        locks=ResourceLockManager(),
        audit=AuditLog(),
        event_bus=bus,
        metrics=eff_metrics,
    )
    orch = MissionOrchestrator(
        session=SessionState(mode=OperatingMode.OPERATOR),
        router=router,
        planner=CognitivePlanner(router, reg),
        executor=executor,
        event_bus=bus,
    )
    return orch, bus, eff_metrics


# ---------------------------------------------------------------------------
# 1. GeminiProvider.generate_stream (SSE incremental streaming + fallbacks)
# ---------------------------------------------------------------------------


def test_gemini_generate_stream_sse_parses_chunks_skips_thought_and_sets_thinking_budget_zero() -> None:
    metrics = MetricsRegistry()
    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite", metrics=metrics)
    fake_http = _FakeHttpClient(
        stream_lines=[
            _sse_chunk([{"thought": True, "text": "razonamiento interno oculto"}]),
            _sse_chunk([{"text": "Hola "}]),
            "",
            "data: {malformed-json",
            _sse_chunk([{"thought": True, "text": "oculto 2"}, {"text": "mundo "}]),
            _sse_chunk([{"text": "rápido!"}]),
            "data: [DONE]",
        ],
        stream_delay_s=0.01,
    )
    prov._http_client = fake_http  # type: ignore[assignment]

    seen_chunks: list[tuple[str, str]] = []
    res = prov.generate_stream(
        "Saluda rápido",
        system="Sé breve.",
        on_chunk=lambda d, acc: seen_chunks.append((d, acc)),
        thinking_level="minimal",
        timeout_s=10.0,
    )

    assert res["ok"] is True
    assert res["streamed"] is True
    assert res["text"] == "Hola mundo rápido!"
    assert res["chunks"] == 3
    assert res["ttft_ms"] > 0
    assert res["latency_ms"] >= res["ttft_ms"]
    assert seen_chunks == [
        ("Hola ", "Hola "),
        ("mundo ", "Hola mundo "),
        ("rápido!", "Hola mundo rápido!"),
    ]
    assert len(fake_http.stream_calls) == 1
    assert len(fake_http.post_calls) == 0

    call = fake_http.stream_calls[0]
    assert call["url"].endswith("/v1beta/models/gemini-3.1-flash-lite:streamGenerateContent?alt=sse")
    assert call["json"]["generationConfig"] == {"temperature": 0.2, "thinkingConfig": {"thinkingBudget": 0}}
    assert call["json"]["systemInstruction"] == {"parts": [{"text": "Sé breve."}]}
    assert "llm.gemini.ttft" in metrics.snapshot().get("timings", {})


def test_gemini_generate_stream_omits_thinking_budget_on_non_minimal_or_heavy_model() -> None:
    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-helium")
    fake_http = _FakeHttpClient(stream_lines=[_sse_chunk([{"text": "Ok"}])])
    prov._http_client = fake_http  # type: ignore[assignment]

    res = prov.generate_stream("Hola", thinking_level="minimal")
    assert res["ok"] is True
    assert "thinkingConfig" not in fake_http.stream_calls[0]["json"]["generationConfig"]


@pytest.mark.parametrize("mode", ["http_500", "web_search", "empty_stream"])
def test_gemini_generate_stream_falls_back_seamlessly_to_generate(mode: str) -> None:
    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    if mode == "http_500":
        fake_http = _FakeHttpClient(stream_status=500, post_reply="Fallback HTTP 500.")
        enable_web = False
    elif mode == "web_search":
        fake_http = _FakeHttpClient(stream_lines=[_sse_chunk([{"text": "No debe usarse"}])], post_reply="Con búsqueda web.")
        enable_web = True
    else:
        fake_http = _FakeHttpClient(
            stream_lines=[_sse_chunk([{"thought": True, "text": "solo pensamiento"}])],
            post_reply="Fallback stream vacío.",
        )
        enable_web = False
    prov._http_client = fake_http  # type: ignore[assignment]

    seen: list[tuple[str, str]] = []
    res = prov.generate_stream(
        "Pregunta",
        on_chunk=lambda d, acc: seen.append((d, acc)),
        enable_web_search=enable_web,
        thinking_level="minimal",
    )

    assert res["ok"] is True
    assert res["streamed"] is False
    assert res["text"] == fake_http.post_reply
    assert seen == [(fake_http.post_reply, fake_http.post_reply)]
    assert len(fake_http.post_calls) >= 1
    if mode == "web_search":
        assert len(fake_http.stream_calls) == 0


def test_gemini_generate_stream_aborts_immediately_on_cancel_check() -> None:
    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    cancelled = {"flag": False}

    def _on_line(idx: int, _line: Any) -> None:
        if idx == 1:
            cancelled["flag"] = True

    fake_http = _FakeHttpClient(
        stream_lines=[
            _sse_chunk([{"text": "uno "}]),
            _sse_chunk([{"text": "dos "}]),
            _sse_chunk([{"text": "tres"}]),
        ],
        on_line_yielded=_on_line,
    )
    prov._http_client = fake_http  # type: ignore[assignment]

    seen: list[str] = []
    res = prov.generate_stream(
        "Cuenta",
        on_chunk=lambda d, _acc: seen.append(d),
        cancel_check=lambda: cancelled["flag"],
    )
    assert res["ok"] is False
    assert res.get("cancelled") is True
    assert seen == ["uno "]
    assert len(fake_http.post_calls) == 0


# ---------------------------------------------------------------------------
# 2. ModelRouter.route_text_stream (policies, privacy, circuit breaker, fallback)
# ---------------------------------------------------------------------------


def test_router_route_text_stream_enforces_privacy_offline_budget_and_circuit_breakers() -> None:
    class _SpyStreamCloud:
        name = "gemini"
        kind = "cloud"
        supports_web_search = True

        def __init__(self, *, fail: bool = False) -> None:
            self.fail = fail
            self.calls: list[dict[str, Any]] = []

        def is_available(self) -> bool:
            return True

        def generate_stream(self, prompt: str, *, on_chunk: Any = None, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"prompt": prompt, **kwargs})
            if self.fail:
                return {"ok": False, "status_code": 503, "error": "HTTP 503 overloaded"}
            for tok, acc in (("Hola ", "Hola "), ("NOVA", "Hola NOVA")):
                if callable(on_chunk):
                    on_chunk(tok, acc)
            return {"ok": True, "provider": self.name, "text": "Hola NOVA", "streamed": True, "ttft_ms": 12.0}

        def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:  # noqa: ARG002
            return {"ok": False, "error": "should_use_stream"}

    local = LocalHeuristicPlannerProvider()

    # 1) offline_only blocks cloud completely
    cloud_off = _SpyStreamCloud()
    r_off = ModelRouter({"gemini": cloud_off, "local_offline": local}, priority=["gemini", "local_offline"], offline_only=True)
    chunks_off: list[str] = []
    res_off = r_off.route_text_stream("Hola", on_chunk=lambda d, _a: chunks_off.append(d))
    assert res_off["ok"] is True
    assert res_off["provider"] == "local_offline"
    assert cloud_off.calls == []
    assert len(chunks_off) == 1

    # 2) PRIVATE sensitivity blocks cloud completely
    cloud_priv = _SpyStreamCloud()
    r_priv = ModelRouter(
        {"gemini": cloud_priv, "local_offline": local},
        priority=["gemini", "local_offline"],
        offline_only=False,
        allow_cloud_for_private=False,
    )
    res_priv = r_priv.route_text_stream("secreto bancario", sensitivity=DataSensitivity.PRIVATE)
    assert res_priv["ok"] is True
    assert res_priv["provider"] == "local_offline"
    assert cloud_priv.calls == []

    # 3) Budget exceeded blocks cloud
    cloud_bud = _SpyStreamCloud()
    gov = SimpleNamespace(is_budget_exceeded=lambda: True, record_api_usage=lambda **_kw: None)
    r_bud = ModelRouter(
        {"gemini": cloud_bud, "local_offline": local},
        priority=["gemini", "local_offline"],
        offline_only=False,
        governor=gov,
    )
    res_bud = r_bud.route_text_stream("Hola")
    assert res_bud["ok"] is True
    assert res_bud["provider"] == "local_offline"
    assert cloud_bud.calls == []

    # 4) Circuit breaker opens on flaky cloud streaming provider and degrades cleanly
    cloud_flaky = _SpyStreamCloud(fail=True)
    r_cb = ModelRouter(
        {"gemini": cloud_flaky, "local_offline": local},
        priority=["gemini", "local_offline"],
        offline_only=False,
        failure_threshold=2,
        cooldown_seconds=60.0,
        sleep_fn=lambda _s: None,
    )
    res_cb = r_cb.route_text_stream("Hola", max_retries_per_provider=2)
    assert res_cb["ok"] is True
    assert res_cb["provider"] == "local_offline"
    assert r_cb.circuit_status()["gemini"]["state"] == "open"

    # 5) Healthy streaming provider streams incrementally and passes minimal thinking_level
    cloud_ok = _SpyStreamCloud()
    metrics = MetricsRegistry()
    r_ok = ModelRouter(
        {"gemini": cloud_ok, "local_offline": local},
        priority=["gemini", "local_offline"],
        offline_only=False,
        metrics=metrics,
        tier_routing={"fast": {"thinking_level": "low", "models": {"gemini": "gemini-3.1-flash-lite"}}},
    )
    seen: list[tuple[str, str]] = []
    res_ok = r_ok.route_text_stream(
        "Hola",
        on_chunk=lambda d, a: seen.append((d, a)),
        task_tier="fast",
        thinking_level="minimal",
    )
    assert res_ok["ok"] is True
    assert res_ok["streamed"] is True
    assert res_ok["ttft_ms"] == 12.0
    assert seen == [("Hola ", "Hola "), ("NOVA", "Hola NOVA")]
    assert cloud_ok.calls[0]["model"] == "gemini-3.1-flash-lite"
    assert cloud_ok.calls[0]["thinking_level"] == "minimal"
    assert "router.ttft" in metrics.snapshot().get("timings", {})


# ---------------------------------------------------------------------------
# 3. Orchestrator streaming, tiering, web timeout cap, STOP/stale abort & TTFT benchmark
# ---------------------------------------------------------------------------


def test_orchestrator_conversational_tier_web_timeout_cap_and_modularity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Strict line-count invariants
    assert len(inspect.getsourcelines(MissionOrchestrator.run_mission)[0]) <= 95
    assert len(inspect.getsourcelines(LocalHeuristicPlannerProvider._plan_single_clause)[0]) <= 40

    # Tier routing: fast by default (even longer interactive queries), execute only for explicitly complex requests
    assert _select_conversational_tier("¿Qué es el efecto Doppler?") == "fast"
    assert _select_conversational_tier("Explícame con claridad " + ("un ejemplo breve " * 30)) == "fast"
    assert _select_conversational_tier("Haz un análisis profundo y arquitectura completa de un sistema distribuido.") == "execute"
    assert _select_conversational_tier("Dame código completo e implementa un algoritmo de consenso distribuido.") == "execute"

    # Web search timeout cap <= 1.8 s
    seen_timeouts: list[float] = []

    def _fake_web(query: str, max_results: int = 5, timeout_s: float = 4.0) -> dict[str, Any]:  # noqa: ARG001
        seen_timeouts.append(float(timeout_s))
        return {"ok": True, "query": query, "count": 0, "results": []}

    monkeypatch.setattr(orch_mod, "_web_search_fast_http", _fake_web)

    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    prov._http_client = _FakeHttpClient(post_reply="Verificado en web.")  # type: ignore[assignment]
    router = ModelRouter({"gemini": prov}, priority=["gemini"], offline_only=False)
    orch, _bus, _metrics = _make_orchestrator_with_router(tmp_path, router)
    try:
        task = orch.run_mission(UserRequest(text="¿Cuál es el precio actual de Bitcoin?", source="gui"))
        assert task.status == TaskStatus.SUCCEEDED
        assert len(seen_timeouts) == 1
        assert seen_timeouts[0] <= 1.8
    finally:
        orch.shutdown()


def test_orchestrator_sse_streaming_emits_live_events_and_beats_blocking_ttft_benchmark(
    tmp_path: Path,
) -> None:
    """TTFT benchmark: BEFORE (blocking full-turn generate) vs AFTER (SSE incremental stream -> skydive_bar)."""
    chunks = ["La ", "luz ", "viaja ", "muy ", "rápido ", "en el vacío."]
    chunk_delay_s = 0.035  # 6 chunks * 35ms = ~210ms total generation time

    # --- BEFORE: blocking generate() waits for entire response before first text appears ---
    prov_before = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    prov_before._http_client = _FakeHttpClient(
        post_reply="".join(chunks),
        post_delay_s=len(chunks) * chunk_delay_s,
    )  # type: ignore[assignment]
    t_b0 = time.perf_counter()
    res_before = prov_before.generate("¿Qué tan rápido viaja la luz?")
    ttft_before_ms = (time.perf_counter() - t_b0) * 1000.0
    assert res_before["ok"] is True

    # --- AFTER: SSE generate_stream -> ModelRouter.route_text_stream -> orchestrator -> agent.skydive_bar ---
    prov_after = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")
    prov_after._http_client = _FakeHttpClient(
        stream_lines=[_sse_chunk([{"text": c}]) for c in chunks],
        stream_delay_s=chunk_delay_s,
    )  # type: ignore[assignment]
    router = ModelRouter(
        {"gemini": prov_after},
        priority=["gemini"],
        offline_only=False,
        tier_routing={"fast": {"thinking_level": "low", "models": {"gemini": "gemini-3.1-flash-lite"}}},
    )
    orch, bus, metrics = _make_orchestrator_with_router(tmp_path, router)
    bar_events: list[tuple[float, dict[str, Any]]] = []
    t_a0 = time.perf_counter()
    bus.subscribe("agent.skydive_bar", lambda _topic, payload: bar_events.append(((time.perf_counter() - t_a0) * 1000.0, dict(payload or {}))))
    try:
        task = orch.run_mission(UserRequest(text="Solo responde: ¿qué tan rápido viaja la luz?", source="skydive_bar"))
        assert task.status == TaskStatus.SUCCEEDED
        assert task.response_text == "".join(chunks)

        # Must have multiple incremental streaming=True events + final streaming=False event, all live_stream=True
        streaming_evts = [(ts, ev) for ts, ev in bar_events if ev.get("action") == "text" and ev.get("streaming") is True]
        final_evts = [(ts, ev) for ts, ev in bar_events if ev.get("action") == "text" and ev.get("streaming") is False]
        assert len(streaming_evts) >= 3, f"Expected progressive chunks, got {bar_events}"
        assert len(final_evts) == 1
        assert all(ev.get("live_stream") is True for _ts, ev in streaming_evts + final_evts)
        assert final_evts[0][1]["text"] == "".join(chunks)

        # Progressive monotonic growth ("pam-pam-pam")
        lengths = [len(ev["text"]) for _ts, ev in streaming_evts]
        assert lengths == sorted(lengths) and lengths[0] < lengths[-1]

        # TTFT benchmark assertion: first live UI chunk arrives FAR faster than blocking full-turn wait
        ttft_after_ms = streaming_evts[0][0]
        assert ttft_after_ms < ttft_before_ms * 0.5, (
            f"Expected SSE TTFT ({ttft_after_ms:.1f}ms) < 50% of blocking TTFT ({ttft_before_ms:.1f}ms)"
        )
        assert "orchestrator.conversation.ttft" in metrics.snapshot().get("timings", {})
    finally:
        orch.shutdown()


def test_orchestrator_streaming_aborts_cleanly_on_stop_and_stale_turn(tmp_path: Path) -> None:
    # 1) STOP token cancellation mid-stream emits ZERO post-STOP events
    chunk_seen = threading.Event()
    release_next = threading.Event()

    prov = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")

    def _on_line(idx: int, _line: Any) -> None:
        if idx == 1:
            chunk_seen.set()
            release_next.wait(timeout=1.5)

    prov._http_client = _FakeHttpClient(
        stream_lines=[
            _sse_chunk([{"text": "Inicio "}]),
            _sse_chunk([{"text": "bloqueado "}]),
            _sse_chunk([{"text": "nunca debe aparecer"}]),
        ],
        on_line_yielded=_on_line,
    )  # type: ignore[assignment]
    router = ModelRouter({"gemini": prov}, priority=["gemini"], offline_only=False)
    orch, bus, _metrics = _make_orchestrator_with_router(tmp_path / "stop_case", router)
    bar_events: list[dict[str, Any]] = []
    bus.subscribe("agent.skydive_bar", lambda _topic, payload: bar_events.append(dict(payload or {})))

    result_box: list[Any] = []
    try:
        t = threading.Thread(
            target=lambda: result_box.append(
                orch.run_mission(UserRequest(text="Hola, ¿cómo estás?", source="skydive_bar"))
            )
        )
        t.start()
        assert chunk_seen.wait(timeout=2.0) is True
        orch.stop_all("STOP during stream")
        count_after_stop = len(bar_events)
        release_next.set()
        t.join(timeout=3.0)
        assert len(result_box) == 1
        assert result_box[0].status == TaskStatus.CANCELLED
        assert len(bar_events) == count_after_stop
        assert all("nunca debe aparecer" not in str(e.get("text") or "") for e in bar_events)
        assert not any(e.get("streaming") is False for e in bar_events)
    finally:
        orch.shutdown()

    # 2) stale_turn() invalidated mid-stream aborts immediately with ZERO post-invalidation events
    turn = DesktopTurn(guide=False)
    prov2 = GeminiProvider(secrets=_FakeSecrets(), model="gemini-3.1-flash-lite")

    def _invalidate_mid_stream(idx: int, _line: Any) -> None:
        if idx == 1:
            turn.invalidate()

    prov2._http_client = _FakeHttpClient(
        stream_lines=[
            _sse_chunk([{"text": "Primero "}]),
            _sse_chunk([{"text": "invalidado "}]),
            _sse_chunk([{"text": "descartado"}]),
        ],
        on_line_yielded=_invalidate_mid_stream,
    )  # type: ignore[assignment]
    router2 = ModelRouter({"gemini": prov2}, priority=["gemini"], offline_only=False)
    orch2, bus2, _ = _make_orchestrator_with_router(tmp_path / "stale_case", router2)
    stale_evts: list[dict[str, Any]] = []
    bus2.subscribe("agent.skydive_bar", lambda _t, p: stale_evts.append(dict(p or {})))
    try:
        with bind_turn(turn):
            res_stale = orch2.run_mission(UserRequest(text="Hola, ¿cómo estás?", source="skydive_bar"))
        assert res_stale.status == TaskStatus.CANCELLED
        assert all("descartado" not in str(e.get("text") or "") for e in stale_evts)
        assert not any(e.get("streaming") is False for e in stale_evts)
    finally:
        orch2.shutdown()


# ---------------------------------------------------------------------------
# 4. Deterministic Zero-LLM On-Screen Writing & Leading-Filler App Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prompt", "expected_text"),
    [
        ("escribe en la pantalla «Hola»", "Hola"),
        ("Escribe en la pantalla «Listo para trabajar»", "Listo para trabajar"),
        ("escribe en pantalla Hola mundo", "Hola mundo"),
        ("escribe en la pantalla: Reunión a las 5", "Reunión a las 5"),
        ("pon un texto en la pantalla que diga Listo para trabajar", "Listo para trabajar"),
        ("pon en la pantalla un texto que diga «Hola NOVA»", "Hola NOVA"),
        ("anota en la pantalla Revisar presupuesto", "Revisar presupuesto"),
        ("escribe «Hola mundo» en la pantalla", "Hola mundo"),
        ("por favor escribe en la pantalla «Sin clics» sin hacer clic", "Sin clics"),
    ],
)
def test_on_screen_writing_routes_zero_llm_to_guide_on_screen_note(prompt: str, expected_text: str) -> None:
    parsed = parse_screen_guidance_request(prompt)
    assert parsed is not None, prompt
    assert parsed["action"] == "show"
    assert parsed["preferred_shape"] == "note"
    assert parsed["text"] == expected_text
    assert parsed["goal"]

    class _ForbiddenRouter(ModelRouter):
        def __init__(self) -> None:
            super().__init__({}, priority=[], offline_only=True)
            self.calls = 0

        def route_and_generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {"ok": False, "error": "forbidden"}

    reg = InMemoryToolRegistry()
    for tname in ("guide_on_screen", "operate_desktop_app", "write_text_file", "open_application"):
        reg.register(ToolSpec(name=tname, description=tname, risk_level=RiskLevel.R0), lambda _a: {"ok": True})
    spy_router = _ForbiddenRouter()
    planner = CognitivePlanner(spy_router, reg)

    intent = planner.classify_intent(prompt)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    plan = planner.build_plan("t_note", prompt, {})
    assert spy_router.calls == 0
    assert len(plan.steps) == 1
    step = plan.steps[0]
    assert step.tool_name == "guide_on_screen"
    assert step.arguments["action"] == "show"
    assert step.arguments["preferred_shape"] == "note"
    assert step.arguments["text"] == expected_text
    assert step.idempotent is True
    assert _format_step_pill_label(step) == "Escribiendo en pantalla..."


def test_on_screen_writing_never_hijacks_notepad_negations_or_arrows(tmp_path: Path) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v109_no_hijack"), offline=True)
    try:
        # 1) Bloc de notas typing -> operate_desktop_app (NEVER guide_on_screen)
        for p_np in (
            "escribe en el Bloc de notas hola",
            "Usa Bloc de notas para escribir 'hola mundo'",
            "En el Bloc de notas escribe hola NOVA",
        ):
            assert parse_screen_guidance_request(p_np) is None, p_np
            plan = rt.planner.try_fast_build_plan("t_np", p_np)
            assert plan is not None and [s.tool_name for s in plan.steps] == ["operate_desktop_app"]

        # 2) Negated Notepad open-only -> open_application
        p_open_only = "Abre Bloc de notas, sin escribir ni guardar nada."
        assert parse_screen_guidance_request(p_open_only) is None
        plan_open = rt.planner.try_fast_build_plan("t_open", p_open_only)
        assert plan_open is not None and [s.tool_name for s in plan_open.steps] == ["open_application"]

        # 3) Screen + write negation -> conversation (0 steps)
        for p_neg in (
            "No mires la pantalla ni escribas nada",
            "No escribas en la pantalla nada",
        ):
            assert parse_screen_guidance_request(p_neg) is None, p_neg
            assert rt.planner.classify_intent(p_neg).requires_tools is False
            plan_neg = rt.planner.try_fast_build_plan("t_neg", p_neg)
            assert plan_neg is not None and plan_neg.steps == []

        # 4) Post-plan negation filter strips rogue guide_on_screen(preferred_shape="note") on write negation
        rogue_note = [
            PlanStep(
                step_id="s1",
                title="Nota",
                tool_name="guide_on_screen",
                arguments={"action": "show", "preferred_shape": "note", "text": "x"},
            )
        ]
        assert _filter_negated_steps("Abre Bloc de notas, sin escribir ni guardar nada.", rogue_note) == []

        # 5) Arrow guidance on screen stays arrow, NOT note
        arr = parse_screen_guidance_request("Pon una flecha en la pantalla apuntando al botón Guardar")
        assert arr is not None and arr["preferred_shape"] == "arrow"

        # 6) Direct screen note summary formatting preserves summary_es cleanly
        formatted = _format_guide_on_screen_result(
            {
                "ok": True,
                "mode": "guide",
                "found": True,
                "marks_drawn": 1,
                "localization_source": "direct_screen_note",
                "annotations": [{"shape": "note", "label": "Hola"}],
                "summary_es": "Escribí en pantalla: «Hola».",
            }
        )
        assert formatted == "Escribí en pantalla: «Hola»."
    finally:
        rt.shutdown()


@pytest.mark.parametrize(
    ("spoken", "expected_app"),
    [
        ("ya abre el Google Chrome", "Google Chrome"),
        ("oye abre el Google Chrome", "Google Chrome"),
        ("a ver abre el Google Chrome", "Google Chrome"),
        ("por favor abre el Google Chrome", "Google Chrome"),
        ("entonces abre el Google Chrome", "Google Chrome"),
        ("bueno abre el Google Chrome", "Google Chrome"),
        ("ya, por favor, abre la Calculadora", "Calculadora"),
        ("oye, a ver, abre el Bloc de notas", "Bloc de notas"),
        ("ya abre el Spotify", "Spotify"),
        ("entonces abre Blender", "Blender"),
    ],
)
def test_leading_conversational_fillers_stripped_cleanly_from_app_names(spoken: str, expected_app: str) -> None:
    cleaned = _extract_clean_desktop_app_name(spoken)
    assert cleaned == expected_app
    assert "ya abre" not in cleaned.lower()
    assert "oye abre" not in cleaned.lower()


def test_plan_browser_and_apps_strips_leading_fillers_for_chrome_and_desktop_apps() -> None:
    h = LocalHeuristicPlannerProvider()

    # Desktop apps with leading conversational fillers extract clean app_name
    for spoken, expected in (
        ("ya abre la app Spotify", "Spotify"),
        ("oye abre el Blender", "Blender"),
        ("a ver abre la app Discord", "Discord"),
        ("entonces abre la app Notion", "Notion"),
        ("bueno abre el Google Earth", "Google Earth"),
        ("ya abre el VLC", "VLC"),
    ):
        steps, ok = h._plan_clauses(spoken)
        assert ok is True and len(steps) == 1, (spoken, steps)
        assert steps[0]["tool_name"] == "open_or_focus_app"
        assert steps[0]["arguments"]["app_name"] == expected

    # Spoken Chrome with leading fillers routes cleanly to Chrome browser launch
    for spoken_chrome in (
        "ya abre el Google Chrome",
        "oye abre el Google Chrome",
        "bueno abre el Google Chrome",
    ):
        steps, ok = h._plan_clauses(spoken_chrome)
        assert ok is True and len(steps) == 1
        assert steps[0]["tool_name"] == "open_browser_url"
        assert steps[0]["arguments"]["url"] == "https://www.google.com"
