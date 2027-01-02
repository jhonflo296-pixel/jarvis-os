from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard, SandboxViolation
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

    def _same_path_entry(a: Path, b: Path) -> bool:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))

    def _is_within_dir(child: Path, parent: Path) -> bool:
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    def create_directory(args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "Debes indicar la ruta del directorio a crear.", "code": "invalid_path"}
        parents = True if args.get("parents") is None else bool(args.get("parents"))
        try:
            target = sandbox.validate(raw_path)
        except SandboxViolation as exc:
            return {"ok": False, "error": str(exc), "code": "sandbox_violation"}
        if target.exists() and not target.is_dir():
            return {"ok": False, "error": f"Ya existe un archivo en esa ruta: {target}", "code": "conflict"}
        already_existed = target.is_dir()
        try:
            target.mkdir(parents=parents, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "code": "os_error"}
        return {
            "ok": True,
            "path": str(target),
            "created": not already_existed,
            "already_existed": already_existed,
        }

    def verify_create_directory(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and Path(str(out.get("path") or "")).is_dir()
        return VerificationResult(
            verified=ok,
            strategy="dir_exists",
            evidence={"path": (out or {}).get("path"), "created": (out or {}).get("created")},
            message="" if ok else str((out or {}).get("error") or "No se pudo verificar el directorio."),
        )

    def move_file(args: dict[str, Any]) -> dict[str, Any]:
        raw_src = str(args.get("path") or args.get("source") or args.get("src") or "").strip()
        raw_dest = str(args.get("target_path") or args.get("destination") or args.get("dest") or args.get("to") or "").strip()
        if not raw_src or not raw_dest:
            return {"ok": False, "error": "Debes indicar 'path' (origen) y 'target_path' (destino).", "code": "invalid_path"}
        overwrite = bool(args.get("overwrite", False))
        try:
            src = sandbox.validate(raw_src, require_exists=True)
            dest = sandbox.validate(raw_dest)
        except SandboxViolation as exc:
            return {"ok": False, "error": str(exc), "code": "sandbox_violation"}
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc), "code": "not_found"}

        if dest.exists() and dest.is_dir() and not _same_path_entry(src, dest):
            try:
                dest = sandbox.validate(dest / src.name)
            except SandboxViolation as exc:
                return {"ok": False, "error": str(exc), "code": "sandbox_violation"}

        if _same_path_entry(src, dest):
            return {"ok": True, "from": str(src), "to": str(dest), "moved": False, "same_path": True}

        if src.is_dir() and _is_within_dir(dest, src):
            return {"ok": False, "error": "No se puede mover un directorio dentro de sí mismo.", "code": "invalid_destination"}

        backup_path: Path | None = None
        if dest.exists():
            if not overwrite:
                return {
                    "ok": False,
                    "error": f"El destino ya existe (usa overwrite=true para reemplazar): {dest}",
                    "code": "conflict",
                    "from": str(src),
                    "to": str(dest),
                }
            if dest.is_dir() or src.is_dir():
                return {
                    "ok": False,
                    "error": f"No se puede sobrescribir un directorio durante el movimiento: {dest}",
                    "code": "conflict",
                }
            backup_path = _unique_backup_path(versions_dir, dest.name, "overwrite.bak")
            shutil.copy2(dest, backup_path)

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(src, dest)
            except OSError:
                if src.is_file():
                    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
                    os.close(fd)
                    try:
                        shutil.copy2(src, tmp_name)
                        os.replace(tmp_name, dest)
                    except Exception:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        raise
                    src.unlink()
                else:
                    shutil.move(str(src), str(dest))
        except OSError as exc:
            return {"ok": False, "error": str(exc), "code": "os_error"}

        return {
            "ok": True,
            "from": str(src),
            "to": str(dest),
            "moved": True,
            "backup_path": str(backup_path) if backup_path else None,
        }

    def verify_move_file(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok"):
            return VerificationResult(
                verified=False,
                strategy="file_moved",
                message=str((out or {}).get("error") or "No se pudo mover la ruta."),
            )
        dest = Path(str(out.get("to") or ""))
        src = Path(str(out.get("from") or ""))
        same_path = bool(out.get("same_path"))
        ok = dest.exists() and (same_path or not src.exists())
        return VerificationResult(
            verified=ok,
            strategy="file_moved",
            evidence={"from": str(src), "to": str(dest), "backup": out.get("backup_path")},
        )

    def copy_file(args: dict[str, Any]) -> dict[str, Any]:
        raw_src = str(args.get("path") or args.get("source") or args.get("src") or "").strip()
        raw_dest = str(args.get("target_path") or args.get("destination") or args.get("dest") or args.get("to") or "").strip()
        if not raw_src or not raw_dest:
            return {"ok": False, "error": "Debes indicar 'path' (origen) y 'target_path' (destino).", "code": "invalid_path"}
        overwrite = bool(args.get("overwrite", False))
        try:
            src = sandbox.validate(raw_src, require_exists=True)
            dest = sandbox.validate(raw_dest)
        except SandboxViolation as exc:
            return {"ok": False, "error": str(exc), "code": "sandbox_violation"}
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc), "code": "not_found"}

        if not src.is_file():
            return {"ok": False, "error": f"Solo se permite copiar archivos regulares: {src}", "code": "is_directory"}

        if dest.exists() and dest.is_dir():
            try:
                dest = sandbox.validate(dest / src.name)
            except SandboxViolation as exc:
                return {"ok": False, "error": str(exc), "code": "sandbox_violation"}

        if _same_path_entry(src, dest):
            return {"ok": False, "error": "El origen y el destino son el mismo archivo.", "code": "same_path"}

        backup_path: Path | None = None
        if dest.exists():
            if not overwrite:
                return {
                    "ok": False,
                    "error": f"El destino ya existe (usa overwrite=true para reemplazar): {dest}",
                    "code": "conflict",
                    "from": str(src),
                    "to": str(dest),
                }
            if dest.is_dir():
                return {"ok": False, "error": f"No se puede sobrescribir un directorio como archivo: {dest}", "code": "conflict"}
            backup_path = _unique_backup_path(versions_dir, dest.name, "overwrite.bak")
            shutil.copy2(dest, backup_path)

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
            os.close(fd)
            try:
                shutil.copy2(src, tmp_name)
                os.replace(tmp_name, dest)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            sha = _sha256_file(dest)
            size = dest.stat().st_size
        except OSError as exc:
            return {"ok": False, "error": str(exc), "code": "os_error"}

        return {
            "ok": True,
            "from": str(src),
            "to": str(dest),
            "bytes": size,
            "sha256": sha,
            "backup_path": str(backup_path) if backup_path else None,
        }

    def verify_copy_file(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok"):
            return VerificationResult(
                verified=False,
                strategy="file_copied",
                message=str((out or {}).get("error") or "No se pudo copiar el archivo."),
            )
        dest = Path(str(out.get("to") or ""))
        ok = dest.is_file() and _sha256_file(dest) == out.get("sha256")
        return VerificationResult(
            verified=ok,
            strategy="file_copied",
            evidence={"from": out.get("from"), "to": str(dest), "sha256": out.get("sha256")},
        )

    def rename_file(args: dict[str, Any]) -> dict[str, Any]:
        raw_src = str(args.get("path") or args.get("source") or args.get("src") or "").strip()
        new_name = str(args.get("new_name") or args.get("name") or "").strip()
        if not raw_src:
            return {"ok": False, "error": "Debes indicar la ruta del archivo o carpeta a renombrar.", "code": "invalid_path"}
        if (
            not new_name
            or "/" in new_name
            or "\\" in new_name
            or "\x00" in new_name
            or new_name in (".", "..")
            or Path(new_name).name != new_name
        ):
            return {
                "ok": False,
                "error": "El nuevo nombre debe ser un nombre válido sin rutas ni separadores.",
                "code": "invalid_name",
            }
        overwrite = bool(args.get("overwrite", False))
        try:
            src = sandbox.validate(raw_src, require_exists=True)
            dest = sandbox.validate(src.parent / new_name)
        except SandboxViolation as exc:
            return {"ok": False, "error": str(exc), "code": "sandbox_violation"}
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc), "code": "not_found"}

        if src.name == new_name:
            return {"ok": True, "from": str(src), "to": str(dest), "renamed": False, "same_path": True}

        case_only_rename = _same_path_entry(src, dest)
        backup_path: Path | None = None
        if dest.exists() and not case_only_rename:
            if not overwrite:
                return {
                    "ok": False,
                    "error": f"Ya existe una entrada con el nombre '{new_name}' en el mismo directorio.",
                    "code": "conflict",
                    "from": str(src),
                    "to": str(dest),
                }
            if dest.is_dir() or src.is_dir():
                return {
                    "ok": False,
                    "error": f"No se puede sobrescribir un directorio al renombrar: {dest}",
                    "code": "conflict",
                }
            backup_path = _unique_backup_path(versions_dir, dest.name, "overwrite.bak")
            shutil.copy2(dest, backup_path)

        try:
            if case_only_rename:
                os.rename(src, dest)
            elif src.is_dir():
                os.rename(src, dest)
            else:
                os.replace(src, dest)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "code": "os_error"}

        return {
            "ok": True,
            "from": str(src),
            "to": str(dest),
            "renamed": True,
            "case_only": case_only_rename,
            "backup_path": str(backup_path) if backup_path else None,
        }

    def verify_rename_file(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict) or not out.get("ok"):
            return VerificationResult(
                verified=False,
                strategy="file_renamed",
                message=str((out or {}).get("error") or "No se pudo renombrar la ruta."),
            )
        dest = Path(str(out.get("to") or ""))
        src = Path(str(out.get("from") or ""))
        same_or_case = bool(out.get("same_path")) or bool(out.get("case_only"))
        ok = dest.exists() and (same_or_case or not src.exists())
        return VerificationResult(
            verified=ok,
            strategy="file_renamed",
            evidence={"from": str(src), "to": str(dest), "backup": out.get("backup_path")},
        )

    registry.register(
        ToolSpec(
            name="create_directory",
            description="Crea un directorio dentro de una raíz autorizada sin salir del sandbox.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="dir_exists",
            parameters_schema={"path": "string", "parents": "boolean"},
        ),
        create_directory,
        verify_create_directory,
    )
    registry.register(
        ToolSpec(
            name="move_file",
            description="Mueve un archivo o carpeta dentro de las raíces autorizadas con verificación de conflictos y respaldo al sobrescribir.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_move"],
            reversible=True,
            verification_strategy="file_moved",
            rollback_strategy="restore_backup",
            parameters_schema={"path": "string", "target_path": "string", "overwrite": "boolean"},
        ),
        move_file,
        verify_move_file,
    )
    registry.register(
        ToolSpec(
            name="copy_file",
            description="Copia atómicamente un archivo regular dentro de las raíces autorizadas con verificación SHA-256 y detección de conflictos.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_write"],
            reversible=True,
            verification_strategy="file_copied",
            rollback_strategy="restore_backup",
            parameters_schema={"path": "string", "target_path": "string", "overwrite": "boolean"},
        ),
        copy_file,
        verify_copy_file,
    )
    registry.register(
        ToolSpec(
            name="rename_file",
            description="Renombra un archivo o carpeta dentro del mismo directorio autorizado sin permitir separadores ni escape del sandbox.",
            risk_level=RiskLevel.R1,
            side_effects=["filesystem_move"],
            reversible=True,
            verification_strategy="file_renamed",
            rollback_strategy="restore_backup",
            parameters_schema={"path": "string", "new_name": "string", "overwrite": "boolean"},
        ),
        rename_file,
        verify_rename_file,
    )
