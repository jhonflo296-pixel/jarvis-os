"""Unit tests for Skydive v130 secure session & credential vault helpers."""

from __future__ import annotations

import pytest

from jarvis.core.secure_session import (
    EncryptedCredentialVault,
    SessionRegistry,
    normalize_origin,
    redact_secret,
)


class TestNormalizeAndRedact:
    def test_normalize_origin(self) -> None:
        assert normalize_origin("https://Example.COM/login?next=/home") == "https://example.com"
        assert normalize_origin("app.local:8443/path") == "https://app.local:8443"
        with pytest.raises(ValueError):
            normalize_origin("   ")

    def test_redact_secret(self) -> None:
        assert redact_secret("") == ""
        assert redact_secret("super-secret") == "••••••"
        assert redact_secret("super-secret", visible_tail=4) == "••••••cret"


class TestEncryptedCredentialVault:
    def test_store_requires_confirmation_and_roundtrips(self) -> None:
        vault = EncryptedCredentialVault()
        rec = vault.store("https://mail.example.com/inbox", "alice@example.com", "s3cr3t!", label="Work")

        # Secret must never appear in repr or safe_summary
        assert "s3cr3t!" not in repr(rec)
        assert rec.safe_summary()["secret"] == "••••••"

        # Default requires explicit user confirmation
        with pytest.raises(PermissionError):
            vault.retrieve("https://mail.example.com/settings")

        user, pw = vault.retrieve("https://mail.example.com/settings", user_confirmed=True) or ("", "")
        assert user == "alice@example.com"
        assert pw == "s3cr3t!"
        assert vault.list_origins() == ["https://mail.example.com"]
        assert vault.remove("https://mail.example.com") is True
        assert vault.retrieve("https://mail.example.com", user_confirmed=True) is None

    def test_tampered_token_rejected(self) -> None:
        vault = EncryptedCredentialVault(master_key=b"0123456789abcdef0123456789abcdef")
        vault.store("https://bank.example.com", "bob", "hunter2", require_user_confirmation=False)
        origin = "https://bank.example.com"
        rec = vault._records[origin]
        tampered = rec.token[:-2] + ("AA" if not rec.token.endswith("AA") else "BB")
        vault._records[origin] = type(rec)(
            origin=rec.origin,
            username=rec.username,
            token=tampered,
            label=rec.label,
            require_user_confirmation=False,
        )
        with pytest.raises(ValueError):
            vault.retrieve(origin)

    def test_origin_scoping(self) -> None:
        vault = EncryptedCredentialVault()
        vault.store("https://site-a.example", "u", "p", require_user_confirmation=False)
        assert vault.retrieve("https://site-b.example") is None

    def test_short_master_key_rejected(self) -> None:
        with pytest.raises(ValueError):
            EncryptedCredentialVault(master_key=b"short")


class TestSessionRegistry:
    def test_ttl_and_invalidation(self) -> None:
        reg = SessionRegistry()
        reg.set_session("https://docs.example.com/a", authenticated=True, ttl_s=60.0, now=100.0)
        assert reg.is_authenticated("https://docs.example.com/b", now=120.0) is True
        assert reg.is_authenticated("https://docs.example.com/b", now=161.0) is False
        assert reg.expired_origins(now=161.0) == ["https://docs.example.com"]
        assert reg.invalidate("https://docs.example.com") is True
        assert reg.is_authenticated("https://docs.example.com", now=120.0) is False
