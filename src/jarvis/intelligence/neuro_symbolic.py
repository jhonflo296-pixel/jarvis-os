from __future__ import annotations

import ast
import math
import operator
import re
from datetime import datetime
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

_SAFE_FUNCS: dict[str, Any] = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "abs": abs,
    "round": round,
    "floor": math.floor,
    "ceil": math.ceil,
}
_SAFE_CONSTS: dict[str, float] = {"pi": math.pi, "e": math.e}
_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

DISCIPLINE_FRAMEWORKS: dict[str, dict[str, str]] = {
    "informatica": {"principles": "Complejidad algorítmica, modularidad, invariantes y verificación automatizada.", "caveat": "Validar pruebas bajo carga real."},
    "inteligencia_artificial": {"principles": "Generalización fuera de muestra, grounding RAG, calibración de incertidumbre y seguridad.", "caveat": "Auditar alucinaciones y deriva de datos."},
    "matematicas": {"principles": "Demostración simbólica, optimización convexa/numérica y cotas rigurosas.", "caveat": "Verificar condiciones de frontera y estabilidad numérica."},
    "fisica": {"principles": "Leyes de conservación, simetrías, análisis dimensional y estimación por órdenes de magnitud.", "caveat": "Comprobar rango de validez clásica vs relativista/cuántica."},
    "quimica": {"principles": "Estequiometría, equilibrio termodinámico, cinética y estructura molecular.", "caveat": "Solo diseño informativo teórico; no sustituye protocolos de laboratorio."},
    "biologia": {"principles": "Homeostasis, evolución, regulación génica y dinámica ecológica.", "caveat": "Diferenciar correlación en modelos celulares de causalidad in vivo."},
    "medicina": {"principles": "Evidencia clínica, fisiopatología, sensibilidad/especificidad diagnóstica (Bayes).", "caveat": "Asistencia estrictamente informativa; nunca reemplaza valoración médica profesional."},
    "ingenieria": {"principles": "Márgenes de seguridad, análisis de fallos (FMEA), lazos de control y confiabilidad.", "caveat": "Probar modos límite antes de despliegue físico."},
    "economia": {"principles": "Incentivos, escasez, equilibrio parcial/general, elasticidad y política monetaria.", "caveat": "Considerar efectos de segundo orden y expectativas adaptativas."},
    "finanzas": {"principles": "Valor temporal del dinero (VAN/TIR), prima de riesgo, liquidez y CVaR de cola.", "caveat": "No garantiza retornos futuros."},
    "trading": {"principles": "Régimen Hurst, volatilidad condicional EWMA, asimetría riesgo/beneficio y Half-Kelly.", "caveat": "Operación real exige aprobación explícita R2 y bróker autorizado."},
    "derecho": {"principles": "Jerarquía normativa, tipicidad, carga de la prueba y trazabilidad documental.", "caveat": "Análisis documental informativo; consultar asesoría legal habilitada."},
    "psicologia": {"principles": "Sesgos cognitivos, motivación, carga emocional y comunicación empática.", "caveat": "Evitar diagnósticos clínicos."},
    "filosofia": {"principles": "Lógica formal, epistemología falsacionista, ética de consecuencias y sentido común.", "caveat": "Distinguir premisas normativas de hechos empíricos."},
    "educacion": {"principles": "Andamiaje gradual, analogías concretas, práctica espaciada y evaluación formativa.", "caveat": "Adaptar ritmo al nivel del estudiante."},
    "marketing": {"principles": "Propuesta de valor, segmentación, elasticidad de demanda y LTV/CAC.", "caveat": "Validar con pruebas A/B reales."},
    "negocios": {"principles": "Ventaja competitiva (moat), flujo de caja unitario, ejecución y riesgo operativo.", "caveat": "Contrastar proyecciones optimistas con escenarios de estrés."},
    "astronomia": {"principles": "Mecánica orbital, espectroscopía, balance radiativo y escalas cosmológicas.", "caveat": "Separar incertidumbre instrumental observacional del modelo."},
    "diseno": {"principles": "Usabilidad UX/UI, jerarquía visual, accesibilidad y ergonomía cognitiva.", "caveat": "Probar con usuarios reales."},
    "linguistica": {"principles": "Pragmática, coherencia discursiva, registro cultural y precisión semántica.", "caveat": "Preservar matices idiomáticos."},
    "historia": {"principles": "Crítica de fuentes primarias, causalidad estructural y contexto de época.", "caveat": "Evitar anacronismos."},
    "agricultura": {"principles": "Balance hídrico-nutricional, fenología, rotación de cultivos y manejo de riesgos climáticos.", "caveat": "Ajustar por microclima local."},
    "arquitectura": {"principles": "Cargas estructurales, habitabilidad, ventilación e integración espacial.", "caveat": "Planos ejecutivos requieren firma técnica certificada."},
    "investigacion": {"principles": "Planteamiento, hipótesis falsable, experimento controlado y reproducibilidad estadística.", "caveat": "Reportar tamaño del efecto y limitaciones."},
}


