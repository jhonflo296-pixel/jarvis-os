from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Request

ALLOWED_LOCAL_ORIGINS = {
    "",
    "http://127.0.0.1",
    "http://localhost",
}


def is_allowed_local_origin(origin: str) -> bool:
    """Validates an HTTP Origin header strictly against local loopback origins."""
    clean = (origin or "").strip()
    if not clean:
        return True
    try:
        parsed = urlsplit(clean)
        # Validate numeric port if present (raises ValueError on malformed ports)
        _ = parsed.port
    except ValueError:
        return False

    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return False
    base_orig = f"{scheme}://{host}"
    return base_orig in ALLOWED_LOCAL_ORIGINS


def extract_supplied_token(
    x_jarvis_token: str | None = None,
    authorization: str | None = None,
) -> str:
    """Extracts the local API token from X-Jarvis-Token or Authorization: Bearer."""
    supplied = (x_jarvis_token or "").strip()
    if supplied:
        return supplied
    auth_raw = (authorization or "").strip()
    if auth_raw.lower().startswith("bearer "):
        return auth_raw[7:].strip()
    return ""


def make_auth_dependency(expected_token: str):
    async def verify_request(
        request: Request,
        x_jarvis_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        origin = request.headers.get("origin", "")
        if origin and not is_allowed_local_origin(origin):
            raise HTTPException(status_code=403, detail="Origen no autorizado")

        supplied = extract_supplied_token(x_jarvis_token, authorization)
        if not expected_token or not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(status_code=401, detail="Token local requerido o inválido")

    return Depends(verify_request)
