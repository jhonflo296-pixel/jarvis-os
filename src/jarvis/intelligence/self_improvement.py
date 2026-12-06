from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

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
                "Automejoramiento supervisado (Sección 12): auditoría AST del código propio (`audit_codebase`), "
                "propuestas de mejora con exigencia de aprobación R2 y bloqueo total sobre `src/jarvis/security/` (`propose_upgrade`), "
                "comparativa de modelos (`compare_models`) y verificación de rollback Git/`.bak` (`checkpoint_status`)."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["code_inspection"],
            verification_strategy="supervised_self_audit_verified",
            parameters_schema={
                "action": "string",
                "target_file": "string",
                "improvement_goal": "string",
            },
        ),
        si_handler,
        verify_si,
    )
