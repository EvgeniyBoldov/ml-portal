"""Durable asynchronous shadow invocations."""
import uuid
from datetime import datetime
from pydantic import JsonValue
from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class ShadowInvocation(Base):
    __tablename__ = "shadow_invocations"
    __table_args__ = (UniqueConstraint(
        "user_id", "tenant_id", "idempotency_key",
        name="uq_shadow_invocations_user_tenant_idempotency",
    ), UniqueConstraint("a2a_key", name="uq_shadow_invocations_a2a_key"))

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    agent: Mapped[str] = mapped_column(String(255), nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    scopes: Mapped[list] = mapped_column(JSONB, nullable=False)
    request_id: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    a2a_key: Mapped[str | None] = mapped_column(String(64))
    a2a_context: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    scope_keys: Mapped[list | None] = mapped_column(JSONB)
    result: Mapped[JsonValue] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String(255))
    claim_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
