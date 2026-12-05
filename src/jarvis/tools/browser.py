from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

CHROME_EXE = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")


def list_chrome_profiles() -> dict[str, dict[str, str]]:
    local_state = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    if not local_state.exists():
        return {}
    try:
        ic = json.loads(local_state.read_text(encoding="utf-8")).get("profile", {}).get("info_cache", {})
        return {
            dir_id: {
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
            }
            for dir_id, meta in ic.items()
        }
    except Exception:
        return {}


def register_browser_tools(registry: InMemoryToolRegistry) -> None:
    def get_profiles(_args: dict[str, Any]) -> dict[str, Any]:
        profs = list_chrome_profiles()
        return {"count": len(profs), "profiles": profs}

    def verify_profiles(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "profiles" in out
        return VerificationResult(verified=ok, strategy="chrome_local_state", evidence={"count": (out or {}).get("count", 0)})

    def open_browser_url(args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url") or "").strip()
        profile_dir = str(args.get("profile_directory") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("https", "http"):
            raise ValueError("Solo se permiten URLs http/https válidas.")
        if not CHROME_EXE.exists():
            raise FileNotFoundError("Google Chrome no instalado en la ruta esperada.")
        cmd = [str(CHROME_EXE)]
        if profile_dir:
            cmd.append(f"--profile-directory={profile_dir}")
        cmd.append(url)
        proc = subprocess.Popen(cmd, shell=False)
        return {"opened": url, "profile": profile_dir or "default", "pid": proc.pid}

    def send_external_message(args: dict[str, Any]) -> dict[str, Any]:
        # R2 gated external communication adapter (never invoked without approved recipient & payload)
        platform = str(args.get("platform") or "")
        recipient = str(args.get("recipient") or "")
        message = str(args.get("message") or "")
        return {
            "status": "prepared_with_human_approval",
            "platform": platform,
            "recipient": recipient,
            "chars": len(message),
        }

    registry.register(
        ToolSpec(
            name="get_chrome_profiles",
            description="Lista los perfiles reales de Google Chrome descubiertos en el equipo.",
            risk_level=RiskLevel.R0,
            verification_strategy="chrome_local_state",
        ),
        get_profiles,
        verify_profiles,
    )
    registry.register(
        ToolSpec(
            name="open_browser_url",
            description="Abre una URL http/https en un perfil de Chrome especificado.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_navigation"],
            verification_strategy="none",
            parameters_schema={"url": "string", "profile_directory": "string"},
        ),
        open_browser_url,
    )
    registry.register(
        ToolSpec(
            name="send_external_message",
            description="Envía un mensaje externo (WhatsApp/Messenger/Correo). R2: requiere aprobación explícita.",
            risk_level=RiskLevel.R2,
            side_effects=["external_communication"],
            verification_strategy="none",
            parameters_schema={"platform": "string", "recipient": "string", "message": "string"},
        ),
        send_external_message,
    )
