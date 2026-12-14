"""Transactional selection lock and durable embedding rebuild queue."""
from uuid import UUID, uuid4

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.models.model_registry import Model


class LongMemoryConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_selection(self) -> None:
        await self.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('long-memory-encoder'))"))

    async def select_encoder(self, model_id: UUID) -> None:
        await self.lock_selection()
        await self.session.execute(update(Model).where(Model.use_for_long_memory.is_(True))
                                   .values(use_for_long_memory=False))
        await self.session.execute(update(Model).where(Model.id == model_id).values(use_for_long_memory=True))

    async def protect_encoder(self, model_id: UUID) -> None:
        await self.lock_selection()
        active = await self.session.scalar(text("""SELECT EXISTS (
            SELECT 1 FROM models WHERE id=:model_id AND use_for_long_memory
        ) OR EXISTS (
            SELECT 1 FROM long_memory_reindex_requests
            WHERE model_id=:model_id AND (status='pending' OR (status='failed' AND attempts < 3))
        )"""), {"model_id": model_id})
        if active is True:
            raise ConflictError("This encoder is published or has a pending LongMemory rebuild")

    async def latest_rebuild(self) -> dict | None:
        result = await self.session.execute(text("""SELECT requests.id, models.alias, requests.status,
            requests.attempts, requests.updated_at FROM long_memory_reindex_requests AS requests
            JOIN models ON models.id=requests.model_id
            ORDER BY requests.created_at DESC, requests.id DESC LIMIT 1"""))
        row = result.mappings().first()
        return dict(row) if row else None

    async def request_reindex(self, model_id: UUID) -> None:
        await self.lock_selection()
        await self.session.execute(text("""INSERT INTO long_memory_reindex_requests (id, model_id, created_at)
            SELECT :id, :model_id, clock_timestamp() WHERE NOT EXISTS (
                SELECT 1 FROM (SELECT model_id, status FROM long_memory_reindex_requests
                    ORDER BY created_at DESC, id DESC LIMIT 1) last
                WHERE last.model_id = :model_id AND last.status = 'pending'
            )"""), {"id": uuid4(), "model_id": model_id})
