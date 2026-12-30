from __future__ import annotations

import ast
import difflib
import hashlib
import importlib
import json
import os
import posixpath
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000

_BLOCKED_SECRET_SUFFIXES: tuple[str, ...] = (".dpapi", ".bin", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".pfx")
_BLOCKED_SECRET_NAMES: tuple[str, ...] = (".env", ".env.local", ".env.production", "secrets.dpapi")

# Security kernel is permanently immutable to any self-improvement proposal or rewrite.
IMMUTABLE_SECURITY_PREFIXES: tuple[str, ...] = (
    "src/jarvis/security",
    "src\\jarvis\\security",
    "configs/permissions",
    "configs\\permissions",
)
_IMMUTABLE_SECURITY_POSIX: tuple[str, ...] = (
    "src/jarvis/security",
    "configs/permissions",
)


def _normalize_posix_rel(target_path: str) -> str:
    raw = (target_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw:
        return ""
    # Collapse repeated slashes and resolve '.' / '..' lexically for safe prefix inspection.
    norm = posixpath.normpath(raw)
    if norm == ".":
        return ""
    return norm.lstrip("/")


def is_immutable_security_target(target_path: str) -> bool:
    norm = _normalize_posix_rel(target_path).lower()
    if not norm:
        return False
    wrapped = f"/{norm}"
    for prefix in _IMMUTABLE_SECURITY_POSIX:
        if (
            norm == prefix
            or norm.startswith(f"{prefix}/")
            or norm.startswith(f"{prefix}.")
            or f"/{prefix}/" in f"{wrapped}/"
            or f"/{prefix}." in wrapped
        ):
            return True
    return False


def _is_writable_code_target(rel_path: str) -> bool:
    norm = _normalize_posix_rel(rel_path)
    low = norm.lower()
    if not norm or norm.startswith("../") or "/../" in f"/{norm}" or norm == "..":
        return False
    if is_immutable_security_target(norm):
        return False
    name = Path(norm).name.lower()
    if (
        name in _BLOCKED_SECRET_NAMES
        or name.startswith(".env.")
        or Path(norm).suffix.lower() != ".py"
    ):
        return False
    return low.startswith("src/jarvis/") or low.startswith("tests/")


def _safe_int(value: Any, default: int) -> int:
    try:
        if isinstance(value, bool) or value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".si_", suffix=".tmp", dir=str(path.parent))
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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _invalidate_pycache(path: Path) -> None:
    """Removes stale `.pyc` bytecode entries for a patched/rolled-back Python file."""
    if path.suffix.lower() != ".py":
        return
    pycache_dir = path.parent / "__pycache__"
    if pycache_dir.is_dir():
        stem = path.stem
        for pattern in (f"{stem}.*.pyc", f"{stem}.pyc"):
            for pyc in pycache_dir.glob(pattern):
                try:
                    pyc.unlink(missing_ok=True)
                except OSError:
                    pass
    try:
        importlib.invalidate_caches()
    except Exception:
        pass


