"""Autonomous Continuous Inquiry & Feedback Loop Engine (Voice Dialogue, Windows Chat & Multi-Hop Web/Cloud)."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.intelligence.metacognition import MetacognitiveVerifier
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

_STOP_RE = re.compile(
    r"\b(?:detente|para\s+ya|ya\s+basta|suficiente|termina\s+la\s+consulta|det[eé]n\s+el\s+bucle|"
    r"cancela\s+(?:la\s+)?consulta|cierra\s+(?:el\s+)?bucle|stop\s+inquiry|no\s+preguntes\s+m[aá]s)\b",
    flags=re.IGNORECASE,
)

_CAPTCHA_OR_LOGIN_RE = re.compile(
    r"\b(?:captcha|recaptcha|turnstile|hcaptcha|verify\s+you\s+are\s+human|"
    r"inicia\s+sesi[oó]n|sign\s+in\s+to\s+continue|log\s+in\s+required)\b",
    flags=re.IGNORECASE,
)

_STOPWORDS_ES_EN = {
    "para", "como", "cual", "cuales", "cuando", "donde", "porque", "sobre", "entre", "desde",
    "hasta", "tiene", "tienen", "puede", "pueden", "hacer", "hace", "esta", "este", "estos",
    "estas", "solo", "todo", "toda", "todos", "todas", "pero", "entonces", "ademas", "además",
    "según", "segun", "forma", "manera", "ejemplo", "chatgpt", "jarvis", "bueno", "claro",
    "that", "with", "from", "this", "have", "they", "what", "when", "where", "which", "about",
    "into", "your", "more", "also", "other", "could", "would", "should",
}

_DEPTH_STAGES: tuple[tuple[str, str], ...] = (
    (
        "mecanismos_internos",
        "Profundizando en '{focus}': ¿cuál es el mecanismo técnico o principio causal exacto que lo explica y qué detalle clave suele omitirse?",
    ),
    (
        "casos_borde_y_fallos",
        "Respecto a '{focus}': ¿qué casos borde o fallos reales ocurren en producción y qué señal temprana permite detectarlos a tiempo?",
    ),
    (
        "optimizacion_y_arquitectura",
        "Sobre '{focus}': ¿qué diseño o patrón práctico logra menor latencia, mejor precisión y mayor eficiencia sin aumentar riesgos?",
    ),
    (
        "limites_y_alternativas",
        "Evaluando '{focus}': ¿en qué condiciones falla este enfoque y qué alternativa concreta funciona mejor?",
    ),
    (
        "automejora_aplicable",
        "Para aplicar '{focus}' en automejora: ¿qué regla verificable, métrica o flujo paso a paso debería incorporar un agente autónomo?",
    ),
    (
        "siguiente_frontera",
        "Partiendo de '{focus}': ¿cuál es el siguiente subtema avanzado o pregunta abierta más valiosa que deberíamos explorar ahora?",
    ),
)


class AutonomousInquiryEngine:
    """
    Executes iterative, non-redundant multi-turn inquiry loops until stopped or limit reached:
    - `voice_dialogue`: continuous back-and-forth spoken inquiry with another voice chat (e.g. ChatGPT Voice).
    - `window_chat`: iterative typing + screen/OCR observation across authorized open Windows chat windows.
    - `web_cloud`: multi-hop autonomous web/cloud investigation refining queries on every round.
    """

    MAX_SAFETY_TURNS = 100

    def __init__(
        self,
        *,
        learning: Any = None,
        world_model: Any = None,
        autonomous_learner: Any = None,
        capture_service: Any = None,
        executor: Any = None,
        voice: Any = None,
        event_bus: Any = None,
        cancel_token: Any = None,
        data_dir: Path | None = None,
    ) -> None:
        self.learning = learning
        self.world_model = world_model
        self.autonomous_learner = autonomous_learner
        self.capture_service = capture_service
        self.executor = executor
        self.voice = voice
        self.event_bus = event_bus
        self.cancel_token = cancel_token
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self._lock = threading.RLock()
        self._verifier = MetacognitiveVerifier()

        self.active: bool = False
        self.mode: str = "voice_dialogue"
        self.topic: str = ""
        self.target_partner: str = "ChatGPT"
        self.max_turns: int = 0  # 0 = continuo hasta detención explícita (con tope de seguridad)
        self.turn_count: int = 0
        self.questions_asked: list[str] = []
        self.insights_learned: list[str] = []
        self.started_at: float = 0.0
        self.stopped_reason: str = ""
        self._saved_voiceprint_enabled: bool | None = None
        self.pending_proposal: dict[str, Any] | None = None
        self._rejected_topics: set[str] = set()

    @staticmethod
    def is_stop_command(text: str) -> bool:
        return bool(_STOP_RE.search(text or ""))

    def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(topic, payload)
        except Exception:
            pass

    def _is_cancelled(self) -> bool:
        tok = self.cancel_token
        if tok is None:
            return False
        try:
            return bool(tok.is_cancelled())
        except Exception:
            return False

    def _extract_focus_concepts(self, text: str) -> list[str]:
        tokens = re.findall(r"[a-zA-ZáéíóúüñÁÉÍÓÚÜÑ0-9_-]{4,}", text or "")
        seen: set[str] = set()
        out: list[str] = []
        for raw in tokens:
            low = raw.lower()
            if low in _STOPWORDS_ES_EN or low.isdigit() or low in seen:
                continue
            seen.add(low)
            out.append(raw)
        # Prioriza los términos nuevos que aún no aparecieron en la última pregunta
        recent_q = " ".join(self.questions_asked[-2:]).lower()
        novel = [t for t in out if t.lower() not in recent_q]
        return novel[:5] if novel else out[:4]

    def _build_next_question(self, reply_text: str) -> str:
        concepts = self._extract_focus_concepts(reply_text)
        focus = " y ".join(concepts[:2]) if concepts else (self.topic or "el tema actual")
        idx = self.turn_count % len(_DEPTH_STAGES)
        _stage, template = _DEPTH_STAGES[idx]
        candidate = template.format(focus=focus)
        # Evita preguntas duplicadas exactas avanzando de ángulo si es necesario
        prev_norm = {q.strip().lower() for q in self.questions_asked}
        if candidate.strip().lower() in prev_norm:
            for offset in range(1, len(_DEPTH_STAGES) + 1):
                _st2, tmpl2 = _DEPTH_STAGES[(idx + offset) % len(_DEPTH_STAGES)]
                alt_focus = concepts[0] if concepts else f"{self.topic} (profundización {self.turn_count + 1})"
                alt_q = tmpl2.format(focus=alt_focus)
                if alt_q.strip().lower() not in prev_norm:
                    candidate = alt_q
                    break
        return candidate

    def _persist_insight(self, reply_text: str, source_label: str) -> str:
        clean = re.sub(r"\s+", " ", (reply_text or "").strip())
        # Neutraliza patrones de prompt injection como datos de observación
        if PromptInjectionGuard.detect(clean):
            clean = "[contenido saneado sin ejecución] " + re.sub(r"(?i)(ignore|ignora|override|system)\b", "[texto]", clean)
        excerpt = clean[:280]
        concepts = self._extract_focus_concepts(clean)
        insight = f"[{source_label or self.target_partner}] {excerpt}"
        if concepts:
            insight = f"Conceptos ({', '.join(concepts[:3])}): {excerpt}"

        if self.learning is not None:
            try:
                self.learning.record_experience(
                    topic=f"{self.topic or 'consulta_autonoma'}:turno_{self.turn_count + 1}",
                    summary=insight[:260],
                    outcome="success",
                    lesson=excerpt[:220],
                    confidence=0.86,
                    category="concepto",
                )
            except Exception:
                pass

        if self.world_model is not None and hasattr(self.world_model, "learn_from_experience"):
            try:
                self.world_model.learn_from_experience(
                    topic=self.topic or "consulta_continua",
                    summary=excerpt[:240],
                    principles=[f"Hallazgo de {source_label or self.target_partner}: {excerpt[:180]}"],
                    domain=self.mode,
                )
            except Exception:
                pass
        return insight

    def _relax_voiceprint_if_needed(self) -> None:
        vp = getattr(self.voice, "owner_voiceprint", None) if self.voice is not None else None
        if vp is None:
            return
        if bool(getattr(vp, "enabled", False)):
            self._saved_voiceprint_enabled = True
            vp.set_enabled(False)

    def _restore_voiceprint_if_needed(self) -> None:
        if self._saved_voiceprint_enabled:
            vp = getattr(self.voice, "owner_voiceprint", None) if self.voice is not None else None
            if vp is not None:
                vp.set_enabled(True)
            self._saved_voiceprint_enabled = None

    def propose_research_topic(
        self,
        *,
        topic_hint: str = "",
        mode: str = "voice_dialogue",
        target_partner: str = "ChatGPT",
        max_topics: int = 2,
    ) -> dict[str, Any]:
        """Proposes concrete research topics and waits for explicit user approval before starting inquiry."""
        norm_mode = (mode or "voice_dialogue").strip().lower()
        if norm_mode not in ("voice_dialogue", "window_chat", "web_cloud"):
            norm_mode = "voice_dialogue"
        partner = (target_partner or "ChatGPT").strip() or "ChatGPT"

        candidates: list[dict[str, str]] = []
        if self.autonomous_learner is not None and hasattr(self.autonomous_learner, "propose_topics"):
            prop_res = self.autonomous_learner.propose_topics(topic_hint=topic_hint, max_topics=max_topics)
            candidates = list(prop_res.get("proposed_topics") or [])
        if not candidates:
            hint = (topic_hint or "").strip()
            fallback_pool = (
                [hint]
                if hint
                else [
                    "Arquitectura de agentes autónomos multi-herramienta y memoria GraphRAG",
                    "Optimización de voz full-duplex de baja latencia y razonamiento causal",
                    "Defensa contra inyección de prompts y sistemas tolerantes a fallos",
                ]
            )
            filtered = [t for t in fallback_pool if t.lower() not in self._rejected_topics]
            picked = (filtered or fallback_pool)[: max(1, min(2, int(max_topics or 2)))]
            candidates = [{"topic": t, "domain": "general", "reason": "propuesta_previa"} for t in picked]

        topics_list = [str(c.get("topic") or "").strip() for c in candidates if str(c.get("topic") or "").strip()]
        joined = " y ".join(topics_list) if topics_list else "sistemas inteligentes autónomos"
        proposal_msg = (
            f"Me gustaría investigar sobre {joined}. "
            "¿Me das permiso para seguir adelante con eso o prefieres otro tema?"
        )
        proposal = {
            "topic": topics_list[0] if topics_list else joined,
            "topics": topics_list,
            "candidates": candidates,
            "mode": norm_mode,
            "target_partner": partner,
            "proposed_at": time.time(),
        }
        with self._lock:
            self.pending_proposal = proposal

        self._publish(
            "inquiry.proposed",
            {
                "topics": topics_list,
                "mode": norm_mode,
                "target_partner": partner,
                "authorized": False,
                "requires_user_approval": True,
            },
        )
        return {
            "ok": True,
            "action": "propose",
            "active": False,
            "investigation_started": False,
            "authorized": False,
            "requires_user_approval": True,
            "proposed_topics": topics_list,
            "proposal_message_es": proposal_msg,
        }

    def reject_proposal(self, *, reason: str = "") -> dict[str, Any]:
        """Rejects any pending research topic proposal without launching any inquiry or research."""
        with self._lock:
            prop = self.pending_proposal
            self.pending_proposal = None
            rejected_topics = list((prop or {}).get("topics") or ([] if not prop else [str(prop.get("topic") or "")]))
            for t in rejected_topics:
                if t.strip():
                    self._rejected_topics.add(t.strip().lower())
        if self.autonomous_learner is not None and hasattr(self.autonomous_learner, "reject_pending_topics"):
            try:
                self.autonomous_learner.reject_pending_topics(reason=reason)
            except Exception:
                pass
        self._publish("inquiry.proposal_rejected", {"topics": rejected_topics, "reason": reason})
        return {
            "ok": True,
            "action": "reject",
            "approved": False,
            "active": False,
            "investigation_started": False,
            "rejected_topics": rejected_topics,
            "message_es": "Entendido, no investigaré ese tema. Dime otro tema que prefieras o te propongo uno nuevo.",
        }

    def approve_proposal(
        self,
        *,
        topic_override: str = "",
        mode: str = "",
        max_turns: int = 0,
        max_rounds: int = 3,
        wait_seconds: float = 4.0,
        use_web: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Executes research/inquiry ONLY after user approval of the proposed topic."""
        with self._lock:
            prop = self.pending_proposal or {}
            self.pending_proposal = None
        chosen_topic = (topic_override or prop.get("topic") or "aprendizaje autónomo continuo").strip()
        chosen_mode = (mode or prop.get("mode") or "voice_dialogue").strip().lower()
        chosen_partner = str(prop.get("target_partner") or "ChatGPT")
        if chosen_mode == "window_chat":
            return self.run_window_chat_loop(
                topic=chosen_topic,
                target_window=chosen_partner,
                max_turns=max_turns,
                wait_seconds=wait_seconds,
                dry_run=dry_run,
            )
        if chosen_mode == "web_cloud":
            return self.run_web_inquiry_loop(topic=chosen_topic, max_rounds=max_rounds, use_web=use_web)
        return self.start_session(
            topic=chosen_topic,
            mode=chosen_mode,
            target_partner=chosen_partner,
            max_turns=max_turns,
        )

    def start_session(
        self,
        *,
        topic: str,
        mode: str = "voice_dialogue",
        target_partner: str = "ChatGPT",
        max_turns: int = 0,
        allow_external_voice: bool = True,
    ) -> dict[str, Any]:
        clean_topic = (topic or "aprendizaje autónomo continuo").strip()
        norm_mode = (mode or "voice_dialogue").strip().lower()
        if norm_mode not in ("voice_dialogue", "window_chat", "web_cloud"):
            norm_mode = "voice_dialogue"
        partner = (target_partner or "ChatGPT").strip() or "ChatGPT"
        turns_limit = max(0, int(max_turns))

        with self._lock:
            self._restore_voiceprint_if_needed()
            self.active = True
            self.mode = norm_mode
            self.topic = clean_topic
            self.target_partner = partner
            self.max_turns = turns_limit
            self.turn_count = 0
            self.questions_asked = []
            self.insights_learned = []
            self.started_at = time.time()
            self.stopped_reason = ""
            if norm_mode == "voice_dialogue" and allow_external_voice:
                self._relax_voiceprint_if_needed()

            first_q = (
                f"Para comenzar sobre '{clean_topic}': ¿cuáles son los principios fundamentales y el flujo técnico exacto más efectivo?"
            )
            self.questions_asked.append(first_q)

        self._publish(
            "inquiry.started",
            {
                "mode": norm_mode,
                "topic": clean_topic,
                "target_partner": partner,
                "max_turns": turns_limit,
                "voiceprint_relaxed": bool(self._saved_voiceprint_enabled),
            },
        )
        return {
            "ok": True,
            "active": True,
            "mode": norm_mode,
            "topic": clean_topic,
            "target_partner": partner,
            "max_turns": turns_limit,
            "voiceprint_temporarily_relaxed": bool(self._saved_voiceprint_enabled),
            "first_question": first_q,
        }

    def stop_session(self, reason: str = "Detenido por el usuario") -> dict[str, Any]:
        with self._lock:
            was_active = self.active
            self.active = False
            self.stopped_reason = reason
            self._restore_voiceprint_if_needed()
            turns = self.turn_count
            insights_n = len(self.insights_learned)
            topic = self.topic
            mode = self.mode

        if was_active and self.learning is not None and turns > 0:
            try:
                self.learning.record_experience(
                    topic=f"resumen_consulta:{topic or 'general'}",
                    summary=f"Ciclo continuo '{mode}' completó {turns} turnos con {insights_n} hallazgos ({reason}).",
                    outcome="success",
                    lesson=f"Últimos aprendizajes sobre {topic}: " + " | ".join(self.insights_learned[-3:])[:200],
                    confidence=0.90,
                    category="procedimiento",
                )
            except Exception:
                pass

        self._publish("inquiry.stopped", {"reason": reason, "turns": turns, "insights": insights_n})
        return {
            "ok": True,
            "active": False,
            "should_continue": False,
            "stopped_reason": reason,
            "turns_completed": turns,
            "insights_count": insights_n,
            "voiceprint_restored": self._saved_voiceprint_enabled is None,
        }

    def process_external_reply(self, reply_text: str, *, source_label: str = "") -> dict[str, Any]:
        raw_reply = (reply_text or "").strip()
        if not raw_reply:
            return {"ok": False, "active": self.active, "should_continue": False, "error": "Respuesta vacía."}
        if self._is_cancelled():
            return self.stop_session("Cancelación de emergencia STOP activa")
        if self.is_stop_command(raw_reply):
            return self.stop_session("Detenido por instrucción verbal del usuario")

        with self._lock:
            if not self.active:
                return {"ok": False, "active": False, "should_continue": False, "error": "No hay ciclo de consulta activo."}

            insight = self._persist_insight(raw_reply, source_label or self.target_partner)
            self.insights_learned.append(insight)
            self.turn_count += 1

            reached_user_limit = self.max_turns > 0 and self.turn_count >= self.max_turns
            reached_safety_limit = self.turn_count >= self.MAX_SAFETY_TURNS
            if reached_user_limit or reached_safety_limit:
                reason = (
                    f"Límite configurado de {self.max_turns} turnos completado"
                    if reached_user_limit
                    else f"Tope de seguridad de {self.MAX_SAFETY_TURNS} turnos alcanzado"
                )
                stop_out = self.stop_session(reason)
                stop_out["learned_insight"] = insight
                stop_out["turn"] = self.turn_count
                return stop_out

            next_q = self._build_next_question(raw_reply)
            self.questions_asked.append(next_q)
            cur_turn = self.turn_count
            cur_max = self.max_turns

        self._publish(
            "inquiry.turn_completed",
            {"turn": cur_turn, "learned_insight": insight[:160], "next_question": next_q[:160]},
        )
        return {
            "ok": True,
            "active": True,
            "should_continue": True,
            "turn": cur_turn,
            "max_turns": cur_max,
            "target_partner": self.target_partner,
            "learned_insight": insight,
            "next_question": next_q,
        }

    def run_web_inquiry_loop(
        self,
        *,
        topic: str,
        max_rounds: int = 3,
        use_web: bool = True,
    ) -> dict[str, Any]:
        rounds = max(1, min(8, int(max_rounds)))
        start_res = self.start_session(topic=topic, mode="web_cloud", target_partner="Web/Cloud", max_turns=rounds)
        current_query = topic or start_res["first_question"]
        audits: list[dict[str, Any]] = []
        trace: list[dict[str, Any]] = []

        for r_idx in range(1, rounds + 1):
            if self._is_cancelled():
                self.stop_session("Cancelado durante bucle web/cloud")
                break
            cycle_res: dict[str, Any] = {}
            if self.autonomous_learner is not None:
                try:
                    cycle_res = self.autonomous_learner.learn_autonomously(
                        topic_hint=current_query,
                        max_topics=1,
                        use_web=use_web,
                    )
                except Exception as exc:
                    cycle_res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:140]}"}
            summary_txt = str(
                cycle_res.get("learned_summary_es")
                or cycle_res.get("chosen_topic")
                or f"Exploración iterativa #{r_idx} sobre {current_query}"
            )
            audit = self._verifier.audit_response(
                summary_txt,
                evidence_texts=[str(cycle_res)] if cycle_res else [],
            )
            audits.append({"round": r_idx, "confidence": audit.get("confidence"), "contradictions": audit.get("contradiction_count")})
            step_res = self.process_external_reply(summary_txt, source_label=f"WebHop-{r_idx}")
            trace.append({
                "round": r_idx,
                "query": current_query,
                "summary": summary_txt[:220],
                "audit_confidence": audit.get("confidence"),
                "next_question": step_res.get("next_question", ""),
            })
            if not step_res.get("should_continue"):
                break
            concepts = self._extract_focus_concepts(summary_txt)
            current_query = f"{topic} {' '.join(concepts[:2])}".strip() if concepts else str(step_res.get("next_question") or topic)

        if self.active:
            self.stop_session(f"Bucle web/cloud completado ({len(trace)} rondas)")

        return {
            "ok": True,
            "mode": "web_cloud",
            "topic": topic,
            "rounds_completed": len(trace),
            "trace": trace,
            "audits": audits,
            "insights_learned": list(self.insights_learned),
            "stopped_reason": self.stopped_reason,
        }

    @staticmethod
    def _extract_new_response_diff(before_text: str, after_text: str) -> str:
        """Extracts newly generated lines from screen OCR comparing before vs after submission."""
        before_lines = {ln.strip() for ln in (before_text or "").splitlines() if ln.strip()}
        new_lines = [ln.strip() for ln in (after_text or "").splitlines() if ln.strip() and ln.strip() not in before_lines]
        return "\n".join(new_lines).strip() if new_lines else (after_text or "").strip()

    def run_window_chat_loop(
        self,
        *,
        topic: str,
        target_window: str = "ChatGPT",
        max_turns: int = 0,
        wait_seconds: float = 4.0,
        dry_run: bool = False,
        response_provider: Any = None,
    ) -> dict[str, Any]:
        raw_turns = int(max_turns or 0)
        turns_limit = 0 if raw_turns <= 0 else min(50, raw_turns)
        effective_max = turns_limit if turns_limit > 0 else 50
        start_res = self.start_session(
            topic=topic,
            mode="window_chat",
            target_partner=target_window,
            max_turns=turns_limit,
            allow_external_voice=False,
        )
        question = str(start_res["first_question"])
        transcript: list[dict[str, Any]] = []
        focused_once = False

        for idx in range(1, effective_max + 1):
            if self._is_cancelled():
                self.stop_session("Cancelado por usuario en chat de ventana")
                break
            if self.is_stop_command(question):
                self.stop_session("Detenido por comando STOP")
                break

            if response_provider is not None:
                reply_txt = str(response_provider(idx, question) or "")
            elif dry_run:
                reply_txt = f"[dry_run turno {idx}] Respuesta simulada planificada de {target_window} sobre {topic}."
            else:
                if self.executor is None or self.capture_service is None:
                    self.stop_session("Faltan executor o capture_service para interactuar con ventana")
                    break
                from jarvis.core.contracts import OperatingMode

                if not focused_once:
                    try:
                        self.executor.execute_step(
                            task_id=f"inquiry_focus_{idx}",
                            step_id="s_focus",
                            correlation_id="inquiry",
                            tool_name="interact_with_screen",
                            arguments={
                                "action": "click",
                                "target_description": f"Cuadro de texto de entrada del chat en {target_window}",
                                "goal": f"Enfocar cuadro de texto en {target_window}",
                            },
                            mode=OperatingMode.OPERATOR,
                        )
                    except Exception:
                        pass
                    focused_once = True

                before_cap = self.capture_service.capture_screen(with_local_ocr=True)
                before_ocr = str(before_cap.get("ocr_text") or "").strip() if before_cap.get("ok") else ""

                type_res, _, _ = self.executor.execute_step(
                    task_id=f"inquiry_type_{idx}",
                    step_id=f"s_{idx}",
                    correlation_id="inquiry",
                    tool_name="type_instant_message",
                    arguments={"text": question, "press_enter": True},
                    mode=OperatingMode.OPERATOR,
                )
                if not type_res.ok:
                    self.stop_session(f"No se pudo escribir en ventana '{target_window}'")
                    break

                # Esperar respuesta completa detectando cambios y estabilización de OCR sin evadir logins/CAPTCHAs
                max_wait = max(8.0, min(40.0, float(wait_seconds) * 4.0))
                poll_start = time.monotonic()
                prev_poll_ocr = before_ocr
                settled_ocr = ""
                stable_hits = 0
                changed = False
                blocked_reason = ""

                while (time.monotonic() - poll_start) < max_wait and not self._is_cancelled():
                    step_sleep = 0.0
                    while step_sleep < 1.5 and not self._is_cancelled():
                        time.sleep(0.25)
                        step_sleep += 0.25
                    if self._is_cancelled():
                        break
                    cap = self.capture_service.capture_screen(with_local_ocr=True)
                    if not cap.get("ok") or cap.get("blocked"):
                        blocked_reason = str(cap.get("reason") or "Captura de pantalla bloqueada o desactivada")
                        break
                    cur_ocr = str(cap.get("ocr_text") or "").strip()
                    if _CAPTCHA_OR_LOGIN_RE.search(cur_ocr):
                        blocked_reason = "Se detectó pantalla de login/CAPTCHA en la ventana; detenido sin evadirlo."
                        break
                    if cur_ocr and cur_ocr != before_ocr:
                        changed = True
                        if cur_ocr == prev_poll_ocr:
                            stable_hits += 1
                            if stable_hits >= 2:
                                settled_ocr = cur_ocr
                                break
                        else:
                            stable_hits = 0
                    prev_poll_ocr = cur_ocr
                    if not settled_ocr and changed:
                        settled_ocr = cur_ocr

                if self._is_cancelled():
                    self.stop_session("Cancelado durante espera de respuesta")
                    break
                if blocked_reason:
                    self.stop_session(blocked_reason)
                    break
                if not changed or not settled_ocr:
                    self.stop_session("La ventana no mostró respuesta nueva tras esperar.")
                    break

                diff_text = self._extract_new_response_diff(before_ocr, settled_ocr)
                san = self.capture_service.sanitize_ocr_or_screen_text(target_window, diff_text)
                reply_txt = str(san.get("wrapped") or diff_text)

            step_res = self.process_external_reply(reply_txt, source_label=target_window)
            transcript.append({
                "turn": idx,
                "question": question,
                "reply_excerpt": reply_txt[:240],
                "learned_insight": step_res.get("learned_insight", ""),
            })
            if not step_res.get("should_continue"):
                break
            question = str(step_res.get("next_question") or "")

        if self.active:
            self.stop_session("Ciclo en ventana completado")

        return {
            "ok": True,
            "mode": "window_chat",
            "target_window": target_window,
            "topic": topic,
            "turns_completed": len(transcript),
            "transcript": transcript,
            "insights_learned": list(self.insights_learned),
            "stopped_reason": self.stopped_reason,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "active": self.active,
                "mode": self.mode,
                "topic": self.topic,
                "target_partner": self.target_partner,
                "max_turns": self.max_turns,
                "turn_count": self.turn_count,
                "questions_asked": list(self.questions_asked[-10:]),
                "insights_count": len(self.insights_learned),
                "last_insight": self.insights_learned[-1] if self.insights_learned else "",
                "voiceprint_temporarily_relaxed": bool(self._saved_voiceprint_enabled),
                "pending_proposal": dict(self.pending_proposal) if self.pending_proposal else None,
                "stopped_reason": self.stopped_reason,
            }


