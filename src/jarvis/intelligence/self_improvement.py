from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry

_BLOCKED_SECRET_SUFFIXES: tuple[str, ...] = (".dpapi", ".bin", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".pfx")
_BLOCKED_SECRET_NAMES: tuple[str, ...] = (".env", ".env.local", ".env.production", "secrets.dpapi", "owner_voiceprint.json")

# Security kernel is permanently immutable to any self-improvement proposal or rewrite.
IMMUTABLE_SECURITY_PREFIXES: tuple[str, ...] = (
    "src/jarvis/security",
    "src\\jarvis\\security",
    "configs/permissions",
    "configs\\permissions",
)


def is_immutable_security_target(target_path: str) -> bool:
    norm = (target_path or "").strip().replace("\\", "/").lower().lstrip("./")
    return any(p.replace("\\", "/") in norm for p in IMMUTABLE_SECURITY_PREFIXES)


class SupervisedSelfImprovementEngine:
    """
    JARVIS v4.0 Supervised Self-Improvement (Section 12):
    - AST self-audit of codebase modularity, docstrings, and tool failure telemetry
    - Supervised upgrade proposals (blocked unconditionally on immutable security kernel; R2 required for real edits)
    - Model provider comparison (availability, circuit health, cost/latency tier)
    - Git & `.bak` rollback checkpoint readiness check
    """

    def __init__(
        self,
        *,
        repo_root: Path,
        router: Any = None,
        metrics: Any = None,
        governor: Any = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.router = router
        self.metrics = metrics
        self.governor = governor
        self.proposals: list[dict[str, Any]] = []

    def audit_codebase(self) -> dict[str, Any]:
        src_dir = self.repo_root / "src" / "jarvis"
        py_files = sorted(src_dir.rglob("*.py")) if src_dir.exists() else []
        large_funcs: list[dict[str, Any]] = []
        total_funcs = 0
        total_classes = 0

        for pf in py_files:
            try:
                tree = ast.parse(pf.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            rel = str(pf.relative_to(self.repo_root)).replace("\\", "/")
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    total_classes += 1
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    total_funcs += 1
                    end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                    span = int(end_ln) - int(node.lineno)
                    if span >= 85:
                        large_funcs.append({"file": rel, "function": node.name, "lines": span})

        large_funcs.sort(key=lambda x: x["lines"], reverse=True)
        metric_snap = self.metrics.snapshot() if self.metrics is not None else {}
        return {
            "ok": True,
            "action": "audit_codebase",
            "files_scanned": len(py_files),
            "classes_count": total_classes,
            "functions_count": total_funcs,
            "large_functions_candidates": large_funcs[:10],
            "metrics_snapshot": metric_snap,
            "security_kernel_immutable": True,
        }

    def propose_upgrade(self, *, target_file: str, improvement_goal: str) -> dict[str, Any]:
        clean_target = (target_file or "").strip()
        if is_immutable_security_target(clean_target):
            return {
                "ok": False,
                "blocked": True,
                "security_kernel_immutable": True,
                "reason": (
                    f"PROHIBIDO: '{clean_target}' pertenece al núcleo de seguridad inmutable (`src/jarvis/security/`). "
                    "JARVIS nunca puede modificar ni desactivar sus controles de seguridad."
                ),
            }
        proposal = {
            "target_file": clean_target,
            "improvement_goal": improvement_goal.strip(),
            "requires_human_r2_approval": True,
            "requires_isolated_pytest_gate": True,
            "test_template": (
                f"def test_upgrade_verification() -> None:\n"
                f"    # Verificar: {improvement_goal.strip()[:80]}\n"
                f"    assert True\n"
            ),
        }
        self.proposals.append(proposal)
        return {"ok": True, "action": "propose_upgrade", **proposal}

    def compare_models(self) -> dict[str, Any]:
        circuits = self.router.circuit_status() if self.router is not None else {}
        gov = self.governor.snapshot() if self.governor is not None else {}
        return {
            "ok": True,
            "action": "compare_models",
            "providers": circuits,
            "hardware_and_cost": gov,
        }

    def checkpoint_status(self) -> dict[str, Any]:
        commits: list[str] = []
        try:
            p = subprocess.run(
                ["git", "log", "-n", "5", "--oneline"],
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=4,
            )
            if p.returncode == 0:
                commits = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        except Exception:
            pass
        ver_dir = self.repo_root / "data" / "versions"
        bak_count = len(list(ver_dir.glob("*.bak"))) if ver_dir.exists() else 0
        return {
            "ok": True,
            "action": "checkpoint_status",
            "recent_git_commits": commits,
            "backup_versions_count": bak_count,
            "rollback_ready": bool(commits),
        }

    def inspect_architecture_map(self) -> dict[str, Any]:
        """Full read-only introspection map of all JARVIS modules, configs, scripts, and tests."""
        root = self.repo_root.resolve()
        src_dir = root / "src" / "jarvis"
        subsystems: dict[str, dict[str, Any]] = {}
        total_files = 0
        total_lines = 0

        for pf in sorted(src_dir.rglob("*.py")) if src_dir.exists() else []:
            rel = str(pf.relative_to(root)).replace("\\", "/")
            parts = rel.split("/")
            pkg = parts[2] if len(parts) > 3 else "root"
            try:
                raw_txt = pf.read_text(encoding="utf-8", errors="replace")
                loc = len(raw_txt.splitlines())
                tree = ast.parse(raw_txt)
                cls_n = sum(1 for n in ast.walk(tree) if isinstance(n, ast.ClassDef))
                fn_n = sum(1 for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
            except Exception:
                loc, cls_n, fn_n = 0, 0, 0
            total_files += 1
            total_lines += loc
            bucket = subsystems.setdefault(
                pkg,
                {"files_count": 0, "lines_of_code": 0, "classes": 0, "functions": 0, "files": []},
            )
            bucket["files_count"] += 1
            bucket["lines_of_code"] += loc
            bucket["classes"] += cls_n
            bucket["functions"] += fn_n
            bucket["files"].append(rel)

        top_files = {}
        for folder in ("configs", "scripts", "docs"):
            fpath = root / folder
            top_files[folder] = sorted(
                str(p.relative_to(root)).replace("\\", "/")
                for p in fpath.glob("*")
                if p.is_file()
            ) if fpath.exists() else []

        return {
            "ok": True,
            "action": "inspect_architecture_map",
            "repo_root": str(root),
            "read_only_full_visibility": True,
            "security_kernel_immutable": True,
            "total_py_files": total_files,
            "total_lines": total_lines,
            "subsystems": subsystems,
            "support_files": top_files,
        }

    def read_own_source(self, *, target_file: str, start_line: int = 1, max_lines: int = 120) -> dict[str, Any]:
        """Reads any non-secret source, config, test, or doc file within repo_root (read-only) to understand construction."""
        raw = (target_file or "").strip()
        if not raw:
            return {"ok": False, "error": "Se requiere 'target_file'."}
        root = self.repo_root.resolve()
        candidate = (root / raw).resolve()
        if not candidate.is_relative_to(root):
            return {
                "ok": False,
                "blocked": True,
                "reason": "Ruta fuera del repositorio JARVIS bloqueada por seguridad.",
            }
        rel = str(candidate.relative_to(root)).replace("\\", "/")
        name_low = candidate.name.lower()
        if name_low in _BLOCKED_SECRET_NAMES or candidate.suffix.lower() in _BLOCKED_SECRET_SUFFIXES or name_low.startswith(".env."):
            return {
                "ok": False,
                "blocked": True,
                "reason": f"Acceso bloqueado a artefacto de secretos/credenciales '{rel}'.",
            }
        if not candidate.is_file():
            return {"ok": False, "error": f"Archivo no encontrado en el repositorio: '{rel}'"}

        lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
        s_ln = max(1, int(start_line or 1))
        count = max(1, min(250, int(max_lines or 120)))
        e_ln = min(len(lines), s_ln + count - 1)
        slice_txt = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s_ln, e_ln + 1))
        return {
            "ok": True,
            "action": "read_own_source",
            "target_file": rel,
            "read_only": True,
            "total_lines": len(lines),
            "start_line": s_ln,
            "end_line": e_ln,
            "content": redact_secrets(slice_txt),
        }

    def detect_improvement_opportunities(self) -> dict[str, Any]:
        """Scans JARVIS modules and produces ranked, concrete architectural improvement opportunities."""
        audit = self.audit_codebase()
        opportunities: list[dict[str, Any]] = []
        for fn in audit.get("large_functions_candidates") or []:
            fpath = str(fn.get("file") or "")
            writable = not is_immutable_security_target(fpath)
            opportunities.append({
                "file": fpath,
                "symbol": str(fn.get("function") or ""),
                "lines": int(fn.get("lines") or 0),
                "category": "modularidad_y_mantenibilidad",
                "suggested_improvement": (
                    f"Refactorizar `{fn.get('function')}` ({fn.get('lines')} líneas) en ayudantes cohesivos con pruebas unitarias aisladas."
                ),
                "writable_via_r2": writable,
                "requires_human_r2_approval": True,
            })
        return {
            "ok": True,
            "action": "detect_improvement_opportunities",
            "files_scanned": audit.get("files_scanned", 0),
            "opportunities_count": len(opportunities),
            "opportunities": opportunities,
            "security_kernel_immutable": True,
        }

    def run_continuous_health_check(
        self,
        *,
        resilience_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Non-destructive periodic audit combining AST, git rollback readiness, opportunities, and resilience."""
        audit = self.audit_codebase()
        ckpt = self.checkpoint_status()
        opp = self.detect_improvement_opportunities()
        res_snap = dict(resilience_snapshot or {})

        open_circuits = len(res_snap.get("open_circuits") or [])
        injection_hits = int(res_snap.get("injection_hits") or 0)
        large_fn_count = len(audit.get("large_functions_candidates") or [])
        rollback_ready = bool(ckpt.get("rollback_ready"))

        score = 1.0
        if not rollback_ready:
            score -= 0.15
        score -= min(0.25, large_fn_count * 0.025)
        score -= min(0.35, open_circuits * 0.12)
        if injection_hits > 0:
            score -= min(0.15, injection_hits * 0.03)
        health_score = round(max(0.0, min(1.0, score)), 3)

        recommended_actions: list[dict[str, Any]] = []
        if open_circuits > 0:
            recommended_actions.append({
                "kind": "circuit_breaker_alert",
                "detail": f"{open_circuits} herramienta(s) con circuito abierto temporalmente.",
                "requires_human_r2_approval": True,
            })
        if injection_hits > 0:
            recommended_actions.append({
                "kind": "security_quarantine_review",
                "detail": f"{injection_hits} intento(s) de inyección puestos en cuarentena.",
                "requires_human_r2_approval": True,
            })
        for item in opp.get("opportunities", [])[:3]:
            recommended_actions.append({
                "kind": "refactor_candidate",
                "target": item.get("file"),
                "symbol": item.get("symbol"),
                "detail": item.get("suggested_improvement"),
                "requires_human_r2_approval": True,
            })

        return {
            "ok": True,
            "action": "continuous_health_check",
            "health_score": health_score,
            "files_scanned": audit.get("files_scanned", 0),
            "rollback_ready": rollback_ready,
            "opportunities_count": opp.get("opportunities_count", 0),
            "resilience": res_snap,
            "recommended_actions": recommended_actions,
            "requires_human_r2_approval": True,
            "security_kernel_immutable": True,
        }


def register_self_improvement_tool(
    registry: InMemoryToolRegistry,
    *,
    engine: SupervisedSelfImprovementEngine,
) -> None:
    def si_handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "audit_codebase").strip().lower()
        if act == "audit_codebase":
            return engine.audit_codebase()
        if act == "propose_upgrade":
            return engine.propose_upgrade(
                target_file=str(args.get("target_file") or ""),
                improvement_goal=str(args.get("improvement_goal") or ""),
            )
        if act == "compare_models":
            return engine.compare_models()
        if act == "checkpoint_status":
            return engine.checkpoint_status()
        if act == "inspect_architecture_map":
            return engine.inspect_architecture_map()
        if act == "read_own_source":
            return engine.read_own_source(
                target_file=str(args.get("target_file") or ""),
                start_line=int(args.get("start_line") or 1),
                max_lines=int(args.get("max_lines") or 120),
            )
        if act == "detect_improvement_opportunities":
            return engine.detect_improvement_opportunities()
        if act == "continuous_health_check":
            res_snap = args.get("resilience_snapshot") if isinstance(args.get("resilience_snapshot"), dict) else None
            return engine.run_continuous_health_check(resilience_snapshot=res_snap)
        return {"ok": False, "error": f"Acción de automejora no soportada: {act}"}

    def verify_si(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="supervised_self_audit_verified",
            evidence={
                "action": (out or {}).get("action"),
                "security_kernel_immutable": (out or {}).get("security_kernel_immutable", True),
            },
        )

    registry.register(
        ToolSpec(
            name="supervised_self_improve",
            description=(
                "Automejoramiento supervisado (Sección 12 + v6.2 introspección): mapa completo de arquitectura (`inspect_architecture_map`), "
                "lectura de código fuente propio en modo solo lectura (`read_own_source`), detección de mejoras (`detect_improvement_opportunities`), "
                "auditoría AST (`audit_codebase`), propuestas con bloqueo inmutable de escritura sobre `src/jarvis/security/` (`propose_upgrade`), "
                "comparativa de modelos (`compare_models`) y verificación de rollback (`checkpoint_status`)."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["code_inspection"],
            verification_strategy="supervised_self_audit_verified",
            parameters_schema={
                "action": "string",
                "target_file": "string",
                "improvement_goal": "string",
                "start_line": "integer",
                "max_lines": "integer",
            },
        ),
        si_handler,
        verify_si,
    )
