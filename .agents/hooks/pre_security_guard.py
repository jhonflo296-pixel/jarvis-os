from __future__ import annotations

import json
import re
import sys

_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:remove-item\s+.*-recurse.*-force|rm\s+-rf|git\s+reset\s+--hard|git\s+push\s+--force|"
    r"del\s+/s\s+/q|format\s+[a-z]:)",
    flags=re.IGNORECASE,
)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall", {}) or {}
    tool_name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args", {}) or {}

    if tool_name in ("edit_file", "write_file"):
        path_str = str(args.get("Path") or args.get("path") or "").replace("\\", "/").lower()
        if "/src/jarvis/security/" in path_str:
            print(json.dumps({
                "decision": "force_ask",
                "reason": (
                    "Guardrail NOVA: intento de modificar un módulo crítico en src/jarvis/security/. "
                    "Requiere aprobación explícita del usuario."
                ),
            }))
            return

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if _DESTRUCTIVE_CMD_RE.search(cmd):
            print(json.dumps({
                "decision": "force_ask",
                "reason": "Guardrail NOVA: comando potencialmente destructivo detectado. Requiere confirmación explícita.",
            }))
            return

    print(json.dumps({"decision": "allow"}))


if __name__ == "__main__":
    main()