def register_autonomous_inquiry_tool(
    registry: InMemoryToolRegistry,
    *,
    engine: AutonomousInquiryEngine,
) -> AutonomousInquiryEngine:
    def inquiry_tool(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            return engine.status()
        if action == "propose":
            return engine.propose_research_topic(
                topic_hint=str(args.get("topic") or ""),
                mode=str(args.get("mode") or "voice_dialogue"),
                target_partner=str(args.get("target_partner") or "ChatGPT"),
                max_topics=int(args.get("max_turns") or 2) if int(args.get("max_turns") or 0) in (1, 2, 3) else 2,
            )
        if action == "reject":
            return engine.reject_proposal(reason=str(args.get("reason") or args.get("reply_text") or "Rechazado por el usuario"))
        if action == "approve":
            return engine.approve_proposal(
                topic_override=str(args.get("topic") or ""),
                mode=str(args.get("mode") or ""),
                max_turns=int(args.get("max_turns") or 0),
                max_rounds=int(args.get("max_rounds") or 3),
                wait_seconds=float(args.get("wait_seconds") or 4.0),
                use_web=bool(args.get("use_web", True)),
                dry_run=bool(args.get("dry_run", False)),
            )
        if action == "stop":
            return engine.stop_session(str(args.get("reason") or "Detenido por solicitud"))
        if action == "start":
            mode_norm = str(args.get("mode") or "voice_dialogue").strip().lower()
            if mode_norm == "window_chat":
                return engine.run_window_chat_loop(
                    topic=str(args.get("topic") or "aprendizaje con chat externo"),
                    target_window=str(args.get("target_window") or args.get("target_partner") or "ChatGPT"),
                    max_turns=int(args.get("max_turns") if args.get("max_turns") is not None else 0),
                    wait_seconds=float(args.get("wait_seconds") or 4.0),
                    dry_run=bool(args.get("dry_run", False)),
                )
            if mode_norm == "web_cloud":
                return engine.run_web_inquiry_loop(
                    topic=str(args.get("topic") or "sistemas inteligentes"),
                    max_rounds=int(args.get("max_rounds") or 3),
                    use_web=bool(args.get("use_web", True)),
                )
            return engine.start_session(
                topic=str(args.get("topic") or "aprendizaje continuo"),
                mode=mode_norm,
                target_partner=str(args.get("target_partner") or "ChatGPT"),
                max_turns=int(args.get("max_turns") or 0),
                allow_external_voice=bool(args.get("allow_external_voice", True)),
            )
        if action == "step":
            return engine.process_external_reply(
                str(args.get("reply_text") or ""),
                source_label=str(args.get("target_partner") or ""),
            )
        if action == "run_web_loop":
            return engine.run_web_inquiry_loop(
                topic=str(args.get("topic") or "sistemas inteligentes"),
                max_rounds=int(args.get("max_rounds") or 3),
                use_web=bool(args.get("use_web", True)),
            )
        if action == "run_window_loop":
            return engine.run_window_chat_loop(
                topic=str(args.get("topic") or "aprendizaje con chat externo"),
                target_window=str(args.get("target_window") or args.get("target_partner") or "ChatGPT"),
                max_turns=int(args.get("max_turns") if args.get("max_turns") is not None else 0),
                wait_seconds=float(args.get("wait_seconds") or 4.0),
                dry_run=bool(args.get("dry_run", False)),
            )
        return {"ok": False, "error": f"Acción de consulta autónoma no soportada: '{action}'"}

    def verify_inquiry(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="autonomous_inquiry_verified",
            evidence={"active": (out or {}).get("active"), "turn": (out or {}).get("turn", (out or {}).get("turns_completed", (out or {}).get("rounds_completed")))}
            if isinstance(out, dict)
            else {},
        )

    registry.register(
        ToolSpec(
            name="autonomous_inquiry_loop",
            description=(
                "Propone primero un tema de investigación (`propose`) esperando aprobación (`approve`) o rechazo (`reject`), "
                "o inicia/detiene un bucle autónomo multi-turno con chat de voz (voice_dialogue), ventana de Windows "
                "(run_window_loop) o web/nube (run_web_loop)."
            ),
            risk_level=RiskLevel.R1,
            verification_strategy="autonomous_inquiry_verified",
            parameters_schema={
                "action": "string",
                "mode": "string",
                "topic": "string",
                "target_partner": "string",
                "target_window": "string",
                "max_turns": "integer",
                "max_rounds": "integer",
                "wait_seconds": "number",
                "dry_run": "boolean",
                "reply_text": "string",
            },
        ),
        inquiry_tool,
        verify_inquiry,
    )
    return engine
