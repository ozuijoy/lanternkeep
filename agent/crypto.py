"""AES-256-GCM encryption for secrets stored in the database."""
from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import AppError

_PREFIX = "v1:"


class Crypto:
    def __init__(self, key: bytes | None) -> None:
        self._aes = AESGCM(key) if key else None

    @property
    def enabled(self) -> bool:
        return self._aes is not None

    def encrypt(self, plaintext: str) -> str:
        if self._aes is None:
            raise AppError("crypto.no_key", 400)
        nonce = os.urandom(12)
        ct = self._aes.encrypt(nonce, plaintext.encode("utf-8"), b"lanternkeep")
        return _PREFIX + base64.b64encode(nonce + ct).decode("ascii")

    def decrypt(self, token: str | None) -> str:
        if not token:
            return ""
        if self._aes is None:
            raise AppError("crypto.no_key", 400)
        if not token.startswith(_PREFIX):
            raise AppError("crypto.bad_token", 500)
        raw = base64.b64decode(token[len(_PREFIX):])
        try:
            return self._aes.decrypt(raw[:12], raw[12:], b"lanternkeep").decode("utf-8")
        except Exception as exc:
            raise AppError("crypto.decrypt_failed", 500) from exc


def mask(secret: str) -> str:
    """Show only enough of a secret for the user to recognise it."""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "•" * len(secret)
    return secret[:3] + "•" * 6 + secret[-4:]
