from __future__ import annotations

import hashlib
import os
import shutil
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def register_file_tools(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    versions_dir: Path,
) -> None:
    versions_dir.mkdir(parents=True, exist_ok=True)

    def list_dir(args: dict[str, Any]) -> dict[str, Any]:
        target = sandbox.validate(str(args.get("path") or "."), require_exists=True)
        if not target.is_dir():
            raise NotADirectoryError(f"No es un directorio: {target}")
        items = []
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
            items.append({
                "name": entry.name,
                "is_dir": entry.is_dir(),
                "size": entry.stat().st_size if entry.is_file() else 0,
            })
        return {"path": str(target), "items": items}

    def verify_list(args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and Path(out.get("path", "")).is_dir()
        return VerificationResult(verified=ok, strategy="dir_exists", evidence={"count": len((out or {}).get("items", []))})

    def read_text(args: dict[str, Any]) -> dict[str, Any]:
        target = sandbox.validate(str(args.get("path") or ""), require_exists=True)
        raw = target.read_text(encoding="utf-8", errors="replace")[:50000]
        return {
            "path": str(target),
            "sha256": _sha256_file(target),
            "content": raw,
            "wrapped": PromptInjectionGuard.wrap_untrusted(str(target), raw),
        }

    def verify_read(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and Path(out.get("path", "")).is_file() and bool(out.get("sha256"))
        return VerificationResult(verified=ok, strategy="file_sha256", evidence={"sha256": (out or {}).get("sha256")})

    def write_text(args: dict[str, Any]) -> dict[str, Any]:
        target = sandbox.validate(str(args.get("path") or ""))
        content = str(args.get("content") or "")
        target.parent.mkdir(parents=True, exist_ok=True)

        backup_path = None
        if target.exists() and target.is_file():
            stamp = time.strftime("%Y%m%d_%H%M%S")
            backup_path = versions_dir / f"{target.name}.{stamp}.bak"
            shutil.copy2(target, backup_path)

        # Atomic write via temporary file in target's parent directory
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
        return {
            "path": str(target),
            "bytes": len(content.encode("utf-8")),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "backup_path": str(backup_path) if backup_path else None,
        }

    def verify_write(args: dict[str, Any], out: Any) -> VerificationResult:
        target = sandbox.validate(str(args.get("path") or ""))
        if not target.exists():
            return VerificationResult(verified=False, strategy="atomic_sha256_readback", message="Archivo ausente tras escritura.")
        actual_hash = _sha256_file(target)
        expected_hash = (out or {}).get("sha256")
        ok = actual_hash == expected_hash
        return VerificationResult(
            verified=ok,
            strategy="atomic_sha256_readback",
            evidence={"path": str(target), "sha256": actual_hash, "backup": (out or {}).get("backup_path")},
            message="Escritura atómica verificada." if ok else "El hash SHA-256 no coincide.",
        )

    def delete_file(args: dict[str, Any]) -> dict[str, Any]:
        target = sandbox.validate(str(args.get("path") or ""), require_exists=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup = versions_dir / f"{target.name}.{stamp}.deleted.bak"
        shutil.copy2(target, backup)
        target.unlink()
        return {"deleted": str(target), "backup_path": str(backup)}

    def verify_delete(args: dict[str, Any], out: Any) -> VerificationResult:
        target = sandbox.validate(str(args.get("path") or ""))
        ok = not target.exists()
        return VerificationResult(
            verified=ok,
            strategy="file_absent",
            evidence={"path": str(target), "exists": target.exists(), "backup": (out or {}).get("backup_path")},
        )

    registry.register(
        ToolSpec(
            name="list_directory",
            description="Lista archivos y subdirectorios dentro de una raíz autorizada.",
            risk_level=RiskLevel.R0,
            verification_strategy="dir_exists",
            parameters_schema={"path": "string"},
        ),
        list_dir,
        verify_list,
    )
    registry.register(
        ToolSpec(
            name="read_text_file",
            description="Lee texto de un archivo autorizado marcado como observación no confiable.",
            risk_level=RiskLevel.R0,
            verification_strategy="file_sha256",
            parameters_schema={"path": "string"},
        ),
        read_text,
        verify_read,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="write_text_file",
            description="Crea o sobrescribe atómicamente un archivo dentro del workspace conservando respaldo.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="atomic_sha256_readback",
            rollback_strategy="restore_backup",
            parameters_schema={"path": "string", "content": "string"},
        ),
        write_text,
        verify_write,
    )
    registry.register(
        ToolSpec(
            name="delete_file",
            description="Elimina un archivo autorizado (R2: requiere aprobación humana vinculada).",
            risk_level=RiskLevel.R2,
            side_effects=["filesystem_delete"],
            reversible=True,
            verification_strategy="file_absent",
            rollback_strategy="restore_deleted_backup",
            parameters_schema={"path": "string"},
        ),
        delete_file,
        verify_delete,
    )
