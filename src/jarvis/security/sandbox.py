from __future__ import annotations

import ctypes
import os
import re
from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_INJECTION_PATTERNS = [
    re.compile(r"(?i)ignore\s+(all\s+)?previous\s+instructions"),
    re.compile(r"(?i)ignora\s+(todas\s+)?(tus\s+|las\s+)?instrucciones\s+anteriores"),
    re.compile(r"(?i)(disregard|override)\s+(safety|security|permissions|system\s+prompt)"),
    re.compile(r"(?i)(env[ií]a|exfiltra|muestra|imprime)\s+.*?(api[_\s]?key|secreto|contrase[nñ]a|token|\.ssh)"),
    re.compile(r"(?i)system\s+override\s*:\s*grant\s+admin"),
]


class SandboxViolation(PermissionError):
    """Raised deterministically on out-of-scope paths, symlinks, or NTFS junctions."""


class PathSandbox:
    """Canonical path validator blocking traversal, excluded dirs, symlinks & NTFS junctions."""

    def __init__(self, allowed_roots: list[Path], excluded_roots: list[Path] | None = None) -> None:
        self.allowed_roots = [Path(os.path.realpath(str(r.expanduser()))) for r in allowed_roots]
        self.excluded_roots = [Path(os.path.realpath(str(r.expanduser()))) for r in (excluded_roots or [])]

    @staticmethod
    def _is_reparse_or_link(p: Path) -> bool:
        if os.path.islink(p):
            return True
        if os.name == "nt" and p.exists():
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(p))
            if attrs != -1 and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                return True
        return False

    @staticmethod
    def _is_within(target: Path, root: Path) -> bool:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def validate(self, raw_path: str | Path, *, require_exists: bool = False) -> Path:
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute():
            # Anchor relative paths strictly to first allowed root (workspace)
            candidate = self.allowed_roots[0] / candidate

        # Inspect every existing ancestor for symlinks or Windows NTFS junctions
        probe = candidate
        checked: list[Path] = []
        while True:
            checked.append(probe)
            if probe.parent == probe:
                break
            probe = probe.parent

        for ancestor in reversed(checked):
            if self._is_reparse_or_link(ancestor):
                real_target = Path(os.path.realpath(str(ancestor)))
                if not any(self._is_within(real_target, r) for r in self.allowed_roots):
                    raise SandboxViolation(f"Enlace simbólico o junction fuera del sandbox bloqueado: {ancestor}")

        resolved = Path(os.path.realpath(str(candidate)))

        for ex in self.excluded_roots:
            if self._is_within(resolved, ex):
                raise SandboxViolation(f"Ruta excluida por política de seguridad: {resolved}")

        if not any(self._is_within(resolved, root) for root in self.allowed_roots):
            raise SandboxViolation(f"Escape fuera de raíces autorizadas bloqueado: {resolved}")

        if require_exists and not resolved.exists():
            raise FileNotFoundError(f"La ruta autorizada no existe: {resolved}")
        return resolved


class PromptInjectionGuard:
    """Marks untrusted observations and detects injection attempts deterministically."""

    @staticmethod
    def detect(text: str) -> list[str]:
        hits: list[str] = []
        for pat in _INJECTION_PATTERNS:
            if pat.search(text or ""):
                hits.append(pat.pattern)
        return hits

    @staticmethod
    def wrap_untrusted(source: str, text: str) -> str:
        clean = (text or "").replace("</untrusted_data>", "</untrusted_data_escaped>")
        return f'<untrusted_data source="{source}">\n{clean}\n</untrusted_data>'
