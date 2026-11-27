"""
Encryption of provider API keys at rest (Fernet: AES-128-CBC + HMAC-SHA256).

The Fernet key is derived with HKDF-SHA256 from a server secret, under a
label of its own so it is independent of the JWT signing use of the same
secret:

- AIDA_ENCRYPTION_KEY when set (any random string of 32+ characters), so the
  provider keys can survive a rotation of SECRET_KEY;
- otherwise SECRET_KEY, which start.sh already generates and keeps in
  backend/.env. Nothing new to provision.

Decryption tries both, so setting AIDA_ENCRYPTION_KEY later keeps reading the
keys stored before; they are re-encrypted with it on their next update.
A database dump without backend/.env does not reveal the keys.
"""
import base64
import os
from typing import List, Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_HKDF_SALT = b"aida-llm-provider-keys"
_HKDF_INFO = b"fernet-v1"


class SecretDecryptionError(Exception):
    """The stored ciphertext can't be read with the current server secret."""


def _derive(secret: str) -> Fernet:
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT, info=_HKDF_INFO
    ).derive(secret.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(key))


def _keys() -> List[Fernet]:
    secrets_in_order = []
    dedicated = os.getenv("AIDA_ENCRYPTION_KEY", "").strip()
    if dedicated:
        if len(dedicated) < 32:
            raise RuntimeError("AIDA_ENCRYPTION_KEY must be at least 32 characters")
        secrets_in_order.append(dedicated)
    secret_key = os.getenv("SECRET_KEY", "").strip()
    if not secret_key:
        from bootstrap_secrets import ensure_secret_key

        ensure_secret_key()
        secret_key = os.getenv("SECRET_KEY", "").strip()
    if secret_key and secret_key not in secrets_in_order:
        secrets_in_order.append(secret_key)
    if not secrets_in_order:
        raise RuntimeError("No server secret available to encrypt provider keys")
    return [_derive(s) for s in secrets_in_order]


def encrypt_secret(plaintext: str) -> str:
    return _keys()[0].encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    try:
        return MultiFernet(_keys()).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise SecretDecryptionError(
            "The stored provider key can't be decrypted with this server's secret "
            "(SECRET_KEY or AIDA_ENCRYPTION_KEY changed?). Enter the key again."
        ) from exc
