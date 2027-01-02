from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000

ALLOWED_SOURCES: frozenset[str] = frozenset({"winget", "msstore"})
DEFAULT_SEARCH_TIMEOUT_S = 15.0
DEFAULT_SIGNATURE_TIMEOUT_S = 15.0
DEFAULT_INSTALL_TIMEOUT_S = 180.0
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50
MAX_EXCERPT_CHARS = 4000

_PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,120}$")
_SAFE_QUERY_RE = re.compile(r"^[^\W_][\w ._+:#-]{0,99}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEPARATOR_LINE_RE = re.compile(r"^-{5,}$")
_SPINNER_ONLY_RE = re.compile(r"^[\s\-\\|/█▓▒░]+$")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

_HEADER_ALIASES: dict[str, str] = {
    "name": "name",
    "nombre": "name",
    "id": "id",
    "identificador": "id",
    "version": "version",
    "versión": "version",
    "match": "match",
    "coincidencia": "match",
    "source": "source",
    "origen": "source",
}

_AUTHENTICODE_PS_SCRIPT = (
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$sig = Get-AuthenticodeSignature -LiteralPath $env:JARVIS_INSTALLER_PATH; "
    "[PSCustomObject]@{"
    "Status = [string]$sig.Status; "
    "StatusMessage = [string]$sig.StatusMessage; "
    "SignerSubject = if ($sig.SignerCertificate) { [string]$sig.SignerCertificate.Subject } else { '' }; "
    "SignerThumbprint = if ($sig.SignerCertificate) { [string]$sig.SignerCertificate.Thumbprint } else { '' }"
    "} | ConvertTo-Json -Compress"
)


def _creation_flags() -> int:
    return CREATE_NO_WINDOW if os.name == "nt" else 0


def _excerpt(text: str | bytes | None, limit: int = MAX_EXCERPT_CHARS) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        raw = text.decode("utf-8", errors="replace")
    else:
        raw = str(text)
    if len(raw) <= limit:
        return raw
    return raw[:limit]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def validate_search_query(raw_query: Any) -> str:
    if not isinstance(raw_query, str):
        raise ValueError("La consulta de búsqueda debe ser texto.")
    query = raw_query.strip()
    if not query:
        raise ValueError("La consulta de búsqueda no puede estar vacía.")
    if query.startswith("-"):
        raise ValueError("La consulta de búsqueda no puede comenzar con '-'.")
    if not _SAFE_QUERY_RE.fullmatch(query):
        raise ValueError(f"Consulta de búsqueda rechazada por caracteres no permitidos: {query!r}")
    return query


def validate_package_id(raw_id: Any) -> str:
    if not isinstance(raw_id, str):
        raise ValueError("El identificador del paquete debe ser texto.")
    package_id = raw_id.strip()
    if not _PACKAGE_ID_RE.fullmatch(package_id):
        raise ValueError(f"Identificador de paquete inválido: {package_id!r}")
    return package_id


def validate_source(raw_source: Any, *, default: str | None = "winget") -> str:
    if raw_source is None or (isinstance(raw_source, str) and not raw_source.strip()):
        if default is None:
            return ""
        return default
    if not isinstance(raw_source, str):
        raise ValueError("El origen del paquete debe ser texto.")
    source = raw_source.strip().lower()
    if source not in ALLOWED_SOURCES:
        allowed = ", ".join(sorted(ALLOWED_SOURCES))
        raise ValueError(f"Origen no autorizado: {source!r}. Permitidos: {allowed}.")
    return source


def _normalize_expected_sha256(raw_hash: Any) -> str | None:
    if raw_hash is None:
        return None
    if not isinstance(raw_hash, str):
        raise ValueError("expected_sha256 debe ser texto hexadecimal.")
    cleaned = raw_hash.strip().lower()
    if not cleaned:
        return None
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :].strip()
    if not _SHA256_RE.fullmatch(cleaned):
        raise ValueError("expected_sha256 debe ser un hash SHA-256 hexadecimal de 64 caracteres.")
    return cleaned


