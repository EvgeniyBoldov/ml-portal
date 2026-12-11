"""Минимальный A2A-клиент для эксперимента с чат-ботом.

Клиент умеет:
  * шифровать per-chat токен (X-Action-Token) так же, как это делает портал
    (``app/services/a2a_run_token_crypto.py``): HKDF-SHA256 от bearer-токена +
    AES-256-GCM, AAD привязывает шифртекст к конкретному task_id;
  * отправлять задачу в ``POST /a2a/tasks`` и опрашивать ``GET /a2a/tasks/{id}``
    до терминального состояния.

Зависимости: ``requests``, ``cryptography`` (обе есть в системном python3).
"""

import base64
import json
import os
import time
from typing import Any, Callable, Optional

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Константы шифрования — точная копия app/services/a2a_run_token_crypto.py.
_SALT = b"ml-portal-a2a-run-credential"
_INFO = b"a2a-run-credential-v1"
_VERSION = b"\x01"
_NONCE_LEN = 12
_KEY_LEN = 32

# Терминальные статусы задачи A2A.
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}


def encrypt_run_credential(*, bearer_token: str, task_id: str, payload: dict) -> str:
    """Зашифровать payload run-credential ключом из bearer-токена вызывающего.

    Возвращает base64-блоб, который портал расшифрует на границе admissions
    (единственное место, где присутствует bearer-токен запроса).
    """
    if not bearer_token or not task_id:
        raise ValueError("encrypt_run_credential требует bearer_token и task_id")
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=_SALT,
        info=_INFO,
    ).derive(bearer_token.encode("utf-8"))
    nonce = os.urandom(_NONCE_LEN)
    plaintext = json.dumps(payload).encode("utf-8")
    aad = f"a2a-run-token-v1|{task_id}".encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return base64.b64encode(_VERSION + nonce + ciphertext).decode("ascii")


class A2AError(RuntimeError):
    """Ошибка ответа A2A-эндпоинта (HTTP или бизнес-код)."""

    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"HTTP {status_code}: {detail}")


class A2AClient:
    """Обёртка над ``/api/v1/a2a`` с одним bearer-токеном."""

    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bearer_token = bearer_token
        self.timeout = timeout

    # -- внутреннее ---------------------------------------------------------
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.bearer_token}"}

    @staticmethod
    def _detail(payload: Any) -> Any:
        if isinstance(payload, dict):
            if "detail" in payload:
                return payload["detail"]
            return payload
        return payload

    # -- публичное ----------------------------------------------------------
    def send_task(
        self,
        *,
        task_id: str,
        conversation_id: str,
        text: str,
        user: Optional[dict] = None,
        agent: Optional[str] = None,
        credentials: Optional[list] = None,
    ) -> str:
        """Отправить задачу в ml-portal. Возвращает task_id (202 Accepted)."""
        body: dict[str, Any] = {
            "task_id": task_id,
            "conversation_id": conversation_id,
            "data": {"text": text},
        }
        if user is not None:
            body["user"] = user
        if agent is not None:
            body["agent"] = agent
        if credentials:
            body["credentials"] = credentials

        response = requests.post(
            f"{self.base_url}/a2a/tasks",
            json=body,
            headers=self._headers(),
            timeout=self.timeout,
        )
        if response.status_code != 202:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
            raise A2AError(response.status_code, self._detail(payload))
        return response.json()["task_id"]

    def get_task(self, task_id: str) -> dict:
        """Один опрос состояния задачи."""
        response = requests.get(
            f"{self.base_url}/a2a/tasks/{task_id}",
            headers=self._headers(),
            timeout=self.timeout,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = response.text
        if response.status_code != 200:
            raise A2AError(response.status_code, self._detail(payload))
        return payload

    def poll_task(
        self,
        task_id: str,
        *,
        timeout: float = 180.0,
        interval: float = 2.0,
        on_status: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        """Опрашивать задачу до терминального состояния или таймаута.

        ``on_status`` вызывается на каждый промежуточный ответ (можно рисовать
        прогресс). Возвращает последний полученный TaskState.
        """
        deadline = time.monotonic() + timeout
        last: dict = {}
        while True:
            last = self.get_task(task_id)
            if on_status is not None:
                on_status(last)
            status = last.get("status")
            if status in TERMINAL_STATUSES:
                return last
            if time.monotonic() >= deadline:
                return last
            time.sleep(interval)
