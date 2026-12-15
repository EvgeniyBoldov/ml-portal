"""Server-side store for A2A run-scoped credential overrides.

Transit layer: `a2a_run_token_crypto` decrypts the task credential with the
integration token at the admission boundary. This service then re-encrypts
the payload with the server key and keeps it for the lifetime of the run;
both execution paths (shadow invocations and durable runs) resolve the
overrides through the shared a2a admission key.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.contracts import OperationCredentialContext
from app.core import credential_trace
from app.core.crypto import get_crypto_service
from app.core.logging import get_logger
from app.models.run_credential import RunCredential

logger = get_logger(__name__)

# A run may be retried and resumed for a while after admission; the token is
# transient anyway and rows are dropped once expired.
DEFAULT_RUN_CREDENTIAL_TTL = timedelta(days=3)


@dataclass(frozen=True)
class RunCredentialInput:
    """A decrypted and validated run credential awaiting server-side storage."""

    source_slug: str
    auth_type: str
    payload: Dict[str, Any]


class RunCredentialService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.crypto = get_crypto_service()

    async def store(
        self,
        *,
        a2a_key: str,
        items: List[RunCredentialInput],
        ttl: timedelta | None = None,
    ) -> None:
        """Persist run credentials for one a2a key, replacing the earlier set.

        Replace semantics match A2A retries: the external agent may re-send
        the same task with a refreshed short-lived token.
        """
        if not items:
            return
        expires_at = datetime.now(timezone.utc) + (ttl or DEFAULT_RUN_CREDENTIAL_TTL)
        await self.session.execute(delete(RunCredential).where(RunCredential.a2a_key == a2a_key))
        self.session.add_all(
            RunCredential(
                a2a_key=a2a_key,
                source_slug=item.source_slug,
                auth_type=item.auth_type,
                encrypted_payload=self.crypto.encrypt(item.payload),
                expires_at=expires_at,
            )
            for item in items
        )
        await self.session.flush()

    async def load_overrides(self, a2a_key: str) -> Dict[str, OperationCredentialContext]:
        """Decrypt the overrides for one run, keyed by source slug.

        Expired rows are skipped and lazily removed; a row that cannot be
        decrypted is dropped rather than failing the whole run.
        """
        rows = list((await self.session.scalars(
            select(RunCredential).where(RunCredential.a2a_key == a2a_key)
        )).all())
        overrides: Dict[str, OperationCredentialContext] = {}
        expired: List[UUID] = []
        now = datetime.now(timezone.utc)
        for row in rows:
            if row.expires_at <= now:
                expired.append(row.id)
                continue
            try:
                payload = self.crypto.decrypt(row.encrypted_payload)
            except Exception:
                logger.error(
                    "run_credential_decrypt_failed",
                    extra={"a2a_key": a2a_key, "source_slug": row.source_slug},
                )
                continue
            overrides[row.source_slug] = OperationCredentialContext(
                auth_type=row.auth_type,
                payload=payload,
                credential_id=f"run:{row.id}",
                owner_type="run",
            )
        if expired:
            await self.session.execute(delete(RunCredential).where(RunCredential.id.in_(expired)))
            await self.session.flush()
        if credential_trace.enabled():
            credential_trace.trace(
                "portal_credentials_loaded", a2a_key=a2a_key, row_count=len(rows),
                expired_count=len(expired), decrypt_failed_count=len(rows) - len(overrides) - len(expired),
                credentials=[
                    credential_trace.credential_fields(slug, value.auth_type, value.payload)
                    for slug, value in overrides.items()
                ],
            )
        return overrides

    async def purge_expired(self) -> int:
        """Drop expired rows; returns the number of removed credentials."""
        result = await self.session.execute(
            delete(RunCredential).where(RunCredential.expires_at <= datetime.now(timezone.utc))
        )
        await self.session.flush()
        return int(result.rowcount or 0)
