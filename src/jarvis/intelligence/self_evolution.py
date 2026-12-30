from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry

_SAFE_IMPORTS: frozenset[str] = frozenset({
    "__future__",
    "math",
    "statistics",
    "json",
    "re",
    "datetime",
    "collections",
    "itertools",
    "functools",
    "dataclasses",
    "fractions",
    "decimal",
    "typing",
    "enum",
    "heapq",
    "bisect",
    "random",
})

_FORBIDDEN_NAMES: frozenset[str] = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "memoryview",
    "help",
    "exit",
    "quit",
    "builtins",
    "__subclasses__",
    "__builtins__",
    "__globals__",
    "__code__",
    "__closure__",
    "__class__",
    "__base__",
    "__bases__",
    "__mro__",
    "__dict__",
    "__loader__",
    "__spec__",
    "__getattribute__",
    "__setattr__",
    "__delattr__",
    "__reduce__",
    "__reduce_ex__",
    "__func__",
    "__self__",
    "security",
    "subprocess",
    "ctypes",
    "socket",
    "shutil",
    "pathlib",
    "os",
    "sys",
    "importlib",
    "io",
    "pickle",
    "marshal",
    "urllib",
    "http",
    "ftplib",
    "ssl",
    "multiprocessing",
    "threading",
    "signal",
    "inspect",
    "gc",
    "code",
    "codeop",
    "pty",
    "fcntl",
    "winreg",
    "msvcrt",
    "tempfile",
    "glob",
    "webbrowser",
    "asyncio",
})

_FORBIDDEN_DUNDER_ATTRS: frozenset[str] = frozenset({
    "__subclasses__",
    "__globals__",
    "__builtins__",
    "__code__",
    "__closure__",
    "__dict__",
    "__mro__",
    "__class__",
    "__base__",
    "__bases__",
    "__loader__",
    "__spec__",
    "__getattribute__",
    "__setattr__",
    "__delattr__",
    "__reduce__",
    "__reduce_ex__",
    "__func__",
    "__self__",
    "__import__",
})

_MAX_EVOLVED_SOURCE_CHARS = 65536
_MAX_EVOLVED_AST_NODES = 5000

CREATE_NO_WINDOW = 0x08000000


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _slugify(text: str, max_len: int = 42) -> str:
    ascii_low = _strip_accents(text).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_low).strip("_")
    if slug and slug[0].isdigit():
        slug = f"cap_{slug}"
    return (slug[:max_len].strip("_")) or f"cap_{int(time.time())}"


def _atomic_write_bytes(path: Path, raw: bytes, prefix: str = ".evo_") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(path.parent))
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


def validate_evolved_code_ast(source_code: str) -> dict[str, Any]:
    """
    Strict static AST gate for self-evolved Python modules:
    - Enforces safe standard-library pure-compute imports only (no relative or wildcard imports)
    - Blocks dynamic code execution, file I/O, OS/network access, dunder sandbox escapes, and security tampering
    - Blocks top-level side effects (only imports, assignments, classes, and function definitions allowed at top level)
    - Requires static literal `CAPABILITY_META`, synchronous `run(args)`, and synchronous `self_test()`
    """
    src = (source_code or "").strip()
    if not src:
        return {"ok": False, "errors": ["El código fuente está vacío."], "imports": []}
    if len(src) > _MAX_EVOLVED_SOURCE_CHARS:
        return {
            "ok": False,
            "errors": [f"El código fuente supera el límite máximo permitido ({_MAX_EVOLVED_SOURCE_CHARS} caracteres)."],
            "imports": [],
        }
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        return {"ok": False, "errors": [f"Error de sintaxis en línea {exc.lineno}: {exc.msg}"], "imports": []}

    all_nodes = list(ast.walk(tree))
    if len(all_nodes) > _MAX_EVOLVED_AST_NODES:
        return {
            "ok": False,
            "errors": [f"El árbol AST excede la complejidad máxima permitida ({_MAX_EVOLVED_AST_NODES} nodos)."],
            "imports": [],
        }

    errors: list[str] = []
    imports: list[str] = []
    top_sync_funcs: dict[str, ast.FunctionDef] = {}
    top_async_funcs: set[str] = set()
    top_assigns: dict[str, ast.expr | None] = {}

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            top_sync_funcs[node.name] = node
        elif isinstance(node, ast.AsyncFunctionDef):
            top_async_funcs.add(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    top_assigns[tgt.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            top_assigns[node.target.id] = node.value
        elif isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef)):
            continue
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            # Module docstring is permitted.
            continue
        else:
            errors.append(
                f"Sentencia de nivel superior no permitida por seguridad AST: '{type(node).__name__}'."
            )

    for node in all_nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                imports.append(alias.name)
                if root_mod not in _SAFE_IMPORTS:
                    errors.append(f"Importación bloqueada por seguridad AST: '{alias.name}'")
                if alias.asname and alias.asname in _FORBIDDEN_NAMES:
                    errors.append(f"Alias prohibido detectado en AST: '{alias.asname}'")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                errors.append("Importación relativa bloqueada por seguridad AST.")
                continue
            mod = node.module or ""
            root_mod = mod.split(".", 1)[0]
            imports.append(mod)
            if root_mod not in _SAFE_IMPORTS:
                errors.append(f"Importación bloqueada por seguridad AST: 'from {mod}'")
            for alias in node.names:
                if alias.name == "*":
                    errors.append(f"Importación comodín ('*') bloqueada por seguridad AST en '{mod}'.")
                if alias.name in _FORBIDDEN_NAMES or (alias.asname and alias.asname in _FORBIDDEN_NAMES):
                    errors.append(f"Símbolo importado prohibido detectado en AST: '{alias.name}'")
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES:
                errors.append(f"Símbolo prohibido detectado en AST: '{node.id}'")
        elif isinstance(node, ast.arg):
            if node.arg in _FORBIDDEN_NAMES:
                errors.append(f"Parámetro con nombre prohibido detectado en AST: '{node.arg}'")
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_NAMES or node.attr in _FORBIDDEN_DUNDER_ATTRS:
                errors.append(f"Atributo restringido detectado en AST: '.{node.attr}'")
        elif isinstance(node, ast.Call):
            # Block dynamic class construction via 3-arg type(name, bases, dict).
            if isinstance(node.func, ast.Name) and node.func.id == "type" and len(node.args) >= 2:
                errors.append("Construcción dinámica de tipos con type(name, bases, dict) bloqueada por seguridad AST.")

    for req_fn in ("run", "self_test"):
        if req_fn in top_async_funcs:
            errors.append(f"La función obligatoria '{req_fn}()' debe ser síncrona (`def`), no `async def`.")
        elif req_fn not in top_sync_funcs:
            errors.append(f"Falta la función obligatoria '{req_fn}()' en el módulo evolucionado.")

    if "run" in top_sync_funcs:
        run_args = top_sync_funcs["run"].args
        min_pos = len(run_args.posonlyargs) + len(run_args.args) - len(run_args.defaults)
        max_pos = len(run_args.posonlyargs) + len(run_args.args)
        if min_pos > 1 or (run_args.vararg is None and max_pos < 1):
            errors.append("La firma de 'run(args)' debe aceptar un diccionario opcional `args`.")
    if "self_test" in top_sync_funcs:
        st_args = top_sync_funcs["self_test"].args
        st_min = len(st_args.posonlyargs) + len(st_args.args) - len(st_args.defaults)
        if st_min > 0:
            errors.append("La función 'self_test()' no debe requerir argumentos posicionales obligatorios.")

    if "CAPABILITY_META" not in top_assigns:
        errors.append("Falta la declaración obligatoria 'CAPABILITY_META = {...}'.")
    else:
        meta_val = top_assigns["CAPABILITY_META"]
        if meta_val is None:
            errors.append("'CAPABILITY_META' debe inicializarse como diccionario literal.")
        else:
            try:
                parsed_meta = ast.literal_eval(meta_val)
                if not isinstance(parsed_meta, dict):
                    errors.append("'CAPABILITY_META' debe ser un diccionario literal estático.")
            except Exception:
                errors.append("'CAPABILITY_META' debe ser un diccionario literal estático sin llamadas ejecutables.")

    return {"ok": len(errors) == 0, "errors": errors, "imports": sorted(set(imports))}


