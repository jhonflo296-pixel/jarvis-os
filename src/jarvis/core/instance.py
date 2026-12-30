from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path


def instance_namespace(root: Path) -> str:
    canonical = os.path.normcase(str(root.resolve()))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def instance_pid_path(root: Path) -> Path:
    return Path(tempfile.gettempdir()) / f"nova_{instance_namespace(root)}.pid"


def instance_mutex_name(root: Path) -> str:
    return "Local\\NOVA_" + instance_namespace(root)


def startup_shortcut_name(root: Path) -> str:
    return f"NOVA_{instance_namespace(root)}_AutoStart.lnk"


def resolve_api_port(root: Path) -> int:
    defaults = json.loads((root / "configs" / "defaults.json").read_text(encoding="utf-8"))
    port = int(os.environ.get("JARVIS_API_PORT", defaults.get("api_port", 8765)))
    if not 1 <= port <= 65535:
        raise ValueError("Puerto de API inválido")
    return port
