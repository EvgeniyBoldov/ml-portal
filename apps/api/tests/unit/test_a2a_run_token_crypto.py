from __future__ import annotations

import base64

import pytest

from app.core.exceptions import CryptoError
from app.services.a2a_run_token_crypto import decrypt_run_credential, encrypt_run_credential

TOKEN = "itg_secret_integration_token"
OTHER_TOKEN = "itg_other_integration_token"
PAYLOAD = {"token": "transient-external-token"}


def _blob(task_id: str = "task-1", payload: dict | None = None) -> str:
    return encrypt_run_credential(
        integration_token=TOKEN,
        task_id=task_id,
        payload=payload or PAYLOAD,
    )


def test_roundtrip_returns_original_payload():
    blob = _blob()

    decrypted = decrypt_run_credential(integration_token=TOKEN, task_id="task-1", blob=blob)

    assert decrypted == PAYLOAD


def test_tampered_ciphertext_is_rejected():
    blob = _blob()
    raw = bytearray(base64.b64decode(blob))
    raw[-1] ^= 0xFF  # flip a byte inside the GCM tag/ciphertext

    with pytest.raises(CryptoError):
        decrypt_run_credential(
            integration_token=TOKEN,
            task_id="task-1",
            blob=base64.b64encode(bytes(raw)).decode("ascii"),
        )


def test_wrong_integration_token_is_rejected():
    blob = _blob()

    with pytest.raises(CryptoError):
        decrypt_run_credential(integration_token=OTHER_TOKEN, task_id="task-1", blob=blob)


def test_blob_replay_into_another_task_is_rejected():
    blob = _blob(task_id="task-1")

    with pytest.raises(CryptoError):
        decrypt_run_credential(integration_token=TOKEN, task_id="task-2", blob=blob)


def test_random_nonce_produces_distinct_blobs_for_same_payload():
    first = _blob()
    second = _blob()

    assert first != second
    assert decrypt_run_credential(integration_token=TOKEN, task_id="task-1", blob=first) == PAYLOAD
    assert decrypt_run_credential(integration_token=TOKEN, task_id="task-1", blob=second) == PAYLOAD


@pytest.mark.parametrize(
    "blob",
    [
        "not-base64!!!",
        base64.b64encode(b"").decode("ascii"),
        base64.b64encode(b"\x02" + b"x" * 40).decode("ascii"),  # unknown version byte
        base64.b64encode(b"\x01" + b"x" * 10).decode("ascii"),  # shorter than nonce+tag
    ],
)
def test_malformed_blobs_are_rejected(blob: str):
    with pytest.raises(CryptoError):
        decrypt_run_credential(integration_token=TOKEN, task_id="task-1", blob=blob)


def test_unicode_payload_roundtrips():
    payload = {"username": "пользователь", "password": "пароль-秘密"}

    blob = encrypt_run_credential(integration_token=TOKEN, task_id="task-1", payload=payload)

    assert decrypt_run_credential(integration_token=TOKEN, task_id="task-1", blob=blob) == payload


def test_non_object_payload_is_rejected_on_encrypt():
    with pytest.raises(CryptoError):
        encrypt_run_credential(integration_token=TOKEN, task_id="task-1", payload=["not", "a", "dict"])


def test_missing_token_or_task_is_rejected():
    with pytest.raises(CryptoError):
        encrypt_run_credential(integration_token="", task_id="task-1", payload=PAYLOAD)
    with pytest.raises(CryptoError):
        decrypt_run_credential(integration_token=TOKEN, task_id="", blob=_blob())