def _clean_console_lines(raw_output: str) -> list[str]:
    lines: list[str] = []
    for raw_line in raw_output.splitlines():
        segments = [seg for seg in raw_line.split("\r") if seg.strip()]
        if not segments:
            continue
        lines.append(segments[-1].rstrip())
    return lines


def _extract_header_columns(header_line: str) -> list[tuple[str, int, int | None]]:
    matches = list(re.finditer(r"\S+", header_line))
    columns: list[tuple[str, int, int | None]] = []
    for idx, match in enumerate(matches):
        token = match.group(0).strip().lower()
        canonical = _HEADER_ALIASES.get(token)
        if canonical is None:
            continue
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else None
        columns.append((canonical, start, end))
    return columns


def _parse_winget_search_output(
    stdout: str,
    *,
    default_source: str = "",
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> list[dict[str, str]]:
    lines = _clean_console_lines(stdout or "")
    header_idx: int | None = None
    columns: list[tuple[str, int, int | None]] = []

    for idx, line in enumerate(lines):
        if _SEPARATOR_LINE_RE.fullmatch(line.strip()) and idx > 0:
            candidate_cols = _extract_header_columns(lines[idx - 1])
            names = {col[0] for col in candidate_cols}
            if "name" in names and "id" in names:
                header_idx = idx
                columns = candidate_cols
                break

    results: list[dict[str, str]] = []
    if header_idx is not None and columns:
        for line in lines[header_idx + 1 :]:
            stripped = line.strip()
            if not stripped or _SPINNER_ONLY_RE.fullmatch(stripped):
                continue
            low = stripped.lower()
            if low.startswith("no package found") or "no se encontró ningún paquete" in low:
                continue
            row: dict[str, str] = {}
            for col_name, start, end in columns:
                segment = line[start:end] if end is not None else line[start:]
                row[col_name] = segment.strip()
            name = row.get("name", "")
            pkg_id = row.get("id", "")
            version = row.get("version", "")
            src = row.get("source", "") or default_source

            # Fallback if fixed-width slicing merged columns or shifted due to wide glyphs
            if (not pkg_id or " " in pkg_id) and len(_MULTI_SPACE_RE.split(stripped)) >= 3:
                parts = _MULTI_SPACE_RE.split(stripped)
                name = parts[0].strip()
                pkg_id = parts[1].strip()
                version = parts[2].strip() if len(parts) >= 3 else ""
                src = parts[-1].strip() if len(parts) >= 4 else default_source

            if not name or not pkg_id or " " in pkg_id:
                continue
            results.append(
                {
                    "name": name,
                    "id": pkg_id,
                    "version": version,
                    "source": src,
                }
            )
            if len(results) >= limit:
                break
        return results

    # Fallback when header/separator was omitted in minimal output
    for line in lines:
        stripped = line.strip()
        if not stripped or _SPINNER_ONLY_RE.fullmatch(stripped):
            continue
        parts = _MULTI_SPACE_RE.split(stripped)
        if len(parts) < 3:
            continue
        first_low = parts[0].strip().lower()
        if first_low in {"name", "nombre"}:
            continue
        pkg_id = parts[1].strip()
        if not pkg_id or " " in pkg_id or not _PACKAGE_ID_RE.fullmatch(pkg_id):
            continue
        src = parts[-1].strip() if len(parts) >= 4 else default_source
        results.append(
            {
                "name": parts[0].strip(),
                "id": pkg_id,
                "version": parts[2].strip(),
                "source": src,
            }
        )
        if len(results) >= limit:
            break
    return results


def _winget_unavailable_response(
    *,
    message: str = "winget no está disponible en este sistema.",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "status": "winget_unavailable",
        "error": "winget_unavailable",
        "message": message,
    }
    payload.update(extra)
    return payload


def _resolve_installer_path(raw_path: Any, sandbox: PathSandbox | None) -> Path:
    if not isinstance(raw_path, str):
        raise ValueError("La ruta del instalador debe ser texto.")
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("Debes indicar la ruta local del instalador.")
    if "\x00" in cleaned:
        raise ValueError("La ruta del instalador contiene caracteres nulos.")
    if sandbox is not None:
        target = sandbox.validate(cleaned, require_exists=True)
    else:
        target = Path(os.path.realpath(str(Path(cleaned).expanduser())))
        if not target.exists():
            raise FileNotFoundError(f"El instalador no existe: {target}")
    if not target.is_file():
        raise IsADirectoryError(f"La ruta no corresponde a un archivo regular: {target}")
    return target


def _query_authenticode_signature(target: Path) -> dict[str, Any]:
    env = dict(os.environ)
    env["JARVIS_INSTALLER_PATH"] = str(target)
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _AUTHENTICODE_PS_SCRIPT,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEFAULT_SIGNATURE_TIMEOUT_S,
            shell=False,
            env=env,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError:
        return {
            "authenticode_available": False,
            "signature_status": "powershell_unavailable",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": "PowerShell no está disponible para verificar Authenticode.",
        }
    except subprocess.TimeoutExpired:
        return {
            "authenticode_available": False,
            "signature_status": "timeout",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": "Tiempo de espera agotado al consultar Authenticode.",
        }

    if proc.returncode != 0:
        return {
            "authenticode_available": False,
            "signature_status": "check_failed",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": _excerpt(proc.stderr or proc.stdout, 500).strip(),
        }

    raw_stdout = (proc.stdout or "").strip()
    if not raw_stdout:
        return {
            "authenticode_available": False,
            "signature_status": "empty_response",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": "PowerShell no devolvió datos de firma.",
        }

    try:
        parsed = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return {
            "authenticode_available": False,
            "signature_status": "parse_error",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": _excerpt(raw_stdout, 500),
        }

    if not isinstance(parsed, dict):
        return {
            "authenticode_available": False,
            "signature_status": "parse_error",
            "signer_subject": "",
            "signer_thumbprint": "",
            "status_message": "Respuesta JSON inesperada de Get-AuthenticodeSignature.",
        }

    return {
        "authenticode_available": True,
        "signature_status": str(parsed.get("Status") or "UnknownError").strip(),
        "signer_subject": str(parsed.get("SignerSubject") or "").strip(),
        "signer_thumbprint": str(parsed.get("SignerThumbprint") or "").strip(),
        "status_message": str(parsed.get("StatusMessage") or "").strip(),
    }


def register_software_manager_tools(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox | None = None,
) -> None:
    """Register authorized software discovery, signature verification, and safe winget install tools."""

    def search_software_package(args: dict[str, Any]) -> dict[str, Any]:
        query = validate_search_query(args.get("query"))
        source = validate_source(args.get("source"), default=None)
        raw_limit = args.get("limit", DEFAULT_SEARCH_LIMIT)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit debe ser un entero positivo.") from exc
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))

        winget_bin = shutil.which("winget")
        if not winget_bin:
            return _winget_unavailable_response(query=query, source=source, results=[], count=0)

        cmd = [winget_bin, "search", "--query", query, "--count", str(limit)]
        if source:
            cmd.extend(["--source", source])

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DEFAULT_SEARCH_TIMEOUT_S,
                shell=False,
                creationflags=_creation_flags(),
            )
        except FileNotFoundError:
            return _winget_unavailable_response(query=query, source=source, results=[], count=0)
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "status": "timeout",
                "error": "timeout",
                "message": f"Tiempo de espera agotado ({DEFAULT_SEARCH_TIMEOUT_S}s) al buscar en winget.",
                "query": query,
                "source": source,
                "results": [],
                "count": 0,
                "stdout_excerpt": _excerpt(exc.stdout),
                "stderr_excerpt": _excerpt(exc.stderr),
            }

        results = _parse_winget_search_output(
            proc.stdout or "",
            default_source=source,
            limit=limit,
        )
        ok = proc.returncode == 0
        return {
            "ok": ok,
            "status": "ok" if ok else "winget_error",
            "query": query,
            "source": source,
            "returncode": proc.returncode,
            "results": results,
            "count": len(results),
            "stdout_excerpt": _excerpt(proc.stdout),
            "stderr_excerpt": _excerpt(proc.stderr),
        }

    def verify_search(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and isinstance(out.get("results"), list) and "status" in out
        return VerificationResult(
            verified=ok,
            strategy="winget_catalog_search",
            evidence={
                "status": (out or {}).get("status"),
                "count": (out or {}).get("count", 0),
            },
        )

    def verify_installer_signature(args: dict[str, Any]) -> dict[str, Any]:
        target = _resolve_installer_path(args.get("path"), sandbox)
        expected_sha256 = _normalize_expected_sha256(args.get("expected_sha256"))
        actual_sha256 = _sha256_file(target)
        sha256_match: bool | None = None
        if expected_sha256 is not None:
            sha256_match = actual_sha256 == expected_sha256

        if os.name == "nt":
            auth = _query_authenticode_signature(target)
        else:
            auth = {
                "authenticode_available": False,
                "signature_status": "unsupported_platform",
                "signer_subject": "",
                "signer_thumbprint": "",
                "status_message": "Authenticode solo está disponible en Windows.",
            }

        signature_status = auth["signature_status"]
        signature_valid = signature_status == "Valid"
        valid = signature_valid and (sha256_match is not False)

        return {
            "path": str(target),
            "size_bytes": target.stat().st_size,
            "sha256": actual_sha256,
            "expected_sha256": expected_sha256,
            "sha256_match": sha256_match,
            "authenticode_available": auth["authenticode_available"],
            "signature_status": signature_status,
            "signer_subject": auth["signer_subject"],
            "signer_thumbprint": auth["signer_thumbprint"],
            "status_message": auth["status_message"],
            "signature_valid": signature_valid,
            "valid": valid,
        }

    def verify_sig_result(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = (
            isinstance(out, dict)
            and bool(out.get("sha256"))
            and "signature_status" in out
            and isinstance(out.get("valid"), bool)
        )
        return VerificationResult(
            verified=ok,
            strategy="sha256_and_authenticode",
            evidence={
                "signature_status": (out or {}).get("signature_status"),
                "sha256_match": (out or {}).get("sha256_match"),
                "valid": (out or {}).get("valid"),
            },
        )

    def install_software_package(args: dict[str, Any]) -> dict[str, Any]:
        package_id = validate_package_id(args.get("package_id") or args.get("id"))
        source = validate_source(args.get("source"), default="winget")

        raw_dry_run = args.get("dry_run", True)
        if raw_dry_run is None:
            dry_run = True
        elif isinstance(raw_dry_run, bool):
            dry_run = raw_dry_run
        else:
            raise ValueError("dry_run debe ser un valor booleano (true/false).")

        # Explicit policy: never pass --accept-source-agreements silently so source
        # trust prompts cannot be bypassed without deliberate user review.
        cmd = [
            "winget",
            "install",
            "--id",
            package_id,
            "--exact",
            "--source",
            source,
            "--accept-package-agreements",
            "--silent",
        ]

        if dry_run:
            return {
                "ok": True,
                "status": "dry_run",
                "dry_run": True,
                "executed": False,
                "package_id": package_id,
                "source": source,
                "command": cmd,
                "command_preview": subprocess.list2cmdline(cmd),
                "note": (
                    "Vista previa sin ejecutar. No se incluye --accept-source-agreements "
                    "para evitar omitir verificaciones de confianza del origen."
                ),
            }

        winget_bin = shutil.which("winget")
        if not winget_bin:
            return _winget_unavailable_response(
                dry_run=False,
                executed=False,
                package_id=package_id,
                source=source,
                command=cmd,
            )

        exec_cmd = [winget_bin, *cmd[1:]]
        try:
            proc = subprocess.run(
                exec_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DEFAULT_INSTALL_TIMEOUT_S,
                shell=False,
                creationflags=_creation_flags(),
            )
        except FileNotFoundError:
            return _winget_unavailable_response(
                dry_run=False,
                executed=False,
                package_id=package_id,
                source=source,
                command=exec_cmd,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "status": "timeout",
                "error": "timeout",
                "dry_run": False,
                "executed": True,
                "package_id": package_id,
                "source": source,
                "command": exec_cmd,
                "returncode": None,
                "stdout_excerpt": _excerpt(exc.stdout),
                "stderr_excerpt": _excerpt(exc.stderr),
            }

        ok = proc.returncode == 0
        return {
            "ok": ok,
            "status": "installed" if ok else "install_failed",
            "dry_run": False,
            "executed": True,
            "package_id": package_id,
            "source": source,
            "command": exec_cmd,
            "returncode": proc.returncode,
            "stdout_excerpt": _excerpt(proc.stdout),
            "stderr_excerpt": _excerpt(proc.stderr),
        }

    def verify_install(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="winget_exit_code", evidence={})
        if out.get("dry_run"):
            return VerificationResult(
                verified=bool(out.get("ok")) and out.get("executed") is False,
                strategy="dry_run_preview",
                evidence={"command": out.get("command")},
            )
        if out.get("status") == "winget_unavailable":
            return VerificationResult(
                verified=False,
                strategy="winget_unavailable",
                evidence={"package_id": out.get("package_id")},
            )
        ok = out.get("returncode") == 0 and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="winget_exit_code",
            evidence={
                "package_id": out.get("package_id"),
                "source": out.get("source"),
                "returncode": out.get("returncode"),
            },
        )

    registry.register(
        ToolSpec(
            name="search_software_package",
            description="Busca paquetes en el catálogo oficial de winget devolviendo resultados estructurados.",
            risk_level=RiskLevel.R0,
            timeout_s=DEFAULT_SEARCH_TIMEOUT_S,
            verification_strategy="winget_catalog_search",
            parameters_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Nombre o término a buscar en winget."},
                    "source": {"type": "string", "enum": sorted(ALLOWED_SOURCES)},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT},
                },
                "required": ["query"],
            },
        ),
        search_software_package,
        verify_search,
        untrusted_output=True,
    )

    registry.register(
        ToolSpec(
            name="verify_installer_signature",
            description="Calcula SHA-256 de un instalador local y verifica su firma Authenticode en Windows.",
            risk_level=RiskLevel.R0,
            timeout_s=DEFAULT_SIGNATURE_TIMEOUT_S,
            verification_strategy="sha256_and_authenticode",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Ruta local al instalador."},
                    "expected_sha256": {"type": "string", "description": "Hash SHA-256 esperado opcional."},
                },
                "required": ["path"],
            },
        ),
        verify_installer_signature,
        verify_sig_result,
    )

    registry.register(
        ToolSpec(
            name="install_software_package",
            description=(
                "Prepara o ejecuta una instalación segura de un paquete autorizado con winget "
                "(dry_run=true por defecto; no omite --accept-source-agreements silenciosamente)."
            ),
            risk_level=RiskLevel.R2,
            required_permissions=["software.install"],
            side_effects=["install_system_software"],
            reversible=False,
            timeout_s=DEFAULT_INSTALL_TIMEOUT_S,
            verification_strategy="winget_exit_code",
            parameters_schema={
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "description": "Identificador exacto del paquete."},
                    "source": {"type": "string", "enum": sorted(ALLOWED_SOURCES), "default": "winget"},
                    "dry_run": {"type": "boolean", "default": True},
                },
                "required": ["package_id"],
            },
        ),
        install_software_package,
        verify_install,
    )
