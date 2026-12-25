"""AES-256-GCM encryption of every secret the platform stores, under ``ENCRYPTION_MASTER_KEY``."""

import base64
import binascii
import os
import secrets
from collections.abc import Iterator
from hashlib import sha256
from typing import Literal

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .environment import env_value
from .exceptions import CredentialDecryptionError

# Local development and tests only: anyone can read them here. Their text predates the rename on
# purpose, since a new one would strand what was sealed with them.
_DEVELOPMENT_KEY = "rocket-chat-default-development-encryption-key-32bytes!!"
_DEVELOPMENT_MEMBER_KEY = "rocket-chat-development-symmetric-encryption-seed-2026"
# What the trial Compose file (deploy/docker-compose.yml) gives an install that sets no key.
_TRIAL_KEY = "0123456789abcdef0123456789abcdef"
_PUBLISHED_KEYS = (_DEVELOPMENT_KEY, _TRIAL_KEY)

NONCE_BYTES = 12
TAG_BYTES = 16

# Which key opened a value: the one that seals today, one a rotation retired
# (``ENCRYPTION_PREVIOUS_KEYS``), or one that releases up to 0.18 sealed with (members' own
# ``CREDENTIALS_ENCRYPTION_KEY`` and the development keys).
KeyOrigin = Literal["current", "previous", "legacy"]


def is_published_key(raw_key: str | bytes) -> bool:
    """Whether anyone can read this key in the source."""
    return any(raw_key in (key, key.encode()) for key in _PUBLISHED_KEYS)


class CredentialCipher:
    """Seals and opens stored secrets.

    The environment is read at each use: several modules hold a cipher made when they were
    imported, before ``.env`` is loaded, and all of them must agree on the key.
    """

    def __init__(self, master_key: str | bytes | None = None) -> None:
        """Use ``master_key``, or ``ENCRYPTION_MASTER_KEY`` when it is not given."""
        self._explicit_key = master_key
        self._raw_key()  # in production, a missing key fails here rather than at the first use

    def _raw_key(self) -> str | bytes:
        raw_key = self._explicit_key or env_value("ENCRYPTION_MASTER_KEY") or _DEVELOPMENT_KEY
        production = os.getenv("ENVIRONMENT", "").strip().lower() == "production"
        if production and is_published_key(raw_key):
            raise CredentialDecryptionError(
                "ENCRYPTION_MASTER_KEY is required in production; refusing a key published in "
                "the source"
            )
        return raw_key

    @property
    def seals_with_published_key(self) -> bool:
        return is_published_key(self._raw_key())

    def encrypt(self, plaintext: str) -> str:
        """Encrypt plaintext string using AES-256-GCM, returning base64-encoded nonce + ciphertext."""
        nonce = secrets.token_bytes(NONCE_BYTES)  # 96-bit nonce standard for GCM
        ciphertext = _aesgcm(self._raw_key()).encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, sealed: str) -> str:
        """Open a value sealed with the current key or any retired one; raises
        ``CredentialDecryptionError`` when none does or the value was altered."""
        return self.open(sealed)[1]

    def open(self, sealed: str) -> tuple[KeyOrigin, str]:
        """The plaintext, and which key opened it."""
        try:
            payload = _payload(sealed)
            if len(payload) >= NONCE_BYTES + TAG_BYTES:
                for origin, key in self._opening_keys():
                    try:
                        opened = key.decrypt(payload[:NONCE_BYTES], payload[NONCE_BYTES:], None)
                    except InvalidTag:
                        continue
                    return origin, opened.decode("utf-8")
            for fernet in _member_ciphers():
                try:
                    return "legacy", fernet.decrypt(sealed.encode("ascii")).decode("utf-8")
                except InvalidToken:
                    continue
            raise ValueError("No configured key authenticates this ciphertext")
        except Exception as err:
            raise CredentialDecryptionError(f"Failed decrypting credential: {err}") from err

    def _opening_keys(self) -> Iterator[tuple[KeyOrigin, AESGCM]]:
        yield "current", _aesgcm(self._raw_key())
        for item in os.getenv("ENCRYPTION_PREVIOUS_KEYS", "").split(","):
            for key in _spellings(item):
                yield "previous", _aesgcm(key)
        yield "legacy", _aesgcm(_DEVELOPMENT_KEY)

    @staticmethod
    def fingerprint(api_key: str) -> str:
        """Generate a secure preview fingerprint for logging/UI display (e.g. sk-...abcd)."""
        if not api_key or len(api_key) <= 8:
            return "***"
        prefix = api_key[:3]
        suffix = api_key[-4:]
        return f"{prefix}...{suffix}"


def _spellings(item: str) -> list[str]:
    """What a retired key listed as ``item`` may have been as the master key, which is used
    untrimmed: a key read from a file ends with a newline, which a list or a paste can lose."""
    bare = item.strip()
    if not bare:
        return []
    return list(dict.fromkeys((bare, item, item.lstrip(" "), f"{bare}\n")))


def _payload(sealed: str) -> bytes:
    """Nonce and ciphertext, or nothing for the older format, whose alphabet differs."""
    try:
        return base64.b64decode(sealed.encode("ascii"), validate=True)
    except binascii.Error:
        return b""


def _aesgcm(raw_key: str | bytes) -> AESGCM:
    """A 32-byte binary key is used as it is; anything else is derived with SHA-256."""
    if isinstance(raw_key, bytes) and len(raw_key) == 32:
        return AESGCM(raw_key)
    data = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
    return AESGCM(sha256(data).digest())


def _member_ciphers() -> Iterator[Fernet]:
    """What members' own tokens were sealed with up to 0.18: read only, never sealed with."""
    configured = os.getenv("CREDENTIALS_ENCRYPTION_KEY")
    if configured:
        try:
            yield Fernet(configured.encode("utf-8"))
        except ValueError:
            yield _derived_fernet(configured)
    yield _derived_fernet(_DEVELOPMENT_MEMBER_KEY)


def _derived_fernet(raw_key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(sha256(raw_key.encode("utf-8")).digest()))