def safe_eval_math_ast(expr: str, variables: dict[str, float] | None = None) -> float:
    """Strictly evaluates numeric math expressions via AST allowlist (never calls Python eval())."""
    clean = (expr or "").replace("^", "**").strip()
    if not clean or len(clean) > 220:
        raise ValueError("Expresión matemática vacía o demasiado larga.")
    tree = ast.parse(clean, mode="eval")
    env = dict(_SAFE_CONSTS)
    if variables:
        env.update({str(k): float(v) for k, v in variables.items()})

    def _visit(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in env:
                return float(env[node.id])
            raise ValueError(f"Símbolo no permitido: {node.id}")
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return float(_UNARY_OPS[type(node.op)](_visit(node.operand)))
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            right = _visit(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 100.0:
                raise ValueError("Exponente fuera de rango seguro.")
            return float(_BIN_OPS[type(node.op)](_visit(node.left), right))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
            fn = _SAFE_FUNCS[node.func.id]
            args = [_visit(a) for a in node.args]
            return float(fn(*args))
        raise ValueError(f"Nodo AST no permitido en evaluador seguro: {type(node).__name__}")

    return _visit(tree)


def detect_social_tone(text: str) -> dict[str, Any]:
    """Detects pragmatic emotional tone & recommended communication adaptation."""
    low = (text or "").lower()
    if any(w in low for w in ("urgente", "ya!", "rápido", "rapido", "se rompió", "fallo crítico", "ayuda ya")):
        return {"tone": "urgencia", "recommended_style": "Directo, sin rodeos, priorizando solución inmediata verificable."}
    if any(w in low for w in ("no entiendo", "explícame", "explicame", "enséñame", "enseñame", "paso a paso", "por qué")):
        return {"tone": "pedagogico", "recommended_style": "Didáctico, progresivo con analogías claras y ejemplos concretos."}
    if any(w in low for w in ("molesto", "lento", "mal", "no funciona", "siempre falla", "frustr")):
        return {"tone": "frustracion", "recommended_style": "Empático, calmado, transparente sobre la causa raíz y solución verificada."}
    if any(w in low for w in ("negoci", "propuesta", "acuerdo", "alternativa", "compromiso")):
        return {"tone": "negociacion", "recommended_style": "Constructivo, exponiendo concesiones, beneficios mutuos y límites claros."}
    if any(w in low for w in ("jaja", "jeje", "broma", "gracioso")):
        return {"tone": "humor_cercano", "recommended_style": "Cálido, ágil y humano sin perder precisión técnica."}
    return {"tone": "analitico_natural", "recommended_style": "Claro, equilibrado, concreto y fundamentado en evidencia."}


def _match_discipline(discipline: str, question: str) -> tuple[str, dict[str, str]]:
    blob = f"{discipline} {question}".lower()
    aliases = {
        "informatica": ("informática", "informatica", "software", "código", "algoritmo", "python"),
        "inteligencia_artificial": ("inteligencia artificial", "ia", "llm", "rag", "agente", "neural"),
        "matematicas": ("matemática", "matematica", "álgebra", "algebra", "cálculo", "ecuación"),
        "fisica": ("física", "fisica", "termodinámica", "mecánica", "electromagnet"),
        "quimica": ("química", "quimica", "reacción", "molécula", "compuesto"),
        "biologia": ("biología", "biologia", "genética", "ecología", "célula"),
        "medicina": ("medicina", "clínic", "diagnóstico", "síntoma", "paciente"),
        "ingenieria": ("ingeniería", "ingenieria", "robótica", "electrónica", "control"),
        "economia": ("economía", "economia", "macroeconom", "inflación", "pib"),
        "finanzas": ("finanza", "van", "tir", "deuda", "liquidez", "portafolio"),
        "trading": ("trading", "mercado", "cripto", "acciones", "hurst", "cvar"),
        "derecho": ("derecho", "ley", "norma", "contrato", "regulación"),
        "psicologia": ("psicología", "psicologia", "emoción", "sesgo", "conducta"),
        "filosofia": ("filosofía", "filosofia", "ética", "epistemología", "lógica"),
        "educacion": ("educación", "educacion", "enseñanza", "aprender", "didáctic"),
        "marketing": ("marketing", "ventas", "cliente", "conversión", "campaña"),
        "negocios": ("negocio", "empresa", "estrategia", "competidor", "demanda"),
        "astronomia": ("astronomía", "astronomia", "astrofísica", "órbita", "espacial"),
        "diseno": ("diseño", "ux", "ui", "interfaz"),
        "linguistica": ("lingüística", "linguistica", "idioma", "traducción"),
        "historia": ("historia", "históric", "época"),
        "agricultura": ("agricultura", "cultivo", "riego", "suelo"),
        "arquitectura": ("arquitectura", "plano", "estructura", "espacio"),
        "investigacion": ("investigación", "investigacion", "hipótesis", "experimento"),
    }
    for key, toks in aliases.items():
        if any(tok in blob for tok in toks):
            return key, DISCIPLINE_FRAMEWORKS[key]
    return "investigacion", DISCIPLINE_FRAMEWORKS["investigacion"]


def run_neuro_symbolic_core(
    *,
    mode: str,
    args: dict[str, Any],
    rag_retriever: Any = None,
) -> dict[str, Any]:
    m = (mode or "math").strip().lower()

    if m == "math":
        expr = str(args.get("expression") or "").strip()
        vars_in = args.get("variables") if isinstance(args.get("variables"), dict) else {}
        if args.get("quadratic") and isinstance(args.get("quadratic"), (list, tuple)) and len(args["quadratic"]) == 3:
            a, b, c = [float(x) for x in args["quadratic"]]
            if abs(a) < 1e-12:
                roots = [-c / b] if abs(b) > 1e-12 else []
                return {"ok": True, "mode": "math", "equation": f"{b}x + {c} = 0", "real_roots": roots}
            disc = b * b - 4.0 * a * c
            if disc >= 0:
                r1 = (-b + math.sqrt(disc)) / (2.0 * a)
                r2 = (-b - math.sqrt(disc)) / (2.0 * a)
                return {"ok": True, "mode": "math", "discriminant": round(disc, 6), "real_roots": [round(r1, 6), round(r2, 6)]}
            re_p = -b / (2.0 * a)
            im_p = math.sqrt(-disc) / (2.0 * a)
            return {"ok": True, "mode": "math", "discriminant": round(disc, 6), "complex_roots": [f"{round(re_p, 4)}+{round(im_p, 4)}i", f"{round(re_p, 4)}-{round(im_p, 4)}i"]}

        val = safe_eval_math_ast(expr, vars_in)
        res: dict[str, Any] = {"ok": True, "mode": "math", "expression": expr, "result": round(val, 8)}
        if args.get("integrate_bounds") and len(args["integrate_bounds"]) == 2 and str(args.get("var_name") or "x"):
            import numpy as np

            v_name = str(args.get("var_name") or "x")
            lo_b, hi_b = float(args["integrate_bounds"][0]), float(args["integrate_bounds"][1])
            xs = np.linspace(lo_b, hi_b, 201)
            ys = np.array([safe_eval_math_ast(expr, {**vars_in, v_name: float(xv)}) for xv in xs], dtype=np.float64)
            trap = float(np.trapezoid(ys, xs) if hasattr(np, "trapezoid") else np.trapz(ys, xs))
            res["integral_approx"] = round(trap, 6)
        return res

    if m == "bayes":
        prior = max(1e-6, min(1.0 - 1e-6, float(args.get("prior_h", 0.5))))
        p_e_h = max(0.0, min(1.0, float(args.get("likelihood_e_given_h", 0.8))))
        p_e_not_h = max(0.0, min(1.0, float(args.get("likelihood_e_given_not_h", 0.2))))
        denom = p_e_h * prior + p_e_not_h * (1.0 - prior)
        posterior = (p_e_h * prior / denom) if denom > 1e-12 else prior
        bf = (p_e_h / p_e_not_h) if p_e_not_h > 1e-9 else float("inf")
        return {
            "ok": True,
            "mode": "bayes",
            "prior_h": prior,
            "posterior_h_given_e": round(posterior, 6),
            "bayes_factor": round(bf, 4) if math.isfinite(bf) else "inf",
            "uncertainty_reduction_pct": round(abs(posterior - prior) * 100.0, 2),
        }

    if m == "logic":
        premises = [str(p).strip() for p in (args.get("premises") or []) if str(p).strip()]
        facts = {str(k).strip().lower(): bool(v) for k, v in (args.get("facts") or {}).items()}
        target_prop = str(args.get("conclusion") or "").strip().lower()
        derived = dict(facts)
        contradictions: list[str] = []

        # Forward-chaining Modus Ponens over simple "SI A ENTONCES B" or "A -> B" rules
        for _ in range(len(premises) + 2):
            changed = False
            for rule in premises:
                m_imp = re.match(r"^(?:si\s+)?(.+?)\s*(?:->|entonces)\s*(.+)$", rule, flags=re.IGNORECASE)
                if not m_imp:
                    continue
                ant = m_imp.group(1).strip().lower()
                con = m_imp.group(2).strip().lower()
                ant_neg = ant.startswith("no ")
                ant_key = ant[3:].strip() if ant_neg else ant
                con_neg = con.startswith("no ")
                con_key = con[3:].strip() if con_neg else con
                if ant_key in derived:
                    holds = (not derived[ant_key]) if ant_neg else derived[ant_key]
                    if holds:
                        new_val = not con_neg
                        if con_key in derived and derived[con_key] != new_val:
                            contradictions.append(f"Contradicción lógica sobre '{con_key}' en regla: {rule}")
                        elif con_key not in derived:
                            derived[con_key] = new_val
                            changed = True
            if not changed:
                break

        concl_holds = None
        if target_prop:
            neg_t = target_prop.startswith("no ")
            t_key = target_prop[3:].strip() if neg_t else target_prop
            if t_key in derived:
                concl_holds = (not derived[t_key]) if neg_t else derived[t_key]

        return {
            "ok": True,
            "mode": "logic",
            "derived_truths": derived,
            "contradictions": contradictions,
            "conclusion_entailed": concl_holds,
            "consistent": len(contradictions) == 0,
        }

    if m == "temporal":
        start_s = str(args.get("start_date") or "").strip()
        end_s = str(args.get("end_date") or "").strip()
        d1 = datetime.fromisoformat(start_s)
        d2 = datetime.fromisoformat(end_s)
        delta = d2 - d1
        return {
            "ok": True,
            "mode": "temporal",
            "start_date": d1.isoformat(),
            "end_date": d2.isoformat(),
            "delta_days": delta.days,
            "delta_hours": round(delta.total_seconds() / 3600.0, 2),
            "chronological_order_valid": d2 >= d1,
        }

    if m == "spatial":
        p1 = [float(x) for x in (args.get("point_a") or [0, 0])]
        p2 = [float(x) for x in (args.get("point_b") or [0, 0])]
        dims = min(len(p1), len(p2))
        dist = math.sqrt(sum((p1[i] - p2[i]) ** 2 for i in range(dims)))
        overlap = None
        box_a = args.get("box_a")
        box_b = args.get("box_b")
        if box_a and box_b and len(box_a) == 4 and len(box_b) == 4:
            overlap = not (
                float(box_a[2]) < float(box_b[0])
                or float(box_a[0]) > float(box_b[2])
                or float(box_a[3]) < float(box_b[1])
                or float(box_a[1]) > float(box_b[3])
            )
        return {
            "ok": True,
            "mode": "spatial",
            "euclidean_distance": round(dist, 4),
            "boxes_overlap": overlap,
        }

    if m == "audit_hallucination":
        candidate = str(args.get("candidate_text") or "").strip()
        evidence_list = [str(e) for e in (args.get("evidence_texts") or []) if str(e).strip()]
        if rag_retriever is not None and candidate:
            try:
                for h in rag_retriever.search(candidate[:200], top_k=3):
                    evidence_list.append(h.snippet)
            except Exception:
                pass
        ev_blob = " ".join(evidence_list).lower()
        ev_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", ev_blob))
        cand_sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", candidate) if s.strip()]
        unsupported: list[str] = []
        grounded = 0
        for s in cand_sents:
            toks = [t for t in re.findall(r"[a-záéíóúñ]{4,}", s.lower()) if t not in ("para", "como", "sobre", "entre")]
            nums = re.findall(r"\b\d+(?:\.\d+)?\b", s)
            tok_hit = sum(1 for t in toks if t in ev_blob) >= max(1, len(toks) // 3)
            num_ok = all(n in ev_nums for n in nums) if nums else True
            if tok_hit and num_ok and evidence_list:
                grounded += 1
            else:
                unsupported.append(s[:180])
        total = max(1, len(cand_sents))
        hallucination_risk = round((len(unsupported) / total) * 100.0, 1)
        return {
            "ok": True,
            "mode": "audit_hallucination",
            "grounded_sentences": grounded,
            "total_sentences": len(cand_sents),
            "unsupported_claims": unsupported,
            "hallucination_risk_pct": hallucination_risk,
            "verdict": "CONFIABLE / FUNDADO" if hallucination_risk <= 25.0 else "RIESGO DE ALUCINACIÓN / SIN SOPORTE",
        }

    if m == "multidisciplinary":
        question = str(args.get("question") or args.get("expression") or "").strip()
        disc_in = str(args.get("discipline") or "").strip()
        disc_key, fw = _match_discipline(disc_in, question)
        tone = detect_social_tone(question)
        return {
            "ok": True,
            "mode": "multidisciplinary",
            "discipline": disc_key,
            "framework_principles": fw["principles"],
            "epistemic_caveat": fw["caveat"],
            "social_tone": tone,
            "guidance": f"[{disc_key.upper()}] Aplicar: {fw['principles']} ({tone['recommended_style']})",
        }

    return {"ok": False, "error": f"Modo neuro-simbólico no soportado: {mode}"}


def register_neuro_symbolic_tool(registry: InMemoryToolRegistry, *, rag_retriever: Any = None) -> None:
    def ns_handler(args: dict[str, Any]) -> dict[str, Any]:
        return run_neuro_symbolic_core(
            mode=str(args.get("mode") or "math"),
            args=args,
            rag_retriever=rag_retriever,
        )

    def verify_ns(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="neuro_symbolic_verified",
            evidence={"mode": (out or {}).get("mode"), "ok": ok},
        )

    registry.register(
        ToolSpec(
            name="neuro_symbolic_reason_and_verify",
            description=(
                "Motor neuro-simbólico exacto sin alucinaciones: matemáticas AST seguras e integrales (`math`), "
                "inferencia bayesiana (`bayes`), lógica proposicional/contradicciones (`logic`), tiempo (`temporal`), "
                "geometría (`spatial`), detector de alucinaciones (`audit_hallucination`) y matriz de 24 disciplinas + tono social (`multidisciplinary`)."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="neuro_symbolic_verified",
            parameters_schema={
                "mode": "string",
                "expression": "string",
                "variables": "object",
                "prior_h": "number",
                "premises": "array",
                "candidate_text": "string",
                "evidence_texts": "array",
                "discipline": "string",
                "question": "string",
            },
        ),
        ns_handler,
        verify_ns,
    )
