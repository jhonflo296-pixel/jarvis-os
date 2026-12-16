from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _unique_backup_path(versions_dir: Path, filename: str, suffix: str) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    cand = versions_dir / f"{filename}.{stamp}.{suffix}"
    if not cand.exists():
        return cand
    for idx in range(1, 1000):
        alt = versions_dir / f"{filename}.{stamp}_{idx}.{suffix}"
        if not alt.exists():
            return alt
    return versions_dir / f"{filename}.{stamp}_{time.time_ns()}.{suffix}"


def _atomic_write_utf8_bytes(target: Path, raw_bytes: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_bytes)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _collision_safe_dest(dest_dir: Path, filename: str) -> Path:
    cand = dest_dir / filename
    if not cand.exists():
        return cand
    stem = Path(filename).stem
    ext = Path(filename).suffix
    for idx in range(1, 10000):
        alt = dest_dir / f"{stem}_{idx}{ext}"
        if not alt.exists():
            return alt
    return dest_dir / f"{stem}_{time.time_ns()}{ext}"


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
            try:
                is_d = entry.is_dir()
                sz = entry.stat().st_size if entry.is_file() else 0
            except OSError:
                continue
            items.append({
                "name": entry.name,
                "is_dir": is_d,
                "size": sz,
            })
        return {"path": str(target), "items": items}

    def verify_list(args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and Path(out.get("path", "")).is_dir()
        return VerificationResult(verified=ok, strategy="dir_exists", evidence={"count": len((out or {}).get("items", []))})

    def read_text(args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("Debes indicar la ruta del archivo a leer.")
        target = sandbox.validate(raw_path, require_exists=True)
        if not target.is_file():
            raise IsADirectoryError(f"La ruta no es un archivo regular: {target}")
        with target.open("rb") as fh:
            raw_chunk = fh.read(200_000)
        raw = raw_chunk.decode("utf-8", errors="replace")[:50000]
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
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("Debes indicar la ruta del archivo a escribir.")
        target = sandbox.validate(raw_path)
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"No se puede sobrescribir un directorio como archivo: {target}")
        content = str(args.get("content") or "")
        target.parent.mkdir(parents=True, exist_ok=True)

        backup_path = None
        if target.exists() and target.is_file():
            backup_path = _unique_backup_path(versions_dir, target.name, "bak")
            shutil.copy2(target, backup_path)

        # Atomic UTF-8 byte write (preserving LF so SHA-256 readback matches verbatim on Windows)
        raw_bytes = content.encode("utf-8")
        _atomic_write_utf8_bytes(target, raw_bytes)
        return {
            "path": str(target),
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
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
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("Debes indicar la ruta del archivo a eliminar.")
        target = sandbox.validate(raw_path, require_exists=True)
        if not target.is_file():
            raise IsADirectoryError(f"Solo se permite eliminar archivos regulares, no directorios: {target}")
        backup = _unique_backup_path(versions_dir, target.name, "deleted.bak")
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

    EXT_CATEGORIES: dict[str, str] = {
        ".pdf": "Documentos",
        ".doc": "Documentos",
        ".docx": "Documentos",
        ".txt": "Documentos",
        ".md": "Documentos",
        ".csv": "Datos",
        ".json": "Datos",
        ".xlsx": "Datos",
        ".png": "Imagenes",
        ".jpg": "Imagenes",
        ".jpeg": "Imagenes",
        ".webp": "Imagenes",
        ".py": "Codigo",
        ".js": "Codigo",
        ".ts": "Codigo",
        ".html": "Codigo",
        ".css": "Codigo",
        ".mp3": "Multimedia",
        ".wav": "Multimedia",
        ".mp4": "Multimedia",
        ".zip": "Comprimidos",
        ".rar": "Comprimidos",
    }

    def search_files(args: dict[str, Any]) -> dict[str, Any]:
        root_dir = sandbox.validate(str(args.get("root_path") or "."), require_exists=True)
        if not root_dir.is_dir():
            raise NotADirectoryError(f"No es un directorio: {root_dir}")
        pattern = str(args.get("pattern") or "*").strip() or "*"
        try:
            limit = min(100, max(5, int(args.get("max_results") or 30)))
        except (TypeError, ValueError):
            limit = 30
        matches = []
        for p in root_dir.rglob(pattern):
            if ".git" in p.parts or "__pycache__" in p.parts:
                continue
            try:
                safe_p = sandbox.validate(p, require_exists=True)
                is_d = safe_p.is_dir()
                sz = safe_p.stat().st_size if safe_p.is_file() else 0
            except Exception:
                continue
            matches.append({"path": str(safe_p), "is_dir": is_d, "size": sz})
            if len(matches) >= limit:
                break
        return {"root": str(root_dir), "pattern": pattern, "count": len(matches), "matches": matches}

    def verify_search(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "matches" in out
        return VerificationResult(verified=ok, strategy="filesystem_glob", evidence={"count": (out or {}).get("count", 0)})

    def organize_directory(args: dict[str, Any]) -> dict[str, Any]:
        target_dir = sandbox.validate(str(args.get("path") or "data/workspace"), require_exists=True)
        if not target_dir.is_dir():
            raise NotADirectoryError(f"No es un directorio: {target_dir}")
        dry_run = bool(args.get("dry_run", False))
        moved: list[dict[str, str]] = []
        planned_dests: set[Path] = set()
        for item in sorted(target_dir.iterdir()):
            if not item.is_file() or item.name.startswith("."):
                continue
            cat = EXT_CATEGORIES.get(item.suffix.lower(), "Otros")
            dest_dir = target_dir / cat
            dest_path = _collision_safe_dest(dest_dir, item.name)
            while dest_path in planned_dests:
                dest_path = _collision_safe_dest(dest_dir, f"{dest_path.stem}_dup{dest_path.suffix}")
            planned_dests.add(dest_path)
            if not dry_run:
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.replace(item, dest_path)
            moved.append({"from": str(item), "to": str(dest_path), "category": cat})
        return {"directory": str(target_dir), "dry_run": dry_run, "moved_count": len(moved), "moved": moved}

    def verify_organize(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="files_relocated")
        if out.get("dry_run"):
            return VerificationResult(verified=True, strategy="dry_run_preview", evidence={"planned": out.get("moved_count", 0)})
        all_present = all(Path(m["to"]).exists() for m in out.get("moved", []))
        return VerificationResult(verified=all_present, strategy="files_relocated", evidence={"moved_count": out.get("moved_count", 0)})

    registry.register(
        ToolSpec(
            name="search_files",
            description="Busca archivos y carpetas recursivamente dentro de una raíz autorizada.",
            risk_level=RiskLevel.R0,
            verification_strategy="filesystem_glob",
            parameters_schema={"root_path": "string", "pattern": "string"},
        ),
        search_files,
        verify_search,
    )
    registry.register(
        ToolSpec(
            name="organize_directory",
            description="Organiza archivos sueltos en subcarpetas por tipo (Documentos, Imagenes, Codigo, Datos, Otros) con modo preview o real.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_organize"],
            reversible=True,
            verification_strategy="files_relocated",
            parameters_schema={"path": "string", "dry_run": "boolean"},
        ),
        organize_directory,
        verify_organize,
    )