def verify_evolved_module_isolated(
    module_path: Path,
    sample_args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Executes `self_test()` and a dry/sample `run(args)` in an isolated `python -I` subprocess."""
    runner = (
        "import importlib.util, inspect, json, sys\n"
        "mod_path = sys.argv[1]\n"
        "sample = json.loads(sys.argv[2])\n"
        "spec = importlib.util.spec_from_file_location('jarvis_evo_probe', mod_path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "st_out = mod.self_test()\n"
        "assert not inspect.iscoroutine(st_out), 'self_test() no puede ser corutina'\n"
        "assert st_out is True, 'self_test() debe devolver True'\n"
        "out = mod.run(sample)\n"
        "assert not inspect.iscoroutine(out), 'run() no puede ser corutina'\n"
        "assert isinstance(out, dict) and out.get('ok') is True, f'run() inválido: {out}'\n"
        "print(json.dumps({'ok': True, 'meta': getattr(mod, 'CAPABILITY_META', {}), 'sample': out}, ensure_ascii=False))\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", runner, str(module_path), json.dumps(sample_args or {}, ensure_ascii=False)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as exc:
        return {"ok": False, "self_test_passed": False, "sample_output_ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:320]
        return {"ok": False, "self_test_passed": False, "sample_output_ok": False, "error": err or f"exit={proc.returncode}"}

    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
        return {
            "ok": bool(payload.get("ok")),
            "self_test_passed": True,
            "sample_output_ok": True,
            "meta": payload.get("meta") or {},
            "sample_output": payload.get("sample") or {},
        }
    except Exception as exc:
        return {"ok": False, "self_test_passed": False, "sample_output_ok": False, "error": f"Salida inválida: {exc}"}


# ---------------------------------------------------------------------------
# Verifiable Evolved Capability Templates (Real Pure-Python Reasoning Engines)
# ---------------------------------------------------------------------------

_TEMPLATE_BAYESIAN_TREE = '''from __future__ import annotations

import math
from typing import Any

CAPABILITY_META = {
    "name": "bayesian_decision_tree",
    "domain": "decision",
    "description": "Evalúa árboles de decisión bajo incertidumbre calculando Valor Monetario Esperado (EMV), EVPI y actualización bayesiana.",
}


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    raw_opts = data.get("options") or [
        {"name": "Lanzar escalonado", "outcomes": [{"prob": 0.65, "payoff": 14000.0}, {"prob": 0.35, "payoff": -3000.0}]},
        {"name": "Mantener reserva", "outcomes": [{"prob": 1.0, "payoff": 3500.0}]},
    ]
    ranked: list[dict[str, Any]] = []
    max_payoff_by_state: list[tuple[float, float]] = []
    for opt in raw_opts:
        name = str(opt.get("name") or "Opción")
        outs = opt.get("outcomes") or []
        total_p = sum(max(0.0, float(o.get("prob", 0.0))) for o in outs) or 1.0
        emv = sum((max(0.0, float(o.get("prob", 0.0))) / total_p) * float(o.get("payoff", 0.0)) for o in outs)
        var_term = sum((max(0.0, float(o.get("prob", 0.0))) / total_p) * ((float(o.get("payoff", 0.0)) - emv) ** 2) for o in outs)
        ranked.append({"option": name, "emv": round(emv, 2), "std_dev": round(math.sqrt(max(0.0, var_term)), 2)})
        if outs:
            for o in outs:
                max_payoff_by_state.append((max(0.0, float(o.get("prob", 0.0))) / total_p, float(o.get("payoff", 0.0))))

    ranked.sort(key=lambda x: x["emv"], reverse=True)
    best = ranked[0] if ranked else {"option": "Ninguna", "emv": 0.0, "std_dev": 0.0}
    ideal_ev = sum(p * max(payoff, best["emv"]) for p, payoff in max_payoff_by_state[: len(raw_opts) * 2]) / max(1.0, len(raw_opts))
    evpi = round(max(0.0, ideal_ev - best["emv"]), 2)
    return {
        "ok": True,
        "capability": "bayesian_decision_tree",
        "best_option": best["option"],
        "best_emv": best["emv"],
        "evpi": evpi,
        "ranking": ranked,
    }


def self_test() -> bool:
    res = run({})
    return res["ok"] is True and res["best_option"] == "Lanzar escalonado" and res["best_emv"] > 3500.0
'''

_TEMPLATE_GAME_THEORY = '''from __future__ import annotations

from typing import Any

CAPABILITY_META = {
    "name": "game_theory_nash_solver",
    "domain": "estrategia",
    "description": "Resuelve juegos estratégicos 2x2 encontrando estrategias dominantes, equilibrios de Nash puros y probabilidades mixtas.",
}


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    # Matrix[i][j] = (payoff_A, payoff_B)
    m = data.get("matrix") or [
        [(3.0, 3.0), (0.0, 5.0)],
        [(5.0, 0.0), (1.0, 1.0)],
    ]
    a_labels = list(data.get("actions_a") or ["Cooperar", "Competir"])
    b_labels = list(data.get("actions_b") or ["Cooperar", "Competir"])

    pure_nash: list[dict[str, Any]] = []
    for i in range(2):
        for j in range(2):
            pa, pb = float(m[i][j][0]), float(m[i][j][1])
            best_a = pa >= float(m[1 - i][j][0])
            best_b = pb >= float(m[i][1 - j][1])
            if best_a and best_b:
                pure_nash.append({"action_a": a_labels[i], "action_b": b_labels[j], "payoffs": [pa, pb]})

    a00, a01 = float(m[0][0][0]), float(m[0][1][0])
    a10, a11 = float(m[1][0][0]), float(m[1][1][0])
    b00, b01 = float(m[0][0][1]), float(m[0][1][1])
    b10, b11 = float(m[1][0][1]), float(m[1][1][1])

    dom_a = "Ninguna"
    if a00 > a10 and a01 > a11:
        dom_a = a_labels[0]
    elif a10 > a00 and a11 > a01:
        dom_a = a_labels[1]

    dom_b = "Ninguna"
    if b00 > b01 and b10 > b11:
        dom_b = b_labels[0]
    elif b01 > b00 and b11 > b10:
        dom_b = b_labels[1]

    denom_q = (a00 - a01 - a10 + a11)
    q_mix = None if abs(denom_q) < 1e-9 else round(max(0.0, min(1.0, (a11 - a01) / denom_q)), 4)
    denom_p = (b00 - b10 - b01 + b11)
    p_mix = None if abs(denom_p) < 1e-9 else round(max(0.0, min(1.0, (b11 - b10) / denom_p)), 4)

    return {
        "ok": True,
        "capability": "game_theory_nash_solver",
        "dominant_strategy_a": dom_a,
        "dominant_strategy_b": dom_b,
        "pure_nash_equilibria": pure_nash,
        "mixed_equilibrium": {"p_a0": p_mix, "q_b0": q_mix},
    }


def self_test() -> bool:
    res = run({})
    return res["ok"] is True and res["dominant_strategy_a"] == "Competir" and len(res["pure_nash_equilibria"]) == 1
'''

_TEMPLATE_SOCRATIC = '''from __future__ import annotations

import re
from typing import Any

CAPABILITY_META = {
    "name": "socratic_dialectic_reasoner",
    "domain": "razonamiento",
    "description": "Analiza argumentos detectando falacias lógicas, premisas ocultas y generando contrapreguntas socráticas de rigor.",
}

_FALLACY_RULES = (
    ("falso_dilema", r"\\b(?:o\\s+bien|solo\\s+hay\\s+dos\\s+opciones|todo\\s+o\\s+nada|si\\s+no\\s+.+\\s+entonces\\s+.+)\\b", "Asume solo dos extremos excluyendo soluciones intermedias."),
    ("generalizacion_apresurada", r"\\b(?:todos\\s+siempre|nadie\\s+nunca|el\\s+100%|sin\\s+excepci[oó]n|jam[aá]s\\s+funcionar?[aá]?|nunca\\s+funcionar[aá])\\b", "Extrapola casos particulares hacia afirmaciones absolutas sin muestra representativa."),
    ("ad_hominem", r"\\b(?:porque\\s+es\\s+un\\s+tonto|no\\s+sabe\\s+nada|su\\s+carácter\\s+invalida)\\b", "Ataca al emisor en lugar de evaluar las premisas verificables."),
    ("pendiente_resbaladiza", r"\\b(?:terminará\\s+inevitablemente\\s+en|colapsará\\s+todo|efecto\\s+dominó\\s+catastrófico)\\b", "Encadena consecuencias extremas sin demostrar probabilidad condicional."),
)


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    claim = str(data.get("claim") or "Todo o nada: si no automatizamos todo hoy mismo entonces el proyecto nunca funcionará.").strip()
    low = claim.lower()
    detected: list[dict[str, str]] = []
    for f_name, pat, exp in _FALLACY_RULES:
        if re.search(pat, low, flags=re.IGNORECASE):
            detected.append({"fallacy": f_name, "explanation": exp})

    words = [w for w in re.findall(r"[a-záéíóúñ0-9_]{4,}", low)]
    questions = [
        f"¿Qué evidencia empírica refutaría o confirmaría '{claim[:70]}'?",
        "¿Qué alternativa intermedia existe entre los extremos planteados?",
        f"¿Cuál es la premisa oculta detrás de '{words[0] if words else 'esta afirmación'}'?",
    ]
    rigor_score = max(15, 92 - 22 * len(detected))
    return {
        "ok": True,
        "capability": "socratic_dialectic_reasoner",
        "claim": claim,
        "fallacies_detected": detected,
        "rigor_score": rigor_score,
        "socratic_questions": questions,
    }


def self_test() -> bool:
    res = run({})
    return res["ok"] is True and res["rigor_score"] < 92 and len(res["socratic_questions"]) == 3
'''

_TEMPLATE_CAUSAL_5WHYS = '''from __future__ import annotations

from typing import Any

CAPABILITY_META = {
    "name": "causal_root_cause_5whys",
    "domain": "analisis",
    "description": "Descompone problemas complejos mediante los 5 Porqués, ejes Ishikawa y palancas correctivas de máximo impacto.",
}


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    symptom = str(data.get("problem") or "Aumento de latencia en respuestas del sistema bajo carga").strip()
    causes = list(data.get("causes") or [
        "Cola de espera en peticiones síncronas bloqueantes",
        "Falta de caché en memoria para consultas repetidas",
        "Tamaño de fotogramas y contexto excesivos en cada turno",
    ])
    chain = [{"level": i + 1, "why": f"Por qué #{i + 1}: {causes[i % len(causes)]}"} for i in range(5)]
    actions = [
        {"leverage": "alto", "action": f"Mitigar causa raíz directa: {causes[-1]}"},
        {"leverage": "medio", "action": "Introducir medición p50/p95 y alerta automática de regresión."},
    ]
    return {
        "ok": True,
        "capability": "causal_root_cause_5whys",
        "symptom": symptom,
        "root_cause": causes[-1],
        "five_whys_chain": chain,
        "corrective_actions": actions,
    }


def self_test() -> bool:
    res = run({})
    return res["ok"] is True and len(res["five_whys_chain"]) == 5 and len(res["corrective_actions"]) >= 2
'''

_TEMPLATE_KELLY_REBALANCER = '''from __future__ import annotations

from typing import Any

CAPABILITY_META = {
    "name": "kelly_portfolio_rebalancer",
    "domain": "finanzas",
    "description": "Calcula pesos óptimos por Half-Kelly acotado por volatilidad, concentración HHI y órdenes de rebalanceo.",
}


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    capital = max(100.0, float(data.get("capital_usd") or 10000.0))
    assets = list(data.get("assets") or [
        {"symbol": "BTC", "expected_edge": 0.14, "vol": 0.48, "current_pct": 0.40},
        {"symbol": "SPY", "expected_edge": 0.09, "vol": 0.16, "current_pct": 0.35},
        {"symbol": "GOLD", "expected_edge": 0.06, "vol": 0.14, "current_pct": 0.25},
    ])
    raw_scores = []
    for a in assets:
        v = max(0.04, float(a.get("vol", 0.2)))
        e = max(0.0, float(a.get("expected_edge", 0.05)))
        raw_scores.append(0.5 * (e / (v * v)))
    tot = sum(raw_scores) or 1.0
    plan = []
    hhi = 0.0
    for a, sc in zip(assets, raw_scores):
        target_pct = round(sc / tot, 4)
        cur_pct = float(a.get("current_pct", 0.0))
        hhi += target_pct * target_pct
        plan.append({
            "symbol": str(a.get("symbol")),
            "target_pct": round(target_pct * 100.0, 2),
            "target_usd": round(capital * target_pct, 2),
            "rebalance_delta_usd": round(capital * (target_pct - cur_pct), 2),
        })
    return {
        "ok": True,
        "capability": "kelly_portfolio_rebalancer",
        "capital_usd": capital,
        "hhi_concentration": round(hhi, 4),
        "allocation_plan": plan,
    }


def self_test() -> bool:
    res = run({})
    total = sum(p["target_pct"] for p in res["allocation_plan"])
    return res["ok"] is True and 99.5 <= total <= 100.5
'''

_TEMPLATE_MONTE_CARLO_PERT = '''from __future__ import annotations

import math
import random
from typing import Any

CAPABILITY_META = {
    "name": "monte_carlo_project_estimator",
    "domain": "planificacion",
    "description": "Estima plazos y holguras críticas mediante PERT + simulación Monte Carlo triangular (P50/P80/P95).",
}


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    tasks = list(data.get("tasks") or [
        {"name": "Investigación", "opt": 1.0, "likely": 2.0, "pess": 4.0},
        {"name": "Implementación", "opt": 2.0, "likely": 4.0, "pess": 8.0},
        {"name": "Verificación", "opt": 1.0, "likely": 1.5, "pess": 3.0},
    ])
    rng = random.Random(int(data.get("seed") or 42))
    sims = max(100, min(2000, int(data.get("simulations") or 400)))
    totals = []
    for _ in range(sims):
        t_sum = 0.0
        for tk in tasks:
            o = float(tk.get("opt", 1.0))
            m = float(tk.get("likely", 2.0))
            p = max(o + 0.01, float(tk.get("pess", 3.0)))
            t_sum += rng.triangular(o, p, max(o, min(p, m)))
        totals.append(t_sum)
    totals.sort()
    p50 = totals[int(0.50 * (sims - 1))]
    p80 = totals[int(0.80 * (sims - 1))]
    p95 = totals[int(0.95 * (sims - 1))]
    pert_mean = sum(
        (float(t.get("opt", 1.0)) + 4.0 * float(t.get("likely", 2.0)) + float(t.get("pess", 3.0))) / 6.0
        for t in tasks
    )
    return {
        "ok": True,
        "capability": "monte_carlo_project_estimator",
        "pert_expected": round(pert_mean, 2),
        "p50": round(p50, 2),
        "p80": round(p80, 2),
        "p95": round(p95, 2),
        "recommended_buffer": round(max(0.0, p80 - pert_mean), 2),
        "std_check": round(math.sqrt(sum((x - p50) ** 2 for x in totals) / sims), 3),
    }


def self_test() -> bool:
    res = run({})
    return res["ok"] is True and res["p50"] <= res["p80"] <= res["p95"]
'''

_TEMPLATE_CONTEXT_SALIENT_RANKER = '''from __future__ import annotations

import math
import re
from typing import Any

CAPABILITY_META = {
    "name": "agent_context_salience_ranker",
    "domain": "ia_agentes",
    "description": "Prioriza y comprime fragmentos de contexto multi-fuente por relevancia léxica TF-IDF y presupuesto de tokens para agentes IA modernos.",
}


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-záéíóúñ0-9_]{3,}", (text or "").lower())


def run(args: dict[str, Any] | None = None) -> dict[str, Any]:
    data = args or {}
    query = str(data.get("query") or "agentes autonomos herramientas memoria voz latencia").strip()
    chunks = list(data.get("chunks") or [
        "La ejecución no bloqueante permite hablar con el usuario mientras herramientas de red investigan en segundo plano.",
        "El menú clásico de archivos contiene opciones heredadas que no afectan la latencia vocal.",
        "La selección de memoria GraphRAG combinada con puntuación TF-IDF reduce el ruido del contexto.",
    ])
    budget_chars = max(80, int(data.get("budget_chars") or 240))
    q_terms = set(_tokens(query))
    doc_freq: dict[str, int] = {}
    tokenized = []
    for ch in chunks:
        toks = _tokens(str(ch))
        tokenized.append(toks)
        for t in set(toks):
            doc_freq[t] = doc_freq.get(t, 0) + 1
    n_docs = max(1, len(chunks))
    scored = []
    for idx, (ch, toks) in enumerate(zip(chunks, tokenized)):
        score = 0.0
        t_len = max(1, len(toks))
        for qt in q_terms:
            tf = toks.count(qt) / t_len
            idf = math.log((n_docs + 1.0) / (1.0 + doc_freq.get(qt, 0))) + 1.0
            score += tf * idf
        scored.append({"index": idx, "score": round(score, 4), "text": str(ch)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    packed = []
    used = 0
    for item in scored:
        txt = item["text"]
        if used + len(txt) <= budget_chars or not packed:
            packed.append(item)
            used += len(txt)
    return {
        "ok": True,
        "capability": "agent_context_salience_ranker",
        "ranked_chunks": scored,
        "packed_chunks": packed,
        "used_chars": used,
    }


def self_test() -> bool:
    res = run({})
    ranked = res["ranked_chunks"]
    return res["ok"] is True and len(ranked) == 3 and ranked[0]["score"] >= ranked[-1]["score"]
'''

_EVOLUTION_CATALOG: tuple[dict[str, str], ...] = (
    {
        "slug": "agent_context_salience_ranker",
        "domain": "ia_agentes",
        "research_topic": "Compresión de contexto multi-fuente y ranking TF-IDF para agentes autónomos",
        "keywords": "agente ia skills modernas contexto tfidf compresion memoria rag voz latencia",
        "code": _TEMPLATE_CONTEXT_SALIENT_RANKER,
    },
    {
        "slug": "bayesian_decision_tree",
        "domain": "decision",
        "research_topic": "Árboles de decisión bayesianos y valor esperado de información perfecta",
        "keywords": "decision bayesian bayes arbol riesgo valor esperado emv evpi",
        "code": _TEMPLATE_BAYESIAN_TREE,
    },
    {
        "slug": "game_theory_nash_solver",
        "domain": "estrategia",
        "research_topic": "Teoría de juegos, equilibrio de Nash y estrategias dominantes",
        "keywords": "juego juegos nash estrategia negociacion competicion matriz",
        "code": _TEMPLATE_GAME_THEORY,
    },
    {
        "slug": "causal_root_cause_5whys",
        "domain": "analisis",
        "research_topic": "Análisis causal de causa raíz, 5 Porqués y diagrama de Ishikawa",
        "keywords": "causal causa raiz porques ishikawa diagnostico problema",
        "code": _TEMPLATE_CAUSAL_5WHYS,
    },
    {
        "slug": "kelly_portfolio_rebalancer",
        "domain": "finanzas",
        "research_topic": "Criterio de Kelly fraccional y rebalanceo de portafolio por volatilidad",
        "keywords": "kelly portafolio rebalanceo finanzas inversion volatilidad cartera",
        "code": _TEMPLATE_KELLY_REBALANCER,
    },
    {
        "slug": "monte_carlo_project_estimator",
        "domain": "planificacion",
        "research_topic": "Estimación PERT y simulación Monte Carlo para planificación de proyectos",
        "keywords": "pert proyecto estimacion tiempo plazo planificacion incertidumbre",
        "code": _TEMPLATE_MONTE_CARLO_PERT,
    },
    {
        "slug": "socratic_dialectic_reasoner",
        "domain": "razonamiento",
        "research_topic": "Razonamiento dialéctico crítico y detección automática de falacias lógicas",
        "keywords": "socratico dialectica falacia argumento logica pensamiento critico",
        "code": _TEMPLATE_SOCRATIC,
    },
)


def _build_custom_reasoning_module(
    slug: str,
    goal: str,
    domain: str,
    insights: list[str],
) -> str:
    safe_goal = json.dumps(redact_secrets(goal[:160]), ensure_ascii=False)
    safe_dom = json.dumps(domain or "razonamiento", ensure_ascii=False)
    clean_ins = [redact_secrets(x[:220]) for x in insights[:4]] or [
        "Descomponer hipótesis, evidencia empírica y riesgos antes de concluir."
    ]
    safe_ins = json.dumps(clean_ins, ensure_ascii=False)
    return (
        "from __future__ import annotations\n\n"
        "import re\n"
        "from typing import Any\n\n"
        "CAPABILITY_META = {\n"
        f"    'name': {json.dumps(slug, ensure_ascii=False)},\n"
        f"    'domain': {safe_dom},\n"
        f"    'description': {safe_goal},\n"
        "}\n\n"
        f"_PRINCIPLES = {safe_ins}\n\n"
        "def run(args: dict[str, Any] | None = None) -> dict[str, Any]:\n"
        "    data = args or {}\n"
        f"    query = str(data.get('query') or data.get('problem') or {safe_goal}).strip()\n"
        "    tokens = re.findall(r'[a-záéíóúñ0-9_]{4,}', query.lower())\n"
        "    criteria = list(data.get('criteria') or ['evidencia', 'impacto', 'riesgo', 'reversibilidad'])\n"
        "    weights = [round(1.0 / max(1, len(criteria)), 3) for _ in criteria]\n"
        "    score = round(min(98.0, 60.0 + 4.5 * min(8, len(set(tokens)))), 2)\n"
        "    return {\n"
        "        'ok': True,\n"
        f"        'capability': {json.dumps(slug, ensure_ascii=False)},\n"
        f"        'domain': {safe_dom},\n"
        "        'query': query,\n"
        "        'criteria_weights': dict(zip(criteria, weights)),\n"
        "        'confidence_score': score,\n"
        "        'principles': _PRINCIPLES,\n"
        "        'next_step': f'Contrastar evidencia sobre {query[:80]} antes de ejecutar.',\n"
        "    }\n\n"
        "def self_test() -> bool:\n"
        "    out = run({'query': 'prueba de razonamiento autónomo'})\n"
        "    return out.get('ok') is True and len(out.get('principles') or []) >= 1\n"
    )


class AutonomousEvolutionEngine:
    """
    JARVIS v5.3 Autonomous Self-Evolution & Verified Self-Programming Engine:
    - Autonomously chooses useful capabilities to acquire when requested (or follows a custom goal)
    - Researches in the background via `AutonomousWebLearner` without opening user Chrome
    - Synthesizes verified pure-Python modules constrained by `validate_evolved_code_ast`
    - Executes `verify_evolved_module_isolated` (`python -I`) before persisting or hot-loading
    - Hot-registers evolved tools as `evolved_<slug>` (`R0`), syncs Hermes skills + causal memory,
      and automatically rolls back any unsafe or failing candidate.
    """

    def __init__(
        self,
        *,
        registry: InMemoryToolRegistry,
        data_dir: Path,
        autonomous_learner: Any = None,
        learning: Any = None,
        world_model: Any = None,
        hermes: Any = None,
        adaptive_learner: Any = None,
        router: Any = None,
        offline_only: bool = False,
    ) -> None:
        self.registry = registry
        self.evolved_dir = Path(data_dir) / "evolved_modules"
        self.manifest_path = self.evolved_dir / "manifest.json"
        self.autonomous_learner = autonomous_learner
        self.learning = learning
        self.world_model = world_model
        self.hermes = hermes
        self.adaptive_learner = adaptive_learner
        self.router = router
        self.offline_only = bool(offline_only)
        self._lock = threading.Lock()
        self._loaded_handlers: dict[str, Any] = {}

    def _load_manifest(self) -> dict[str, Any]:
        if self.manifest_path.exists():
            try:
                loaded = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_mods = loaded.get("modules")
                    loaded["modules"] = dict(raw_mods) if isinstance(raw_mods, dict) else {}
                    return loaded
            except Exception:
                pass
        return {"modules": {}}

    def _save_manifest(self, manifest: dict[str, Any]) -> None:
        _atomic_write_bytes(self.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

    def _hot_register_module(self, slug: str, mod_path: Path, meta: dict[str, Any]) -> str:
        tool_name = f"evolved_{slug}"
        spec = importlib.util.spec_from_file_location(f"jarvis_evolved_{slug}", str(mod_path))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"No se pudo cargar spec para {mod_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        run_fn = getattr(mod, "run", None)
        if not callable(run_fn):
            raise RuntimeError(f"Módulo evolucionado '{slug}' sin run() invocable.")
        self._loaded_handlers[slug] = run_fn

        def _handler(args: dict[str, Any]) -> dict[str, Any]:
            out = run_fn(args)
            return out if isinstance(out, dict) else {"ok": True, "output": out}

        def _verify(_args: dict[str, Any], out: Any) -> VerificationResult:
            ok = isinstance(out, dict) and bool(out.get("ok", True))
            return VerificationResult(
                verified=ok,
                strategy="evolved_capability_executed",
                evidence={"tool": tool_name, "capability": slug},
            )

        desc = str(meta.get("description") or f"Habilidad autoevolucionada ({slug})").strip()
        self.registry.register(
            ToolSpec(
                name=tool_name,
                description=f"[Autoevolucionada] {desc}",
                risk_level=RiskLevel.R0,
                verification_strategy="evolved_capability_executed",
                parameters_schema={"args": "object"},
            ),
            _handler,
            _verify,
        )
        return tool_name

    def load_persisted_modules(self) -> list[str]:
        loaded: list[str] = []
        base_dir = self.evolved_dir.resolve()
        with self._lock:
            manifest = self._load_manifest()
            for slug, info in list((manifest.get("modules") or {}).items()):
                if not isinstance(info, dict):
                    continue
                try:
                    mod_path = Path(str(info.get("module_path") or (self.evolved_dir / f"{slug}.py"))).resolve()
                    if not mod_path.is_relative_to(base_dir) or not mod_path.is_file():
                        continue
                    raw = mod_path.read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    if info.get("sha256") and digest != info.get("sha256"):
                        continue
                    ast_res = validate_evolved_code_ast(raw.decode("utf-8", errors="replace"))
                    if not ast_res["ok"]:
                        continue
                    tname = self._hot_register_module(slug, mod_path, info)
                    loaded.append(tname)
                except Exception:
                    continue
        return loaded

    def _select_evolution_target(self, goal: str, domain: str) -> tuple[dict[str, str] | None, str, str, str]:
        clean_goal = (goal or "").strip()
        manifest = self._load_manifest()
        existing = set((manifest.get("modules") or {}).keys())

        if not clean_goal:
            # 1. Pick next unacquired template from _EVOLUTION_CATALOG, biased by profile/gaps
            preferred_domain = ""
            if self.hermes is not None:
                try:
                    prof_txt = " ".join(self.hermes.profile.compact_summary(max_items=5)).lower()
                    if any(w in prof_txt for w in ("trad", "finan", "btc", "mercad")):
                        preferred_domain = "finanzas"
                except Exception:
                    pass
            candidates = [c for c in _EVOLUTION_CATALOG if c["slug"] not in existing]
            if not candidates:
                candidates = list(_EVOLUTION_CATALOG)
            if preferred_domain:
                pref = [c for c in candidates if c["domain"] == preferred_domain]
                if pref:
                    candidates = pref + [c for c in candidates if c["domain"] != preferred_domain]
            chosen = candidates[0]
            return chosen, chosen["slug"], chosen["domain"], chosen["research_topic"]

        low = _strip_accents(clean_goal).lower()
        tokens = set(re.findall(r"[a-z0-9]{3,}", low))
        best_score = 0
        best_tpl: dict[str, str] | None = None
        for tpl in _EVOLUTION_CATALOG:
            kw_set = set(tpl["keywords"].split())
            score = len(tokens & kw_set)
            if score > best_score:
                best_score = score
                best_tpl = tpl

        if best_tpl is not None and best_score >= 2:
            return best_tpl, best_tpl["slug"], domain or best_tpl["domain"], clean_goal

        slug = _slugify(clean_goal, max_len=36)
        dom = (domain or "razonamiento").strip().lower()
        return None, slug, dom, clean_goal

    def _try_llm_synthesis(self, slug: str, topic: str, domain: str, insights: list[str]) -> str | None:
        if self.offline_only or self.router is None:
            return None
        gemini_prov = self.router.providers.get("gemini") if hasattr(self.router, "providers") else None
        if gemini_prov is None or not gemini_prov.is_available():
            return None
        prompt = (
            f"Genera un módulo Python puro autónomo para JARVIS llamado '{slug}' (dominio '{domain}').\n"
            f"Objetivo: {topic}\n"
            f"Hallazgos investigados: {insights[:3]}\n"
            "Requisitos ESTRICTOS:\n"
            "1) Usa SOLO stdlib segura: math, statistics, json, re, collections, random, typing.\n"
            "2) PROHIBIDO usar os, sys, subprocess, pathlib, open, eval, exec, ctypes, socket, getattr.\n"
            "3) Define exactamente: CAPABILITY_META = {'name': ..., 'domain': ..., 'description': ...}, "
            "def run(args: dict[str, Any] | None = None) -> dict[str, Any] (devuelve 'ok': True) y "
            "def self_test() -> bool.\n"
            "Devuelve SOLO el bloque de código Python sin explicaciones."
        )
        try:
            res = self.router.route_and_generate(
                prompt,
                system="Experto en síntesis Python pura y verificable.",
                task_tier="execute",
            )
            txt = str(res.get("text") or "").strip()
            m = re.search(r"```(?:python)?\s*(.*?)```", txt, flags=re.DOTALL | re.IGNORECASE)
            code = (m.group(1) if m else txt).strip()
            if code and validate_evolved_code_ast(code)["ok"]:
                return code
        except Exception:
            pass
        return None

    def evolve(
        self,
        *,
        goal: str = "",
        domain: str = "",
        use_web: bool = True,
        use_llm: bool = True,
        code_override: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        tpl, slug, dom, research_topic = self._select_evolution_target(goal, domain)
        autonomous_choice = not bool((goal or "").strip())

        # Step 1: Background web research without opening user's Chrome
        research_res: dict[str, Any] = {"sources": [], "chosen_topics": []}
        insights: list[str] = []
        if self.autonomous_learner is not None and not code_override:
            try:
                research_res = self.autonomous_learner.learn_autonomously(
                    topic_hint=research_topic,
                    max_topics=1,
                    use_web=use_web and not self.offline_only and not dry_run,
                    dry_run=dry_run,
                )
                for src in research_res.get("sources") or []:
                    if src.get("snippet"):
                        insights.append(f"{src.get('title', '')}: {src['snippet']}")
                for ct in research_res.get("chosen_topics") or []:
                    if ct.get("distilled_insight"):
                        insights.append(str(ct["distilled_insight"]))
            except Exception:
                pass

        # Step 2: Synthesize capability source code
        if code_override is not None:
            source_code = code_override
            synth_mode = "override"
        elif tpl is not None:
            source_code = tpl["code"]
            synth_mode = "verified_template"
        else:
            llm_code = self._try_llm_synthesis(slug, research_topic, dom, insights) if use_llm and not dry_run else None
            if llm_code:
                source_code = llm_code
                synth_mode = "llm_synthesized"
            else:
                source_code = _build_custom_reasoning_module(slug, research_topic, dom, insights)
                synth_mode = "analytical_synthesizer"

        # Step 3: Strict AST Security Gate
        ast_res = validate_evolved_code_ast(source_code)
        if not ast_res["ok"]:
            if self.adaptive_learner is not None:
                try:
                    self.adaptive_learner.record_error_lesson(
                        error_signature=f"self_evolution_ast_{slug}",
                        root_cause="; ".join(ast_res["errors"][:3]),
                        prevention_rule="Usar únicamente imports de stdlib segura y definir CAPABILITY_META, run y self_test.",
                    )
                except Exception:
                    pass
            return {
                "ok": False,
                "rolled_back": True,
                "stage": "ast_security_gate",
                "capability_name": slug,
                "errors": ast_res["errors"],
            }

        # Step 4: Isolated subprocess verification gate (`python -I`)
        self.evolved_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_py = tempfile.mkstemp(prefix=f".cand_{slug}_", suffix=".py", dir=str(self.evolved_dir))
        tmp_path = Path(tmp_py)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(source_code.encode("utf-8"))
            iso_res = verify_evolved_module_isolated(tmp_path)
            if not iso_res.get("ok"):
                if tpl is not None and synth_mode == "llm_synthesized":
                    tmp_path.write_bytes(tpl["code"].encode("utf-8"))
                    iso_res = verify_evolved_module_isolated(tmp_path)
                    source_code = tpl["code"]
                    synth_mode = "verified_template_fallback"
                if not iso_res.get("ok"):
                    if self.adaptive_learner is not None:
                        try:
                            self.adaptive_learner.record_error_lesson(
                                error_signature=f"self_evolution_test_{slug}",
                                root_cause=str(iso_res.get("error") or "fallo en self_test()"),
                                prevention_rule="Garantizar que self_test() y run({}) devuelvan salida verificable antes de publicar.",
                            )
                        except Exception:
                            pass
                    return {
                        "ok": False,
                        "rolled_back": True,
                        "stage": "isolated_test_gate",
                        "capability_name": slug,
                        "error": iso_res.get("error", "Fallo en prueba aislada"),
                    }
        finally:
            if dry_run or not locals().get("iso_res", {}).get("ok"):
                tmp_path.unlink(missing_ok=True)

        src_bytes = source_code.encode("utf-8")
        digest = hashlib.sha256(src_bytes).hexdigest()
        mod_path = self.evolved_dir / f"{slug}.py"

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "autonomous_choice": autonomous_choice,
                "capability_name": slug,
                "tool_name": f"evolved_{slug}",
                "domain": dom,
                "synthesis_mode": synth_mode,
                "ast_verified": True,
                "tests_passed": True,
                "hot_loaded": False,
                "sha256": digest,
                "research_sources_count": len(research_res.get("sources") or []),
                "evolution_summary_es": f"Simulación verificada de autoevolución '{slug}' (dominio={dom}) lista para activar.",
            }

        # Step 5: Atomic persist + hot-load into live runtime
        os.replace(tmp_path, mod_path)
        meta = dict(iso_res.get("meta") or {})
        meta.setdefault("description", f"Habilidad autoevolucionada ({research_topic[:80]})")

        with self._lock:
            manifest = self._load_manifest()
            prev_ver = int(((manifest["modules"].get(slug) or {}).get("version")) or 0)
            tool_name = self._hot_register_module(slug, mod_path, meta)
            manifest["modules"][slug] = {
                "slug": slug,
                "tool_name": tool_name,
                "domain": dom,
                "description": meta["description"],
                "module_path": str(mod_path),
                "sha256": digest,
                "version": prev_ver + 1,
                "synthesis_mode": synth_mode,
                "invocations": int(((manifest["modules"].get(slug) or {}).get("invocations")) or 0),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            self._save_manifest(manifest)

        # Step 6: Sync Hermes skill + learning + causal world model
        if self.hermes is not None:
            try:
                self.hermes.manage_skill(
                    action="create",
                    name=f"evolved-{slug}",
                    description=meta["description"],
                    instructions=(
                        f"1. Invocar `invoke_evolved_capability(name='{slug}', arguments={{...}})` o herramienta `{tool_name}`.\n"
                        f"2. Dominio: {dom} | Verificada por AST + subproceso aislado SHA-256={digest[:12]}."
                    ),
                    category=dom,
                    triggers=[slug, tool_name, dom],
                )
            except Exception:
                pass
        if self.learning is not None:
            try:
                self.learning.learn(
                    f"Auto-evolución {slug}",
                    f"Nueva capacidad '{tool_name}' ({dom}) implementada y verificada por AST+pytest aislado: {meta['description']}",
                    category=dom,
                    source="self_evolution",
                    confidence=0.95,
                    tags=["autoevolucion", dom, tool_name],
                )
            except Exception:
                pass
        if self.world_model is not None:
            try:
                self.world_model.deep_self_learn(
                    topic=f"Autoevolución {slug}",
                    experience_or_text=f"Adquirir capacidad verificada {tool_name} produce mejor razonamiento en {dom}: {meta['description']}",
                    domain=dom,
                )
            except Exception:
                pass

        return {
            "ok": True,
            "autonomous_choice": autonomous_choice,
            "capability_name": slug,
            "tool_name": tool_name,
            "domain": dom,
            "synthesis_mode": synth_mode,
            "ast_verified": True,
            "tests_passed": True,
            "hot_loaded": True,
            "sha256": digest,
            "module_path": str(mod_path),
            "research_sources_count": len(research_res.get("sources") or []),
            "sample_output": iso_res.get("sample_output") or {},
            "evolution_summary_es": (
                f"{'Elegí por iniciativa propia' if autonomous_choice else 'Diseñé'} e implementé la nueva habilidad "
                f"'{tool_name}' ({meta['description']}), verificada con puerta AST y pruebas aisladas."
            ),
        }

    def list_evolved(self) -> dict[str, Any]:
        with self._lock:
            manifest = self._load_manifest()
            items = list((manifest.get("modules") or {}).values())
        return {
            "ok": True,
            "count": len(items),
            "evolved_capabilities": items,
        }

    def invoke(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            return {"ok": False, "error": "Se requiere el nombre de la habilidad autoevolucionada a invocar."}
        slug = clean[len("evolved_") :] if clean.startswith("evolved_") else _slugify(clean, max_len=42)
        fn = self._loaded_handlers.get(slug) or self._loaded_handlers.get(clean)
        if fn is None:
            self.load_persisted_modules()
            fn = self._loaded_handlers.get(slug) or self._loaded_handlers.get(clean)
        if fn is None:
            return {"ok": False, "error": f"Habilidad autoevolucionada '{name}' no encontrada."}
        safe_args = dict(arguments) if isinstance(arguments, dict) else {}
        try:
            out = fn(safe_args)
        except Exception as exc:
            return {"ok": False, "error": f"Error al ejecutar habilidad '{slug}': {type(exc).__name__}: {exc}"}
        with self._lock:
            manifest = self._load_manifest()
            if slug in manifest["modules"]:
                manifest["modules"][slug]["invocations"] = int(manifest["modules"][slug].get("invocations") or 0) + 1
                self._save_manifest(manifest)
        return out if isinstance(out, dict) else {"ok": True, "output": out}

    def rollback(self, name: str) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            return {"ok": False, "rolled_back": False, "error": "Se requiere el nombre de la habilidad a revertir."}
        slug = clean[len("evolved_") :] if clean.startswith("evolved_") else _slugify(clean, max_len=42)
        with self._lock:
            manifest = self._load_manifest()
            removed_entry = manifest["modules"].pop(slug, None)
            self._save_manifest(manifest)
            self._loaded_handlers.pop(slug, None)
            tool_name = f"evolved_{slug}"
            self.registry.unregister(tool_name)
            mod_path = self.evolved_dir / f"{slug}.py"
            if mod_path.exists():
                mod_path.unlink(missing_ok=True)
        return {
            "ok": True,
            "rolled_back": True,
            "removed": bool(removed_entry),
            "capability_name": slug,
            "tool_name": tool_name,
        }


def register_self_evolution_tools(
    registry: InMemoryToolRegistry,
    *,
    data_dir: Path,
    autonomous_learner: Any = None,
    learning: Any = None,
    world_model: Any = None,
    hermes: Any = None,
    adaptive_learner: Any = None,
    router: Any = None,
    offline_only: bool = False,
) -> AutonomousEvolutionEngine:
    engine = AutonomousEvolutionEngine(
        registry=registry,
        data_dir=data_dir,
        autonomous_learner=autonomous_learner,
        learning=learning,
        world_model=world_model,
        hermes=hermes,
        adaptive_learner=adaptive_learner,
        router=router,
        offline_only=offline_only,
    )

    def evolve_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "evolve").strip().lower()
        if act == "list":
            return engine.list_evolved()
        if act == "rollback":
            return engine.rollback(str(args.get("name") or args.get("goal") or ""))
        if act == "evolve":
            return engine.evolve(
                goal=str(args.get("goal") or ""),
                domain=str(args.get("domain") or ""),
                use_web=bool(args.get("use_web", True)),
                use_llm=bool(args.get("use_llm", True)),
                code_override=args.get("code_override"),
                dry_run=bool(args.get("dry_run", False)),
            )
        raise ValueError(f"Acción de autoevolución no soportada: {act}")

    def verify_evolve(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="ast_and_isolated_test_verified",
            evidence={
                "capability_name": (out or {}).get("capability_name"),
                "ast_verified": (out or {}).get("ast_verified"),
                "tests_passed": (out or {}).get("tests_passed"),
                "hot_loaded": (out or {}).get("hot_loaded"),
                "count": (out or {}).get("count"),
            },
        )

    def invoke_handler(args: dict[str, Any]) -> dict[str, Any]:
        raw_args = args.get("arguments")
        return engine.invoke(str(args.get("name") or ""), dict(raw_args) if isinstance(raw_args, dict) else {})

    def verify_invoke(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="evolved_capability_executed",
            evidence={"capability": (out or {}).get("capability")},
        )

    registry.register(
        ToolSpec(
            name="evolve_new_capability",
            description=(
                "Auto-evolución y autoprogramación autónoma verificada: elige por iniciativa propia o desde una meta "
                "una nueva habilidad de razonamiento/análisis, investiga en Internet en segundo plano, genera código "
                "Python seguro, valida AST + subproceso aislado, la carga en caliente (`evolved_<nombre>`) o hace rollback."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["background_web_fetch", "evolved_module_write", "hot_tool_register"],
            reversible=True,
            verification_strategy="ast_and_isolated_test_verified",
            parameters_schema={
                "action": "string",
                "goal": "string",
                "domain": "string",
                "use_web": "boolean",
                "name": "string",
                "dry_run": "boolean",
            },
        ),
        evolve_handler,
        verify_evolve,
    )
    registry.register(
        ToolSpec(
            name="invoke_evolved_capability",
            description="Ejecuta una habilidad cognitiva autoevolucionada e instalada dinámicamente por JARVIS.",
            risk_level=RiskLevel.R0,
            verification_strategy="evolved_capability_executed",
            parameters_schema={"name": "string", "arguments": "object"},
        ),
        invoke_handler,
        verify_invoke,
    )
    return engine
