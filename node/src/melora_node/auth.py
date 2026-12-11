"""Zero-Trust Ed25519 Keyring Signer + RAM-Only Credential Vault."""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import keyring
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

KEYRING_SERVICE = "melora-node-ed25519"


def _b64_std(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64_decode(val: str) -> bytes:
    return base64.b64decode(val.encode("ascii"))


class Ed25519KeyStore:
    """Stores Ed25519 private key strictly in the OS credential store with RAM-only caching."""

    def __init__(self, key_id: str) -> None:
        self.key_id = key_id
        self._cached_priv: Ed25519PrivateKey | None = None
        self._lock = threading.Lock()

    @classmethod
    def generate_and_store(cls) -> tuple[str, str]:
        priv = Ed25519PrivateKey.generate()
        pub: Ed25519PublicKey = priv.public_key()

        priv_bytes = priv.private_bytes(
            encoding=Encoding.Raw,
            format=PrivateFormat.Raw,
            encryption_algorithm=NoEncryption(),
        )
        pub_bytes = pub.public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)

        fingerprint = hashlib.sha256(pub_bytes).hexdigest()[:8]
        key_id = f"ed25519_{fingerprint}"
        keyring.set_password(KEYRING_SERVICE, key_id, _b64_std(priv_bytes))
        return key_id, _b64_std(pub_bytes)

    def load_private_key(self) -> Ed25519PrivateKey:
        with self._lock:
            if self._cached_priv is not None:
                return self._cached_priv
            stored = keyring.get_password(KEYRING_SERVICE, self.key_id)
            if not stored:
                raise RuntimeError(
                    f"Private key '{self.key_id}' not found in OS keyring. Re-run `melora-node init`."
                )
            self._cached_priv = Ed25519PrivateKey.from_private_bytes(_b64_decode(stored))
            return self._cached_priv

    def clear(self) -> None:
        """Drop the cached in-memory key handle cleanly on shutdown."""
        with self._lock:
            self._cached_priv = None

    def public_key_b64(self) -> str:
        pub = self.load_private_key().public_key()
        return _b64_std(pub.public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw))

    def sign_headers(self, method: str, full_url: str, body_text: str) -> dict[str, str]:
        priv = self.load_private_key()
        ts = str(int(time.time()))
        nonce = secrets.token_hex(16)
        body_hash = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
        parsed = urlparse(full_url)
        path_with_query = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        canonical = f"{method.upper()}\n{path_with_query}\n{ts}\n{nonce}\n{body_hash}"
        sig = priv.sign(canonical.encode("utf-8"))
        return {
            "X-Node-KeyId": self.key_id,
            "X-Node-Timestamp": ts,
            "X-Node-Nonce": nonce,
            "X-Node-Signature": _b64_std(sig),
        }


@dataclass
class SessionVault:
    """Strictly RAM-only storage for ephemeral Session JWT and Telegram BOT_TOKEN. Never persisted to disk."""

    session_id: str | None = None
    session_jwt: str | None = None
    bot_token: str | None = None
    expires_at: int = 0

    @property
    def is_unlocked(self) -> bool:
        return bool(self.session_jwt and self.bot_token and time.time() < self.expires_at)

    def unlock(self, session_id: str, session_jwt: str, bot_token: str, expires_at: int) -> None:
        self.session_id = session_id
        self.session_jwt = session_jwt
        self.bot_token = bot_token
        self.expires_at = expires_at

    def clear(self) -> None:
        self.session_id = None
        self.session_jwt = None
        self.bot_token = None
        self.expires_at = 0

    def __repr__(self) -> str:
        return f"SessionVault(session_id={self.session_id!r}, unlocked={self.is_unlocked})"
