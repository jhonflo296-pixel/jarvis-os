from __future__ import annotations

import hmac

from fastapi import Depends, Header, HTTPException, Request

ALLOWED_LOCAL_ORIGINS = {
    "",
    "http://127.0.0.1",
    "http://localhost",
}


def make_auth_dependency(expected_token: str):
    async def verify_request(
        request: Request,
        x_jarvis_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        origin = request.headers.get("origin", "")
        if origin:
            base_orig = origin.split("://", 1)[0] + "://" + origin.split("://", 1)[-1].split(":")[0]
            if base_orig not in ALLOWED_LOCAL_ORIGINS:
                raise HTTPException(status_code=403, detail="Origen no autorizado")

        supplied = x_jarvis_token or ""
        if not supplied and authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()

        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(status_code=401, detail="Token local requerido o inválido")

    return Depends(verify_request)
