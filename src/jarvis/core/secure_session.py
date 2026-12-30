"""Skydive v130 helpers: scoped session state and encrypted-at-rest credential
records with explicit consent gating and automatic secret redaction.

Uses only Python stdlib (zero extra dependencies) and does not modify
protected ``src/jarvis/security/`` modules.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

__all__ = [
    "CredentialRecord",
    "EncryptedCredentialVault",
    "SessionState",
    "SessionRegistry",
    "normalize_origin",
    "redact_secret",
]


def normalize_origin(url_or_origin: str) -> str:
    """Normalizes a URL or host string to ``scheme://host[:port]`` lowercase."""
    raw = (url_or_origin or "").strip()
    if not raw:
        raise ValueError("URL or origin must not be empty")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL or origin: {url_or_origin!r}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def redact_secret(value: str, visible_tail: int = 0) -> str:
    """Returns a redacted placeholder safe for logs and UI notices."""
    if not value:
        return ""
    if visible_tail <= 0 or len(value) <= visible_tail:
        return "••••••"
    return f"••••••{value[-visible_tail:]}"


def _derive_stream(key: bytes, nonce: bytes, length: int) -> bytes:
    """Deterministic HMAC-SHA256 counter-mode keystream (stdlib-only)."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _seal(key: bytes, plaintext: bytes) -> str:
    nonce = secrets.token_bytes(16)
    stream = _derive_stream(key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream, strict=True))
    tag = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")


def _unseal(key: bytes, token: str) -> bytes:
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(raw) < 48:
        raise ValueError("Corrupted encrypted token")
    nonce, tag, ciphertext = raw[:16], raw[16:48], raw[48:]
    expected = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Integrity check failed for encrypted credential")
    stream = _derive_stream(key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))


@dataclass(frozen=True)
class CredentialRecord:
    origin: str
    username: str
    token: str = field(repr=False)
    label: str = ""
    require_user_confirmation: bool = True

    def safe_summary(self) -> dict[str, object]:
        return {
            "origin": self.origin,
            "username": self.username,
            "secret": "••••••",
            "label": self.label,
            "require_user_confirmation": self.require_user_confirmation,
        }


class EncryptedCredentialVault:
    """In-memory origin-scoped credential vault with HMAC-authenticated sealing."""

    def __init__(self, master_key: bytes | None = None) -> None:
        if master_key is not None and len(master_key) < 16:
            raise ValueError("master_key must be at least 16 bytes")
        self._key = master_key if master_key is not None else secrets.token_bytes(32)
        self._records: dict[str, CredentialRecord] = {}

    def store(
        self,
        url_or_origin: str,
        username: str,
        secret: str,
        *,
        label: str = "",
        require_user_confirmation: bool = True,
    ) -> CredentialRecord:
        origin = normalize_origin(url_or_origin)
        clean_user = username.strip()
        if not clean_user:
            raise ValueError("username must not be empty")
        if not secret:
            raise ValueError("secret must not be empty")
        token = _seal(self._key, secret.encode("utf-8"))
        rec = CredentialRecord(
            origin=origin,
            username=clean_user,
            token=token,
            label=label.strip(),
            require_user_confirmation=require_user_confirmation,
        )
        self._records[origin] = rec
        return rec

    def retrieve(
        self,
        url_or_origin: str,
        *,
        user_confirmed: bool = False,
    ) -> tuple[str, str] | None:
        origin = normalize_origin(url_or_origin)
        rec = self._records.get(origin)
        if rec is None:
            return None
        if rec.require_user_confirmation and not user_confirmed:
            raise PermissionError(f"Explicit user confirmation required for {origin}")
        plaintext = _unseal(self._key, rec.token).decode("utf-8")
        return rec.username, plaintext

    def list_origins(self) -> list[str]:
        return sorted(self._records.keys())

    def remove(self, url_or_origin: str) -> bool:
        origin = normalize_origin(url_or_origin)
        return self._records.pop(origin, None) is not None


@dataclass
class SessionState:
    origin: str
    authenticated: bool
    expires_at: float | None = None
    last_verified_at: float = field(default_factory=time.time)
    label: str = ""

    def is_valid(self, now: float | None = None) -> bool:
        if not self.authenticated:
            return False
        if self.expires_at is None:
            return True
        current = time.time() if now is None else now
        return current < self.expires_at


class SessionRegistry:
    """Tracks active per-origin web sessions and detects expiration."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def set_session(
        self,
        url_or_origin: str,
        *,
        authenticated: bool = True,
        ttl_s: float | None = None,
        label: str = "",
        now: float | None = None,
    ) -> SessionState:
        origin = normalize_origin(url_or_origin)
        current = time.time() if now is None else now
        expires_at = (current + ttl_s) if (ttl_s is not None) else None
        state = SessionState(
            origin=origin,
            authenticated=authenticated,
            expires_at=expires_at,
            last_verified_at=current,
            label=label.strip(),
        )
        self._sessions[origin] = state
        return state

    def is_authenticated(self, url_or_origin: str, now: float | None = None) -> bool:
        origin = normalize_origin(url_or_origin)
        state = self._sessions.get(origin)
        return bool(state and state.is_valid(now=now))

    def invalidate(self, url_or_origin: str) -> bool:
        origin = normalize_origin(url_or_origin)
        return self._sessions.pop(origin, None) is not None

    def expired_origins(self, now: float | None = None) -> list[str]:
        return sorted(
            origin for origin, state in self._sessions.items() if state.authenticated and not state.is_valid(now=now)
        )
