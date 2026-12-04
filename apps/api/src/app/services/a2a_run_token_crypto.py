"""Transit crypto for A2A run-scoped credentials.

The caller encrypts a transient data-source credential with a key derived
from its own request bearer token — an integration token (`mlp_int_…`) or a
personal token/JWT — and sends only the ciphertext inside the A2A task. The
portal decrypts the blob at the admission boundary — the only place where
that bearer token is present (Authorization header) — and re-encrypts the
payload with the server key for the run-scoped store.

Construction:
- key:    HKDF-SHA256(ikm=bearer_token, salt, info) -> 32 bytes (AES-256)
- cipher: AES-256-GCM, 96-bit random nonce, 128-bit tag
- AAD:    "a2a-run-token-v1|{task_id}" binds the ciphertext to one task, so a
          stolen blob cannot be replayed into another task. Cross-caller
          binding is provided by the key itself: only the holder of the
          request bearer token can derive the key.
- blob:   base64( version byte | nonce | ciphertext+tag )

No secret material is logged by this module.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.exceptions import CryptoError

_VERSION = b"\x01"
_SALT = b"ml-portal-a2a-run-credential"
_INFO = b"a2a-run-credential-v1"
_KEY_LEN = 32  # AES-256
_NONCE_LEN = 12
_TAG_LEN = 16
_PREFIX_LEN = 1 + _NONCE_LEN


def encrypt_run_credential(
    *,
    bearer_token: str,
    task_id: str,
    payload: Dict[str, Any],
) -> str:
    """Encrypt a credential payload for one A2A task of one caller.

    Returns a base64 blob safe to embed in the task contract.
    """
    if not isinstance(payload, dict):
        raise CryptoError("Run credential payload must be a JSON object")
    if not bearer_token or not task_id:
        raise CryptoError("Run credential requires the bearer token and task id")
    key = _derive_key(bearer_token)
    nonce = os.urandom(_NONCE_LEN)
    plaintext = json.dumps(payload).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _aad(task_id))
    return base64.b64encode(_VERSION + nonce + ciphertext).decode("ascii")


def decrypt_run_credential(
    *,
    bearer_token: str,
    task_id: str,
    blob: str,
) -> Dict[str, Any]:
    """Decrypt a run credential blob for this task.

    A wrong key, a tampered blob or an AAD (task) mismatch all raise
    `CryptoError`; the failure reason intentionally stays generic.
    """
    if not bearer_token or not task_id:
        raise CryptoError("Run credential requires the bearer token and task id")
    try:
        raw = base64.b64decode(blob.encode("ascii"), validate=True)
    except Exception as exc:
        raise CryptoError("Run credential blob is not valid base64") from exc
    if len(raw) < _PREFIX_LEN + _TAG_LEN or not raw.startswith(_VERSION):
        raise CryptoError("Run credential blob is malformed or has an unsupported version")
    nonce = raw[1:_PREFIX_LEN]
    ciphertext = raw[_PREFIX_LEN:]
    key = _derive_key(bearer_token)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _aad(task_id))
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        # Wrong bearer token, tampered ciphertext, or a blob produced for
        # another task — all indistinguishable and all fatal.
        raise CryptoError("Run credential decryption failed") from exc
    if not isinstance(payload, dict):
        raise CryptoError("Run credential payload must be a JSON object")
    return payload


def _derive_key(bearer_token: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=_SALT,
        info=_INFO,
    ).derive(bearer_token.encode("utf-8"))


def _aad(task_id: str) -> bytes:
    return f"a2a-run-token-v1|{task_id}".encode("utf-8")
