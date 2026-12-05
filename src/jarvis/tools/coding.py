from __future__ import annotations

import difflib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000


def register_coding_tools(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    versions_dir: Path,
) -> None:
    versions_dir.mkdir(parents=True, exist_ok=True)

    def run_code_checks(args: dict[str, Any]) -> dict[str, Any]:
        repo = sandbox.validate(str(args.get("repo_path") or "."), require_exists=True)
        cmd = [sys.executable, "-m", "pytest", "-q"]
        if args.get("target"):
            target_path = sandbox.validate(str(args["target"]), require_exists=True)
            cmd.append(str(target_path))

        t0 = time.perf_counter()
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("COV_CORE") and not k.startswith("PYTEST_")
        }
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
        p = subprocess.run(
            cmd,
            cwd=str(repo),
            env=clean_env,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return {
            "command": " ".join(cmd),
            "cwd": str(repo),
            "exit_code": p.returncode,
            "passed": p.returncode == 0,
            "stdout": (p.stdout or "")[-4000:],
            "stderr": (p.stderr or "")[-2000:],
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    def verify_checks(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "exit_code" in out
        return VerificationResult(
            verified=ok,
            strategy="pytest_exit_code",
            evidence={
                "command": (out or {}).get("command"),
                "exit_code": (out or {}).get("exit_code"),
                "passed": (out or {}).get("passed"),
            },
        )

    def patch_file_diff(args: dict[str, Any]) -> dict[str, Any]:
        target = sandbox.validate(str(args.get("path") or ""), require_exists=True)
        old_snippet = str(args.get("target") or "")
        new_snippet = str(args.get("replacement") or "")
        if not old_snippet:
            raise ValueError("El fragmento `target` no puede estar vacío.")

        original = target.read_text(encoding="utf-8")
        if old_snippet not in original:
            raise ValueError("El fragmento `target` no coincide con el contenido actual (posible cambio externo).")

        updated = original.replace(old_snippet, new_snippet, 1)
        diff = "".join(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
            )
        )
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup = versions_dir / f"{target.name}.{stamp}.codebak"
        shutil.copy2(target, backup)

        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.replace(tmp, target)
        return {"path": str(target), "diff": diff, "backup_path": str(backup)}

    def verify_patch(args: dict[str, Any], out: Any) -> VerificationResult:
        target = sandbox.validate(str(args.get("path") or ""))
        new_snippet = str(args.get("replacement") or "")
        ok = target.exists() and new_snippet in target.read_text(encoding="utf-8")
        return VerificationResult(
            verified=ok,
            strategy="diff_applied_readback",
            evidence={"path": str(target), "backup": (out or {}).get("backup_path")},
        )

    registry.register(
        ToolSpec(
            name="run_code_checks",
            description="Ejecuta pytest dentro de un proyecto autorizado devolviendo comando, código de salida real y fecha.",
            risk_level=RiskLevel.R0,
            verification_strategy="pytest_exit_code",
            parameters_schema={"repo_path": "string", "target": "string"},
        ),
        run_code_checks,
        verify_checks,
    )
    registry.register(
        ToolSpec(
            name="patch_file_diff",
            description="Edita código mediante diff verificando que no haya cambios externos incompatibles y guardando respaldo.",
            risk_level=RiskLevel.R1,
            side_effects=["code_edit"],
            reversible=True,
            verification_strategy="diff_applied_readback",
            rollback_strategy="restore_backup",
            parameters_schema={"path": "string", "target": "string", "replacement": "string"},
        ),
        patch_file_diff,
        verify_patch,
    )
