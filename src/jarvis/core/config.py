from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.instance import resolve_api_port


class JarvisConfig(BaseModel):
    schema_version: str = "2.0"
    repo_root: Path
    assistant_name: str = "JARVIS"
    language: str = "es"
    operating_mode: OperatingMode = OperatingMode.OPERATOR
    offline_only: bool = False
    allow_cloud_for_private_data: bool = False
    autostart_windows: bool = False
    voice_enabled: bool = False
    save_raw_audio: bool = False
    screen_capture_enabled: bool = True
    screen_share_on_startup: bool = False
    camera_enabled: bool = False
    allowed_roots: list[Path] = Field(default_factory=list)
    excluded_roots: list[Path] = Field(default_factory=list)
    excluded_window_titles: list[str] = Field(default_factory=list)
    protected_processes: set[str] = Field(default_factory=set)
    allowed_applications: list[str] = Field(default_factory=list)
    tool_risk_overrides: dict[str, RiskLevel] = Field(default_factory=dict)
    approval_ttl_seconds: int = 180
    api_host: str = "127.0.0.1"
    api_port: int = 8765
    providers_raw: dict[str, Any] = Field(default_factory=dict)
    quiet_hours: dict[str, Any] = Field(default_factory=dict)


def load_config(repo_root: Path | None = None, *, offline_override: bool | None = None) -> JarvisConfig:
    root = (repo_root or Path(__file__).resolve().parents[3]).resolve()
    cfg_dir = root / "configs"

    defaults = json.loads((cfg_dir / "defaults.json").read_text(encoding="utf-8"))
    providers = json.loads((cfg_dir / "providers.json").read_text(encoding="utf-8"))
    perms = json.loads((cfg_dir / "permissions.json").read_text(encoding="utf-8"))

    allowed_roots = []
    for raw in defaults.get("sandbox", {}).get("allowed_roots", [".", "data/workspace"]):
        p = Path(raw)
        if not p.is_absolute():
            p = root / p
        p.mkdir(parents=True, exist_ok=True)
        allowed_roots.append(p.resolve())

    excluded_roots = [Path(os.path.expandvars(r)).expanduser() for r in perms.get("excluded_roots", [])]

    risk_overrides = {
        k: RiskLevel(v) for k, v in perms.get("tool_risk_overrides", {}).items()
    }

    offline_flag = bool(providers.get("offline_only", False))
    if os.environ.get("JARVIS_OFFLINE", "").lower() in ("1", "true", "yes"):
        offline_flag = True
    if offline_override is not None:
        offline_flag = offline_override

    return JarvisConfig(
        repo_root=root,
        assistant_name=defaults.get("assistant_name", "JARVIS"),
        language=defaults.get("language", "es"),
        operating_mode=OperatingMode(defaults.get("operating_mode", "operator")),
        offline_only=offline_flag,
        allow_cloud_for_private_data=bool(providers.get("allow_cloud_for_private_data", False)),
        autostart_windows=bool(defaults.get("autostart_windows", False)),
        voice_enabled=bool(defaults.get("voice", {}).get("enabled", False)),
        save_raw_audio=bool(defaults.get("voice", {}).get("save_raw_audio", False)),
        screen_capture_enabled=bool(defaults.get("vision", {}).get("screen_capture_enabled", True)),
        screen_share_on_startup=bool(defaults.get("vision", {}).get("screen_share_on_startup", False)),
        camera_enabled=bool(defaults.get("vision", {}).get("camera_enabled", False)),
        allowed_roots=allowed_roots,
        excluded_roots=excluded_roots,
        excluded_window_titles=list(perms.get("excluded_window_titles", [])),
        protected_processes={str(x).lower() for x in perms.get("protected_processes", [])},
        allowed_applications=list(perms.get("allowed_applications", [])),
        tool_risk_overrides=risk_overrides,
        approval_ttl_seconds=int(perms.get("approval_ttl_seconds", 180)),
        api_host=os.environ.get("JARVIS_API_HOST", "127.0.0.1"),
        api_port=resolve_api_port(root),
        providers_raw=providers,
        quiet_hours=dict(defaults.get("quiet_hours", {})),
    )
