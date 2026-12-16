from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".rl_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _safe_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


class AdaptivePolicyLearner:
    """
    JARVIS v4.0 Adaptive Learning Engine:
    - Reinforcement Learning (UCB1 Contextual Bandit) across strategies per domain
    - Few-Shot pattern induction from 2..8 examples
    - Active learning gap detection
    - Error-avoidance registry preventing repeat failures
    """

    def __init__(self, *, data_dir: Path, learning: Any = None, world_model: Any = None) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "rl_policy_state.json"
        self.learning = learning
        self.world_model = world_model
        self._lock = threading.Lock()
        self._state: dict[str, Any] | None = None

    def _ensure_state(self) -> dict[str, Any]:
        if self._state is not None:
            return self._state
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded["bandits"] = dict(loaded["bandits"]) if isinstance(loaded.get("bandits"), dict) else {}
                    loaded["few_shot_rules"] = [r for r in loaded["few_shot_rules"] if isinstance(r, dict)] if isinstance(loaded.get("few_shot_rules"), list) else []
                    loaded["error_lessons"] = [e for e in loaded["error_lessons"] if isinstance(e, dict)] if isinstance(loaded.get("error_lessons"), list) else []
                    self._state = loaded
                    return self._state
            except Exception:
                pass
        self._state = {"bandits": {}, "few_shot_rules": [], "error_lessons": []}
        return self._state

    def record_reward(self, *, domain: str, strategy: str, reward: float) -> dict[str, Any]:
        raw_rew = _safe_finite_float(reward)
        if raw_rew is None:
            return {"ok": False, "action": "record_reward", "error": "La recompensa debe ser un número finito válido."}
        dom = (domain or "general").strip().lower() or "general"
        strat = redact_secrets((strategy or "default").strip()) or "default"
        rew = max(-1.0, min(1.0, raw_rew))
        with self._lock:
            st = self._ensure_state()
            dom_map = st["bandits"].setdefault(dom, {"total_pulls": 0, "arms": {}})
            dom_map["total_pulls"] = int(dom_map.get("total_pulls", 0)) + 1
            arm = dom_map["arms"].setdefault(strat, {"count": 0, "q_value": 0.0, "last_reward": 0.0})
            n = int(arm["count"]) + 1
            alpha = max(0.15, 1.0 / n)
            q_new = float(arm["q_value"]) + alpha * (rew - float(arm["q_value"]))
            arm["count"] = n
            arm["q_value"] = round(q_new, 4)
            arm["last_reward"] = rew
            arm["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _atomic_write_json(self.state_path, st)
            return {
                "ok": True,
                "action": "record_reward",
                "domain": dom,
                "strategy": strat,
                "reward": rew,
                "q_value": arm["q_value"],
                "pulls": n,
            }

    def recommend_strategy(self, *, domain: str, candidates: list[str] | None = None) -> dict[str, Any]:
        dom = (domain or "general").strip().lower()
        with self._lock:
            st = self._ensure_state()
            dom_map = st["bandits"].get(dom) or {"total_pulls": 0, "arms": {}}
            arms = dom_map.get("arms") or {}
            err_sigs = [str(e.get("error_signature") or "").lower() for e in st.get("error_lessons", [])]

        raw_cands = [candidates] if isinstance(candidates, str) else (candidates if isinstance(candidates, (list, tuple)) else [])
        cleaned_cands: list[str] = []
        seen_cands: set[str] = set()
        for c in raw_cands:
            if c is None:
                continue
            sc = str(c).strip()
            if sc and sc not in seen_cands:
                seen_cands.add(sc)
                cleaned_cands.append(sc)
        pool = cleaned_cands or list(arms.keys()) or ["fast_path", "parallel_dag", "deep_causal"]
        total_pulls = max(1, int(dom_map.get("total_pulls", 0)))
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for strat in pool:
            if strat in arms:
                n = max(1, int(arms[strat]["count"]))
                q = float(arms[strat]["q_value"])
                ucb = q + 0.65 * math.sqrt(math.log(total_pulls + 1.0) / n)
            else:
                ucb = 1.25  # Optimistic exploration bonus for untried strategy
            if any(strat.lower() in es for es in err_sigs):
                ucb -= 0.75
            scored.append((round(ucb, 4), strat, arms.get(strat, {"count": 0, "q_value": 0.0})))

        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_strat, best_meta = scored[0]
        return {
            "ok": True,
            "action": "recommend_strategy",
            "domain": dom,
            "recommended_strategy": best_strat,
            "ucb_score": best_score,
            "ranking": [{"strategy": s, "ucb_score": sc, "stats": meta} for sc, s, meta in scored],
        }

    def induce_few_shot(
        self,
        *,
        examples: list[dict[str, Any]],
        rule_name: str = "few_shot_rule",
        query_input: Any = None,
    ) -> dict[str, Any]:
        valid_examples = [
            ex for ex in (examples if isinstance(examples, list) else [])
            if isinstance(ex, dict) and "input" in ex and "output" in ex
        ]
        if len(valid_examples) < 2:
            return {"ok": False, "error": "Se requieren al menos 2 ejemplos `{input, output}` válidos para inducir una regla few-shot."}
        pairs = [(ex.get("input"), ex.get("output")) for ex in valid_examples]
        rule_type = "mapping"
        details: dict[str, Any] = {}
        prediction = None

        # 1. Numeric affine rule detection (y = a*x + b)
        nums: list[tuple[float, float]] = []
        all_numeric = True
        for x_raw, y_raw in pairs:
            xf = _safe_finite_float(x_raw)
            yf = _safe_finite_float(y_raw)
            if xf is None or yf is None:
                all_numeric = False
                break
            nums.append((xf, yf))
        if all_numeric and len(nums) >= 2:
            anchor = nums[0]
            partner = next((pt for pt in nums[1:] if abs(pt[0] - anchor[0]) > 1e-9), None)
            if partner is not None:
                slope = (partner[1] - anchor[1]) / (partner[0] - anchor[0])
                intercept = anchor[1] - slope * anchor[0]
                if math.isfinite(slope) and math.isfinite(intercept) and all(
                    abs((slope * x + intercept) - y) < 1e-3 for x, y in nums
                ):
                    rule_type = "linear_numeric"
                    details = {"slope": round(slope, 6), "intercept": round(intercept, 6)}
                    if query_input is not None:
                        q_num = _safe_finite_float(query_input)
                        if q_num is not None:
                            pred_v = slope * q_num + intercept
                            if math.isfinite(pred_v):
                                prediction = round(pred_v, 6)

        # 2. String prefix/suffix or direct lookup fallback
        if rule_type == "mapping":
            str_pairs = [(str(x), str(y)) for x, y in pairs]
            if all(len(y) >= len(x) and y.startswith(x) for x, y in str_pairs):
                suffixes = {y[len(x):] for x, y in str_pairs}
                if len(suffixes) == 1:
                    suf = next(iter(suffixes))
                    rule_type = "string_suffix"
                    details = {"suffix": suf}
                    if query_input is not None:
                        prediction = f"{query_input}{suf}"
            if rule_type == "mapping":
                table = {str(x): y for x, y in pairs}
                details = {"examples_count": len(pairs), "table": table}
                if query_input is not None:
                    prediction = table.get(str(query_input), pairs[-1][1])

        rule_entry = {
            "name": redact_secrets(rule_name),
            "rule_type": rule_type,
            "details": details,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        with self._lock:
            st = self._ensure_state()
            st["few_shot_rules"].append(rule_entry)
            st["few_shot_rules"] = st["few_shot_rules"][-100:]
            _atomic_write_json(self.state_path, st)

        if self.learning is not None:
            self.learning.learn(
                f"Regla Few-Shot: {rule_name}",
                f"Regla inducida tipo={rule_type} detalles={details}",
                category="procedimiento",
                source="few_shot_induction",
            )

        return {
            "ok": True,
            "action": "induce_few_shot",
            "rule_type": rule_type,
            "details": details,
            "prediction": prediction,
        }

    def record_error_lesson(self, *, error_signature: str, root_cause: str, prevention_rule: str) -> dict[str, Any]:
        sig = redact_secrets((error_signature or "").strip())
        cause = redact_secrets((root_cause or "").strip())
        prev = redact_secrets((prevention_rule or "").strip())
        if not sig or not prev:
            return {"ok": False, "error": "Se requieren 'error_signature' y 'prevention_rule'."}
        with self._lock:
            st = self._ensure_state()
            entry = {
                "error_signature": sig,
                "root_cause": cause,
                "prevention_rule": prev,
                "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            st["error_lessons"].append(entry)
            st["error_lessons"] = st["error_lessons"][-150:]
            _atomic_write_json(self.state_path, st)
        if self.learning is not None:
            self.learning.learn(
                f"Prevención error: {sig[:40]}",
                f"Causa: {cause} | Regla prevención: {prev}",
                category="procedimiento",
                source="error_avoidance",
            )
        return {"ok": True, "action": "record_error_lesson", "entry": entry}

    def detect_knowledge_gaps(self) -> dict[str, Any]:
        questions: list[str] = []
        if self.world_model is not None:
            try:
                g = self.world_model._ensure_graph()
                weak = [e for e in (g.get("causal_edges") or []) if float(e.get("confidence", 1.0)) < 0.78]
                for e in weak[:4]:
                    questions.append(
                        f"¿Se verifica empíricamente que '{e.get('cause')}' provoca '{e.get('effect')}' en '{e.get('domain')}'?"
                    )
            except Exception:
                pass
        with self._lock:
            st = self._ensure_state()
            for er in st.get("error_lessons", [])[-3:]:
                questions.append(f"¿Queda automatizada la prevención ante '{er.get('error_signature')}'?")
        if not questions:
            questions = [
                "¿Qué métricas de rendimiento diario del usuario deben optimizarse prioritariamente?",
                "¿Qué fuentes locales de documentos o datasets deseas indexar en memoria permanente?",
            ]
        return {"ok": True, "action": "detect_knowledge_gaps", "active_learning_questions": questions}


def register_adaptive_learning_tool(registry: InMemoryToolRegistry, *, engine: AdaptivePolicyLearner) -> None:
    def adapt_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "recommend_strategy").strip().lower()
        if act == "record_reward":
            rew_v = _safe_finite_float(args.get("reward", 0.5))
            if rew_v is None:
                return {"ok": False, "action": "record_reward", "error": "El parámetro 'reward' debe ser un número finito."}
            return engine.record_reward(
                domain=str(args.get("domain") or "general"),
                strategy=str(args.get("strategy") or "default"),
                reward=rew_v,
            )
        if act == "recommend_strategy":
            return engine.recommend_strategy(
                domain=str(args.get("domain") or "general"),
                candidates=args.get("candidates"),
            )
        if act == "induce_few_shot":
            raw_ex = args.get("examples")
            return engine.induce_few_shot(
                examples=list(raw_ex) if isinstance(raw_ex, list) else [],
                rule_name=str(args.get("rule_name") or "few_shot_rule"),
                query_input=args.get("query_input"),
            )
        if act == "record_error_lesson":
            return engine.record_error_lesson(
                error_signature=str(args.get("error_signature") or ""),
                root_cause=str(args.get("root_cause") or ""),
                prevention_rule=str(args.get("prevention_rule") or ""),
            )
        if act == "detect_knowledge_gaps":
            return engine.detect_knowledge_gaps()
        return {"ok": False, "error": f"Acción adaptativa no soportada: {act}"}

    def verify_adapt(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="adaptive_policy_updated",
            evidence={"action": (out or {}).get("action"), "ok": ok},
        )

    registry.register(
        ToolSpec(
            name="adapt_from_feedback_and_rl",
            description=(
                "Motor de aprendizaje adaptativo y metaaprendizaje: refuerzo UCB1 (`record_reward`, `recommend_strategy`), "
                "inducción `induce_few_shot` desde 2-8 ejemplos, aprendizaje activo (`detect_knowledge_gaps`) "
                "y prevención de errores pasados (`record_error_lesson`)."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["memory_write", "rl_policy_update"],
            verification_strategy="adaptive_policy_updated",
            parameters_schema={
                "action": "string",
                "domain": "string",
                "strategy": "string",
                "reward": "number",
                "examples": "array",
                "query_input": "string",
                "error_signature": "string",
                "prevention_rule": "string",
            },
        ),
        adapt_handler,
        verify_adapt,
    )