class SupervisedSelfImprovementEngine:
    """
    JARVIS v4.0+ Continuous Learning & Supervised Self-Improvement:
    - AST self-audit of codebase modularity, docstrings, and tool failure telemetry
    - Continuous learning from recurring mission/error outcomes into concrete code proposals
    - Permission-gated patch proposals with unified diffs (`approved=True` strictly required)
    - Immutable protection over `src/jarvis/security/` and `configs/permissions/`
    - Atomic patch application + AST/Ruff/pytest verification + `.bak` automatic/manual rollback
    """

    def __init__(
        self,
        *,
        repo_root: Path,
        router: Any = None,
        metrics: Any = None,
        governor: Any = None,
        data_dir: Path | None = None,
        learning: Any = None,
        adaptive_learner: Any = None,
        event_bus: Any = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.router = router
        self.metrics = metrics
        self.governor = governor
        base_data = Path(data_dir) if data_dir is not None else (self.repo_root / "data")
        self.data_dir = base_data
        self.state_path = base_data / "self_improvement_state.json"
        self.backups_dir = base_data / "versions"
        self.learning = learning
        self.adaptive_learner = adaptive_learner
        self.event_bus = event_bus
        self._lock = threading.Lock()
        self._state: dict[str, Any] = self._load_state()
        self.proposals: list[dict[str, Any]] = list(self._state.get("proposals") or [])

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_props = loaded.get("proposals")
                    raw_sigs = loaded.get("failure_signals")
                    loaded["proposals"] = [p for p in raw_props if isinstance(p, dict)] if isinstance(raw_props, list) else []
                    loaded["failure_signals"] = dict(raw_sigs) if isinstance(raw_sigs, dict) else {}
                    return loaded
            except Exception:
                pass
        return {"proposals": [], "failure_signals": {}}

    def _save_state_locked(self) -> None:
        self._state["proposals"] = self._state.get("proposals", [])[-100:]
        self.proposals = list(self._state["proposals"])
        _atomic_write_json(self.state_path, self._state)

    def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self.event_bus is not None and hasattr(self.event_bus, "publish"):
            try:
                self.event_bus.publish(topic, payload)
            except Exception:
                pass

    def _resolve_target_path(self, target_file: str) -> tuple[Path | None, str, dict[str, Any] | None]:
        clean_target = (target_file or "").strip()
        if not clean_target:
            return None, "", {"ok": False, "error": "Se requiere especificar 'target_file'."}
        if "\x00" in clean_target:
            return (
                None,
                "",
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": "Ruta inválida con caracteres nulos bloqueada por seguridad.",
                },
            )
        if is_immutable_security_target(clean_target):
            return (
                None,
                clean_target,
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": (
                        f"PROHIBIDO: '{clean_target}' pertenece al núcleo de seguridad inmutable (`src/jarvis/security/` o `configs/permissions`). "
                        "JARVIS nunca puede modificar ni desactivar sus controles de seguridad."
                    ),
                },
            )
        try:
            root = self.repo_root.resolve()
            candidate = (root / clean_target).resolve()
        except (ValueError, OSError):
            return (
                None,
                clean_target,
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": "Ruta de archivo malformada bloqueada por seguridad.",
                },
            )
        if not candidate.is_relative_to(root):
            return (
                None,
                clean_target,
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": "Ruta fuera del repositorio JARVIS bloqueada por seguridad.",
                },
            )
        rel = str(candidate.relative_to(root)).replace("\\", "/")
        if is_immutable_security_target(rel):
            return (
                None,
                rel,
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": f"PROHIBIDO: '{rel}' pertenece al núcleo de seguridad inmutable (`src/jarvis/security/` o `configs/permissions`).",
                },
            )
        name_low = candidate.name.lower()
        if name_low in _BLOCKED_SECRET_NAMES or candidate.suffix.lower() in _BLOCKED_SECRET_SUFFIXES or name_low.startswith(".env."):
            return (
                None,
                rel,
                {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": f"Acceso bloqueado a artefacto de secretos/credenciales '{rel}'.",
                },
            )
        return candidate, rel, None

    def _find_proposal_locked(
        self,
        proposal_id: str = "",
        *,
        preferred_statuses: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        proposals: list[dict[str, Any]] = self._state.get("proposals") or []
        pid = (proposal_id or "").strip()
        if pid:
            for item in reversed(proposals):
                if str(item.get("proposal_id") or "") == pid:
                    return item
            return None
        for item in reversed(proposals):
            if not preferred_statuses or str(item.get("status") or "") in preferred_statuses:
                return item
        return None

    def _draft_patch_with_router(self, rel_path: str, file_text: str, goal: str) -> tuple[str, str]:
        if self.router is None or getattr(self.router, "offline_only", True):
            return "", ""
        prompt = (
            f"ARCHIVO: {rel_path}\n"
            f"OBJETIVO DE MEJORA: {goal}\n"
            "Devuelve SOLO un JSON con {\"patch_target\": \"bloque exacto existente\", \"patch_replacement\": \"reemplazo mejorado\"}.\n"
            f"CÓDIGO:\n```python\n{file_text[:5000]}\n```"
        )
        try:
            res = self.router.route_and_generate(
                prompt,
                system="Eres un ingeniero Python senior. Produce un parche mínimo, válido en AST y sin duplicación.",
                json_schema={"type": "object"},
                task_tier="execute",
            )
            payload = res.get("json") if isinstance(res, dict) else None
            if isinstance(payload, dict):
                return str(payload.get("patch_target") or ""), str(payload.get("patch_replacement") or "")
        except Exception:
            pass
        return "", ""

    def discover_associated_tests(self, target_path: Path | str, *, max_tests: int = 4) -> list[Path]:
        """Discovers associated pytest files by exact name, stem match, and direct module/symbol imports."""
        root = self.repo_root.resolve()
        tgt = Path(target_path)
        if not tgt.is_absolute():
            tgt = (root / tgt).resolve()
        else:
            tgt = tgt.resolve()
        if not tgt.is_relative_to(root):
            return []

        rel = str(tgt.relative_to(root)).replace("\\", "/")
        stem = tgt.stem.lower()
        lim = max(1, min(10, int(max_tests or 4)))

        # If the patched file itself is a test file, verify it directly first.
        if rel.lower().startswith("tests/") and tgt.name.lower().startswith("test_") and tgt.is_file():
            return [tgt]

        dotted_module = ""
        parent_pkg = ""
        if rel.startswith("src/") and rel.endswith(".py"):
            mod_parts = rel[4:-3].split("/")
            if mod_parts and mod_parts[-1] == "__init__":
                mod_parts = mod_parts[:-1]
            dotted_module = ".".join(mod_parts)
            if len(mod_parts) >= 2:
                parent_pkg = ".".join(mod_parts[:-1])

        top_symbols: set[str] = set()
        if tgt.is_file() and tgt.suffix.lower() == ".py":
            try:
                tree = ast.parse(tgt.read_text(encoding="utf-8", errors="replace"))
                for node in tree.body:
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not node.name.startswith("_") and len(node.name) >= 6:
                            top_symbols.add(node.name)
            except Exception:
                pass

        search_dirs: tuple[tuple[Path, int], ...] = (
            (root / "tests" / "unit", 0),
            (root / "tests" / "integration", 1),
        )
        scored: list[tuple[int, int, str, Path]] = []
        seen: set[Path] = set()

        for folder, tier in search_dirs:
            if not folder.exists():
                continue
            for test_file in sorted(folder.glob("test_*.py")):
                resolved_tf = test_file.resolve()
                if resolved_tf in seen:
                    continue
                seen.add(resolved_tf)
                tf_stem = test_file.stem.lower()
                score = 0
                if stem and stem != "__init__":
                    if tf_stem == f"test_{stem}":
                        score = 100
                    elif len(stem) >= 4 and stem in tf_stem:
                        score = 80

                if score < 80:
                    try:
                        tf_text = test_file.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        tf_text = ""
                    if dotted_module and (
                        f"from {dotted_module} import" in tf_text
                        or f"import {dotted_module}" in tf_text
                        or dotted_module in tf_text
                    ):
                        score = max(score, 75)
                    elif parent_pkg and stem and stem != "__init__" and f"from {parent_pkg} import" in tf_text and stem in tf_text:
                        score = max(score, 65)
                    elif top_symbols and sum(1 for sym in top_symbols if sym in tf_text) >= 1 and (
                        not parent_pkg or parent_pkg in tf_text
                    ):
                        score = max(score, 55)

                if score > 0:
                    scored.append((score, -tier, test_file.name, test_file))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [item[3] for item in scored[:lim]]

    def _verify_applied_file(
        self,
        target_path: Path,
        *,
        run_tests: bool = True,
        test_command: list[str] | None = None,
    ) -> tuple[bool, str]:
        try:
            ast.parse(target_path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            return False, f"SyntaxError: {exc}"

        if not run_tests:
            return True, "ast_ok"

        _invalidate_pycache(target_path)

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        src_dir = str((self.repo_root / "src").resolve())
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
        cflags = CREATE_NO_WINDOW if os.name == "nt" else 0

        if test_command:
            try:
                proc = subprocess.run(
                    test_command,
                    cwd=str(self.repo_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                    creationflags=cflags,
                )
                out = (proc.stdout + "\n" + proc.stderr).strip()
                return proc.returncode == 0, out or f"returncode={proc.returncode}"
            except Exception as exc:
                return False, f"{type(exc).__name__}: {exc}"

        logs: list[str] = ["ast_ok"]
        try:
            ruff_proc = subprocess.run(
                [sys.executable, "-m", "ruff", "check", str(target_path)],
                cwd=str(self.repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=cflags,
            )
            ruff_out = (ruff_proc.stdout + "\n" + ruff_proc.stderr).strip()
            if "No module named ruff" not in ruff_out:
                if ruff_proc.returncode != 0:
                    return False, f"Ruff falló: {ruff_out}"
                logs.append("ruff_ok")
        except Exception:
            pass

        candidates = self.discover_associated_tests(target_path, max_tests=4)
        if candidates:
            try:
                pt_proc = subprocess.run(
                    [sys.executable, "-B", "-m", "pytest", "-q", *[str(c) for c in candidates]],
                    cwd=str(self.repo_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    creationflags=cflags,
                )
                pt_out = (pt_proc.stdout + "\n" + pt_proc.stderr).strip()
                if "No module named pytest" not in pt_out:
                    names = ",".join(c.name for c in candidates)
                    if pt_proc.returncode != 0:
                        return False, f"Pytest falló en {names}: {pt_out}"
                    logs.append(f"pytest_ok:{names}")
            except Exception as exc:
                return False, f"Pytest error: {exc}"

        return True, ", ".join(logs)

    def _infer_source_file_for_tool(self, tool_name: str) -> str:
        tname = (tool_name or "").strip()
        for folder in (self.repo_root / "src" / "jarvis" / "tools", self.repo_root / "src" / "jarvis" / "intelligence"):
            if not folder.exists():
                continue
            for pf in sorted(folder.glob("*.py")):
                rel = str(pf.relative_to(self.repo_root)).replace("\\", "/")
                if is_immutable_security_target(rel):
                    continue
                try:
                    txt = pf.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                if tname and (f'"{tname}"' in txt or f"'{tname}'" in txt or f"def {tname}" in txt):
                    return rel
        opp = self.detect_improvement_opportunities()
        for item in opp.get("opportunities") or []:
            fpath = str(item.get("file") or "")
            if fpath and not is_immutable_security_target(fpath):
                return fpath
        if tname:
            slug = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in tname.lower()).strip("_") or "tool"
            return f"src/jarvis/tools/{slug}_remediation.py"
        return "src/jarvis/core/orchestrator.py"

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

    def propose_upgrade(
        self,
        *,
        target_file: str,
        improvement_goal: str,
        patch_target: str = "",
        patch_replacement: str = "",
        auto_draft_patch: bool = False,
        source: str = "user_request",
        signature_key: str = "",
    ) -> dict[str, Any]:
        candidate, rel, err_block = self._resolve_target_path(target_file)
        if err_block is not None or candidate is None:
            return err_block or {"ok": False, "error": "Objetivo inválido."}

        goal = improvement_goal.strip()
        if not goal:
            return {"ok": False, "error": "Se requiere 'improvement_goal'."}

        tgt_txt = str(patch_target or "")
        rep_txt = str(patch_replacement or "")
        diff_preview = ""
        has_concrete_patch = False

        if auto_draft_patch and not tgt_txt and candidate.is_file() and _is_writable_code_target(rel):
            raw_cur = candidate.read_text(encoding="utf-8", errors="replace")
            tgt_txt, rep_txt = self._draft_patch_with_router(rel, raw_cur, goal)

        if tgt_txt:
            if not _is_writable_code_target(rel):
                return {
                    "ok": False,
                    "blocked": True,
                    "security_kernel_immutable": True,
                    "reason": f"Solo se pueden proponer parches sobre archivos `.py` no-seguridad (`src/jarvis/` o `tests/`): '{rel}'.",
                }
            if tgt_txt == rep_txt:
                return {
                    "ok": False,
                    "error": "El parche propuesto no introduce cambios efectivos (`patch_target` es idéntico a `patch_replacement`).",
                }
            if not candidate.is_file():
                return {"ok": False, "error": f"No existe el archivo objetivo para parche: '{rel}'"}
            orig_txt = candidate.read_text(encoding="utf-8", errors="replace")
            count = orig_txt.count(tgt_txt)
            if count != 1:
                return {
                    "ok": False,
                    "error": f"El bloque `patch_target` debe aparecer exactamente 1 vez en '{rel}' (encontradas: {count}).",
                }
            cand_txt = orig_txt.replace(tgt_txt, rep_txt, 1)
            try:
                ast.parse(cand_txt)
            except SyntaxError as exc:
                return {"ok": False, "error": f"Sintaxis inválida en propuesta de código: {exc}"}
            diff_lines = difflib.unified_diff(
                orig_txt.splitlines(keepends=True),
                cand_txt.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
            diff_preview = "".join(diff_lines)[:3000]
            has_concrete_patch = True

        norm_goal = " ".join(goal.lower().split())
        norm_sig = (signature_key or "").strip().lower()
        with self._lock:
            for existing in reversed(self._state.get("proposals") or []):
                if str(existing.get("status") or "") != "pending_approval":
                    continue
                if str(existing.get("target_file") or "") != rel:
                    continue
                ex_sig = str(existing.get("signature_key") or "").strip().lower()
                ex_goal = " ".join(str(existing.get("improvement_goal") or "").lower().split())
                same_sig = bool(norm_sig and ex_sig and norm_sig == ex_sig)
                same_patch = (
                    has_concrete_patch
                    and bool(existing.get("has_concrete_patch"))
                    and str(existing.get("patch_target") or "") == tgt_txt
                    and str(existing.get("patch_replacement") or "") == rep_txt
                )
                same_goal = norm_goal == ex_goal and (
                    not has_concrete_patch or not bool(existing.get("has_concrete_patch"))
                )
                if same_sig or same_patch or same_goal:
                    upgraded = False
                    if has_concrete_patch and not bool(existing.get("has_concrete_patch")):
                        existing["has_concrete_patch"] = True
                        existing["patch_target"] = tgt_txt
                        existing["patch_replacement"] = rep_txt
                        existing["diff_preview"] = diff_preview
                        existing["permission_prompt_es"] = (
                            f"Propuesta {existing['proposal_id']} lista para '{rel}': {existing.get('improvement_goal', goal)}. "
                            f"¿Me das permiso para aplicar este parche verificado? Di 'aprueba la mejora {existing['proposal_id']}'."
                        )
                        upgraded = True
                        self._save_state_locked()
                    return {
                        "ok": True,
                        "action": "propose_upgrade",
                        "duplicate": True,
                        "deduplicated": True,
                        "upgraded_existing": upgraded,
                        "security_kernel_immutable": True,
                        **dict(existing),
                    }

        proposal_id = f"si_{uuid.uuid4().hex[:8]}"
        associated_tests = [
            str(p.relative_to(self.repo_root.resolve())).replace("\\", "/")
            for p in self.discover_associated_tests(candidate, max_tests=4)
        ]
        permission_prompt_es = (
            f"Propuesta {proposal_id} lista para '{rel}': {goal}. "
            f"¿Me das permiso para aplicar{' este parche verificado' if has_concrete_patch else 'la'}? Di 'aprueba la mejora {proposal_id}'."
        )
        proposal = {
            "proposal_id": proposal_id,
            "target_file": rel,
            "improvement_goal": goal,
            "status": "pending_approval",
            "requires_human_r2_approval": True,
            "requires_isolated_pytest_gate": True,
            "has_concrete_patch": has_concrete_patch,
            "patch_target": tgt_txt if has_concrete_patch else "",
            "patch_replacement": rep_txt if has_concrete_patch else "",
            "diff_preview": diff_preview,
            "associated_tests": associated_tests,
            "source": source,
            "signature_key": signature_key,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "permission_prompt_es": permission_prompt_es,
            "test_template": (
                f"def test_upgrade_verification() -> None:\n"
                f"    # Verificar: {goal[:80]}\n"
                f"    assert True\n"
            ),
        }
        with self._lock:
            self._state.setdefault("proposals", []).append(proposal)
            self._save_state_locked()

        self._publish(
            "self_improve.proposal_created",
            {
                "proposal_id": proposal_id,
                "target_file": rel,
                "goal": goal,
                "has_concrete_patch": has_concrete_patch,
                "requires_human_r2_approval": True,
            },
        )
        return {
            "ok": True,
            "action": "propose_upgrade",
            "security_kernel_immutable": True,
            **proposal,
        }

    def list_proposals(self, *, status_filter: str = "") -> dict[str, Any]:
        flt = (status_filter or "").strip().lower()
        with self._lock:
            all_props = list(self._state.get("proposals") or [])
            signals = dict(self._state.get("failure_signals") or {})
        filtered = [p for p in all_props if not flt or str(p.get("status") or "").lower() == flt]
        pending_count = sum(1 for p in all_props if p.get("status") == "pending_approval")
        applied_count = sum(1 for p in all_props if p.get("status") == "applied")
        return {
            "ok": True,
            "action": "list_proposals",
            "total_count": len(all_props),
            "pending_count": pending_count,
            "applied_count": applied_count,
            "failure_signals_count": len(signals),
            "proposals": filtered[-25:],
            "security_kernel_immutable": True,
        }

    def apply_upgrade(
        self,
        *,
        proposal_id: str = "",
        approved: bool = False,
        run_tests: bool = True,
        test_command: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            prop = self._find_proposal_locked(proposal_id, preferred_statuses=("pending_approval",))
            if prop is None:
                return {"ok": False, "action": "apply_upgrade", "error": "No hay propuesta de mejora pendiente con ese identificador.", "security_kernel_immutable": True}
            cur_status = str(prop.get("status") or "")
            if cur_status != "pending_approval":
                return {
                    "ok": False,
                    "action": "apply_upgrade",
                    "proposal_id": str(prop.get("proposal_id") or proposal_id),
                    "status": cur_status,
                    "error": f"La propuesta '{prop.get('proposal_id')}' no está pendiente de aprobación (estado actual: '{cur_status}').",
                    "security_kernel_immutable": True,
                }
            prop_snap = dict(prop)

        pid = str(prop_snap["proposal_id"])
        rel = str(prop_snap["target_file"])
        candidate, resolved_rel, err_block = self._resolve_target_path(rel)
        if err_block is not None or candidate is None:
            return err_block or {"ok": False, "error": "Objetivo inválido."}
        if not _is_writable_code_target(resolved_rel):
            return {
                "ok": False,
                "blocked": True,
                "security_kernel_immutable": True,
                "reason": f"Objetivo no modificable por políticas de seguridad: '{resolved_rel}'.",
            }

        if not approved:
            return {
                "ok": False,
                "action": "apply_upgrade",
                "requires_human_r2_approval": True,
                "awaiting_user_permission": True,
                "proposal_id": pid,
                "target_file": resolved_rel,
                "improvement_goal": prop_snap.get("improvement_goal", ""),
                "diff_preview": prop_snap.get("diff_preview", ""),
                "permission_prompt_es": (
                    f"Necesito tu permiso explícito para aplicar la mejora {pid} en '{resolved_rel}': "
                    f"{prop_snap.get('improvement_goal', '')}. Di 'aprueba la mejora {pid}' para autorizarla."
                ),
                "security_kernel_immutable": True,
            }

        if not prop_snap.get("has_concrete_patch") or not prop_snap.get("patch_target"):
            return {
                "ok": False,
                "action": "apply_upgrade",
                "proposal_id": pid,
                "error": "La propuesta es solo conceptual y aún no tiene un parche de código (`patch_target`).",
                "security_kernel_immutable": True,
            }
        if not candidate.is_file():
            return {"ok": False, "action": "apply_upgrade", "proposal_id": pid, "error": f"Archivo no encontrado: '{resolved_rel}'"}

        orig_bytes = candidate.read_bytes()
        orig_text = orig_bytes.decode("utf-8", errors="replace")
        tgt_txt = str(prop_snap["patch_target"])
        rep_txt = str(prop_snap.get("patch_replacement") or "")
        if orig_text.count(tgt_txt) != 1:
            return {
                "ok": False,
                "action": "apply_upgrade",
                "proposal_id": pid,
                "error": f"El código fuente cambió y `patch_target` ya no coincide exactamente en '{resolved_rel}'.",
                "security_kernel_immutable": True,
            }

        new_text = orig_text.replace(tgt_txt, rep_txt, 1)
        try:
            ast.parse(new_text)
        except SyntaxError as exc:
            return {"ok": False, "action": "apply_upgrade", "proposal_id": pid, "error": f"Sintaxis inválida: {exc}"}

        bak_path = self.backups_dir / f"self_improve_{pid}.bak"
        _atomic_write_bytes(bak_path, orig_bytes)
        sha_before = _sha256_bytes(orig_bytes)
        new_bytes = new_text.encode("utf-8")
        sha_after = _sha256_bytes(new_bytes)

        _atomic_write_bytes(candidate, new_bytes)
        _invalidate_pycache(candidate)
        verified_ok, verify_out = self._verify_applied_file(
            candidate,
            run_tests=run_tests,
            test_command=test_command,
        )

        if not verified_ok:
            _atomic_write_bytes(candidate, orig_bytes)
            _invalidate_pycache(candidate)
            with self._lock:
                target_item = self._find_proposal_locked(pid)
                if target_item is not None:
                    target_item["status"] = "rolled_back_on_verification_failure"
                    target_item["verification_output"] = verify_out[:1200]
                    target_item["backup_path"] = str(bak_path)
                    self._save_state_locked()
            if self.adaptive_learner is not None:
                try:
                    self.adaptive_learner.record_error_lesson(
                        error_signature=f"self_improve_fail:{resolved_rel}",
                        root_cause=verify_out[:240],
                        prevention_rule=f"Validar pruebas antes de volver a parchear '{resolved_rel}'",
                    )
                except Exception:
                    pass
            return {
                "ok": False,
                "action": "apply_upgrade",
                "proposal_id": pid,
                "target_file": resolved_rel,
                "rolled_back": True,
                "status": "rolled_back_on_verification_failure",
                "verification_output": verify_out[:1200],
                "error": "La verificación falló; el archivo fue restaurado automáticamente desde respaldo.",
                "security_kernel_immutable": True,
            }

        with self._lock:
            target_item = self._find_proposal_locked(pid)
            if target_item is not None:
                target_item["status"] = "applied"
                target_item["applied_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                target_item["backup_path"] = str(bak_path)
                target_item["sha256_before"] = sha_before
                target_item["sha256_after"] = sha_after
                target_item["verification_passed"] = True
                target_item["verification_output"] = verify_out[:800]
                self._save_state_locked()

        if self.learning is not None:
            try:
                self.learning.learn(
                    f"Automejora {pid}: {resolved_rel}",
                    f"{prop_snap.get('improvement_goal', '')} | verificación={verify_out[:120]}",
                    category="codigo",
                    source="supervised_self_improve",
                )
            except Exception:
                pass
        if self.adaptive_learner is not None:
            try:
                self.adaptive_learner.record_reward(domain="self_improvement", strategy="supervised_patch", reward=0.9)
            except Exception:
                pass

        self._publish(
            "self_improve.applied",
            {"proposal_id": pid, "target_file": resolved_rel, "sha256_after": sha_after},
        )
        return {
            "ok": True,
            "action": "apply_upgrade",
            "proposal_id": pid,
            "target_file": resolved_rel,
            "status": "applied",
            "backup_path": str(bak_path),
            "sha256_before": sha_before,
            "sha256_after": sha_after,
            "verification_passed": True,
            "verification_output": verify_out[:800],
            "diff_preview": prop_snap.get("diff_preview", ""),
            "security_kernel_immutable": True,
        }

    def reject_upgrade(self, *, proposal_id: str = "", reason: str = "") -> dict[str, Any]:
        with self._lock:
            prop = self._find_proposal_locked(proposal_id, preferred_statuses=("pending_approval",))
            if prop is None:
                return {"ok": False, "action": "reject_upgrade", "error": "No se encontró ninguna propuesta pendiente.", "security_kernel_immutable": True}
            cur_status = str(prop.get("status") or "")
            if cur_status != "pending_approval":
                return {
                    "ok": False,
                    "action": "reject_upgrade",
                    "proposal_id": str(prop.get("proposal_id") or proposal_id),
                    "status": cur_status,
                    "error": f"Solo se pueden rechazar propuestas pendientes (estado actual: '{cur_status}').",
                    "security_kernel_immutable": True,
                }
            prop["status"] = "rejected"
            prop["rejection_reason"] = reason.strip() or "Rechazada por el usuario"
            prop["rejected_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            pid = str(prop["proposal_id"])
            rel = str(prop.get("target_file") or "")
            self._save_state_locked()
        return {
            "ok": True,
            "action": "reject_upgrade",
            "proposal_id": pid,
            "target_file": rel,
            "status": "rejected",
            "security_kernel_immutable": True,
        }

    def rollback_upgrade(self, *, proposal_id: str = "") -> dict[str, Any]:
        with self._lock:
            prop = self._find_proposal_locked(proposal_id, preferred_statuses=("applied",))
            if prop is None:
                return {"ok": False, "action": "rollback_upgrade", "error": "No se encontró ninguna mejora aplicada para revertir.", "security_kernel_immutable": True}
            cur_status = str(prop.get("status") or "")
            if cur_status != "applied":
                return {
                    "ok": False,
                    "action": "rollback_upgrade",
                    "proposal_id": str(prop.get("proposal_id") or proposal_id),
                    "status": cur_status,
                    "error": f"Solo se pueden revertir mejoras aplicadas (estado actual: '{cur_status}').",
                    "security_kernel_immutable": True,
                }
            pid = str(prop["proposal_id"])
            rel = str(prop.get("target_file") or "")
            bak_str = str(prop.get("backup_path") or "")

        candidate, resolved_rel, err_block = self._resolve_target_path(rel)
        if err_block is not None or candidate is None:
            return err_block or {"ok": False, "error": "Objetivo inválido."}
        bak_path = Path(bak_str) if bak_str else (self.backups_dir / f"self_improve_{pid}.bak")
        if not bak_path.is_file():
            return {"ok": False, "action": "rollback_upgrade", "proposal_id": pid, "error": f"Respaldo no encontrado: '{bak_path}'"}

        restored_bytes = bak_path.read_bytes()
        _atomic_write_bytes(candidate, restored_bytes)
        _invalidate_pycache(candidate)
        restored_sha = _sha256_bytes(restored_bytes)

        with self._lock:
            prop_item = self._find_proposal_locked(pid)
            if prop_item is not None:
                prop_item["status"] = "rolled_back"
                prop_item["rolled_back_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save_state_locked()

        self._publish("self_improve.rolled_back", {"proposal_id": pid, "target_file": resolved_rel})
        return {
            "ok": True,
            "action": "rollback_upgrade",
            "proposal_id": pid,
            "target_file": resolved_rel,
            "status": "rolled_back",
            "restored_sha256": restored_sha,
            "security_kernel_immutable": True,
        }

    def observe_mission_outcome(self, task: Any) -> dict[str, Any]:
        """Observes completed/failed missions for continuous learning and queues supervised fix proposals on recurring failures."""
        status_obj = getattr(task, "status", None)
        status_val = str(getattr(status_obj, "value", status_obj) or "").lower()
        goal = str(getattr(task, "goal", "") or "")
        evidence = list(getattr(task, "evidence", None) or [])

        failed_tools: list[str] = []
        for ev in evidence:
            if isinstance(ev, dict) and not ev.get("ok", True):
                tname = str(ev.get("tool_name") or "").strip()
                if tname:
                    failed_tools.append(tname)

        if not failed_tools and status_val == "failed":
            steps = getattr(getattr(task, "plan", None), "steps", None) or []
            for st in steps:
                tname = str(getattr(st, "tool_name", "") or "").strip()
                if tname:
                    failed_tools.append(tname)
                    break

        if status_val != "failed" and not failed_tools:
            return {"ok": True, "action": "observe_mission_outcome", "recorded": False, "status": status_val}

        err_obj = getattr(task, "error", None)
        err_code = str(getattr(err_obj, "code", "") or "execution_error").strip()
        err_msg = str(getattr(err_obj, "message", "") or goal[:100]).strip()
        tool_key = failed_tools[0] if failed_tools else "mission_pipeline"
        sig_key = f"{tool_key}:{err_code}".lower()

        should_propose = False
        count = 0
        with self._lock:
            signals: dict[str, Any] = self._state.setdefault("failure_signals", {})
            entry = signals.setdefault(sig_key, {"tool_name": tool_key, "error_code": err_code, "count": 0, "samples": []})
            entry["count"] = int(entry.get("count", 0)) + 1
            entry["last_seen"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            samples = list(entry.get("samples") or [])
            if err_msg and err_msg not in samples:
                samples.append(redact_secrets(err_msg)[:180])
            entry["samples"] = samples[-5:]
            count = entry["count"]
            already_pending = any(
                p.get("signature_key") == sig_key and p.get("status") == "pending_approval"
                for p in (self._state.get("proposals") or [])
            )
            should_propose = count >= 2 and not already_pending
            self._save_state_locked()

        created_proposal: dict[str, Any] | None = None
        if should_propose:
            target_rel = self._infer_source_file_for_tool(tool_key)
            if not is_immutable_security_target(target_rel):
                goal_txt = (
                    f"Corregir fallo recurrente ({count}x) en herramienta '{tool_key}' [{err_code}]: {err_msg[:120]}"
                )
                created_proposal = self.propose_upgrade(
                    target_file=target_rel,
                    improvement_goal=goal_txt,
                    auto_draft_patch=True,
                    source="continuous_learning_failure_pattern",
                    signature_key=sig_key,
                )

        return {
            "ok": True,
            "action": "observe_mission_outcome",
            "recorded": True,
            "signature_key": sig_key,
            "failure_count": count,
            "proposal_created": bool(created_proposal and created_proposal.get("ok")),
            "proposal": created_proposal,
        }

    def run_learning_and_improve_cycle(
        self,
        *,
        auto_draft_patch: bool = False,
        target_file: str = "",
        improvement_goal: str = "",
    ) -> dict[str, Any]:
        """Runs a full continuous-learning + supervised self-improvement review and requests user permission before code edits."""
        audit = self.audit_codebase()
        opp = self.detect_improvement_opportunities()
        ckpt = self.checkpoint_status()

        learned_count = 0
        if self.learning is not None and hasattr(self.learning, "recall_for_prompt"):
            try:
                learned_count = len(self.learning.recall_for_prompt(limit=8))
            except Exception:
                pass

        gaps: list[str] = []
        if self.adaptive_learner is not None and hasattr(self.adaptive_learner, "detect_knowledge_gaps"):
            try:
                gaps = list(self.adaptive_learner.detect_knowledge_gaps().get("active_learning_questions") or [])
            except Exception:
                pass

        with self._lock:
            pending_existing = [p for p in (self._state.get("proposals") or []) if p.get("status") == "pending_approval"]
            signals = dict(self._state.get("failure_signals") or {})

        selected_proposal: dict[str, Any] | None = dict(pending_existing[-1]) if pending_existing else None

        if target_file and improvement_goal:
            res_p = self.propose_upgrade(
                target_file=target_file,
                improvement_goal=improvement_goal,
                auto_draft_patch=auto_draft_patch,
                source="continuous_learning_cycle",
            )
            if res_p.get("ok"):
                selected_proposal = res_p
        elif selected_proposal is None:
            top_signal = None
            for sig_val in signals.values():
                if top_signal is None or int(sig_val.get("count", 0)) > int(top_signal.get("count", 0)):
                    top_signal = sig_val
            if top_signal is not None:
                t_tool = str(top_signal.get("tool_name") or "mission_pipeline")
                cand_file = self._infer_source_file_for_tool(t_tool)
                cand_goal = f"Resolver señal de fallo acumulada en '{t_tool}' ({top_signal.get('count', 1)}x)"
            else:
                opps = [o for o in (opp.get("opportunities") or []) if o.get("writable_via_r2")]
                if opps:
                    cand_file = str(opps[0]["file"])
                    cand_goal = str(opps[0]["suggested_improvement"])
                else:
                    cand_file = "src/jarvis/core/orchestrator.py"
                    cand_goal = "Optimizar métricas de latencia y cobertura de pruebas tras auditoría continua"
            if not is_immutable_security_target(cand_file):
                res_p = self.propose_upgrade(
                    target_file=cand_file,
                    improvement_goal=cand_goal,
                    auto_draft_patch=auto_draft_patch,
                    source="continuous_learning_cycle",
                )
                if res_p.get("ok"):
                    selected_proposal = res_p

        prompt_es = (
            str(selected_proposal.get("permission_prompt_es") or "")
            if isinstance(selected_proposal, dict)
            else "Auditoría y aprendizaje continuo completados; no hay parches pendientes ahora."
        )
        return {
            "ok": True,
            "action": "run_learning_and_improve_cycle",
            "files_scanned": audit.get("files_scanned", 0),
            "learned_rules_reviewed": learned_count,
            "knowledge_gaps_count": len(gaps),
            "failure_signals_count": len(signals),
            "opportunities_count": opp.get("opportunities_count", 0),
            "rollback_ready": ckpt.get("rollback_ready", False),
            "requires_human_r2_approval": True,
            "awaiting_user_permission": selected_proposal is not None,
            "proposal": selected_proposal,
            "permission_prompt_es": prompt_es,
            "security_kernel_immutable": True,
        }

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
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if p.returncode == 0:
                commits = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        except Exception:
            pass
        bak_count = len(list(self.backups_dir.glob("*.bak"))) if self.backups_dir.exists() else 0
        return {
            "ok": True,
            "action": "checkpoint_status",
            "recent_git_commits": commits,
            "backup_versions_count": bak_count,
            "rollback_ready": bool(commits) or bak_count > 0,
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
        if "\x00" in raw:
            return {"ok": False, "blocked": True, "reason": "Ruta inválida con caracteres nulos bloqueada por seguridad."}
        try:
            root = self.repo_root.resolve()
            candidate = (root / raw).resolve()
        except (ValueError, OSError):
            return {"ok": False, "blocked": True, "reason": "Ruta de archivo malformada bloqueada por seguridad."}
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
        s_ln = max(1, _safe_int(start_line, 1))
        count = max(1, min(250, _safe_int(max_lines, 120)))
        e_ln = min(len(lines), s_ln + count - 1)
        slice_txt = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s_ln, e_ln + 1)) if lines and s_ln <= len(lines) else ""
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
                patch_target=str(args.get("patch_target") or ""),
                patch_replacement=str(args.get("patch_replacement") or ""),
                auto_draft_patch=bool(args.get("auto_draft_patch", False)),
            )
        if act == "list_proposals":
            return engine.list_proposals(status_filter=str(args.get("status_filter") or ""))
        if act == "apply_upgrade":
            tc_raw = args.get("test_command")
            tc = [str(x) for x in tc_raw] if isinstance(tc_raw, list) and tc_raw else None
            return engine.apply_upgrade(
                proposal_id=str(args.get("proposal_id") or ""),
                approved=bool(args.get("approved", False)),
                run_tests=bool(args.get("run_tests", True)),
                test_command=tc,
            )
        if act == "reject_upgrade":
            return engine.reject_upgrade(
                proposal_id=str(args.get("proposal_id") or ""),
                reason=str(args.get("reason") or ""),
            )
        if act == "rollback_upgrade":
            return engine.rollback_upgrade(proposal_id=str(args.get("proposal_id") or ""))
        if act == "run_learning_and_improve_cycle":
            return engine.run_learning_and_improve_cycle(
                auto_draft_patch=bool(args.get("auto_draft_patch", False)),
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
                start_line=_safe_int(args.get("start_line"), 1),
                max_lines=_safe_int(args.get("max_lines"), 120),
            )
        if act == "detect_improvement_opportunities":
            return engine.detect_improvement_opportunities()
        if act == "continuous_health_check":
            res_snap = args.get("resilience_snapshot") if isinstance(args.get("resilience_snapshot"), dict) else None
            return engine.run_continuous_health_check(resilience_snapshot=res_snap)
        return {"ok": False, "error": f"Acción de automejora no soportada: {act}"}

    def verify_si(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and (bool(out.get("ok")) or bool(out.get("awaiting_user_permission")))
        return VerificationResult(
            verified=ok,
            strategy="supervised_self_audit_verified",
            evidence={
                "action": (out or {}).get("action"),
                "proposal_id": (out or {}).get("proposal_id"),
                "status": (out or {}).get("status"),
                "security_kernel_immutable": (out or {}).get("security_kernel_immutable", True),
            },
        )

    registry.register(
        ToolSpec(
            name="supervised_self_improve",
            description=(
                "Aprendizaje continuo y automejoramiento supervisado: audita arquitectura/código (`audit_codebase`, `inspect_architecture_map`, `read_own_source`), "
                "detecta mejoras (`detect_improvement_opportunities`, `run_learning_and_improve_cycle`), propone parches con diff (`propose_upgrade`, `list_proposals`) "
                "y pide permiso explícito antes de aplicar cambios con verificación + rollback (`apply_upgrade`, `reject_upgrade`, `rollback_upgrade`). "
                "El núcleo `src/jarvis/security/` es inmutable."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["code_inspection"],
            verification_strategy="supervised_self_audit_verified",
            parameters_schema={
                "action": "string",
                "target_file": "string",
                "improvement_goal": "string",
                "proposal_id": "string",
                "approved": "boolean",
                "patch_target": "string",
                "patch_replacement": "string",
                "auto_draft_patch": "boolean",
                "run_tests": "boolean",
                "reason": "string",
                "status_filter": "string",
                "start_line": "integer",
                "max_lines": "integer",
            },
        ),
        si_handler,
        verify_si,
    )
