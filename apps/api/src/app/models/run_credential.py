"""Run-scoped A2A credential overrides, encrypted with the server key."""
import uuid
from datetime import datetime
from sqlalchemy import DateTime, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class RunCredential(Base):
    """Transient credentials supplied with an A2A task for one data source.

    The a2a_key is the task admission key shared by shadow invocations and
    durable runs, so both execution paths resolve overrides through the same
    store. The payload is server-encrypted; the transit key never persists.
    Rows expire with the run and are purged by TTL.
    """

    __tablename__ = "run_credentials"
    __table_args__ = (UniqueConstraint("a2a_key", "source_slug", name="uq_run_credentials_key_source"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    a2a_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source_slug: Mapped[str] = mapped_column(String(255), nullable=False)
    auth_type: Mapped[str] = mapped_column(String(50), nullable=False)
    encrypted_payload: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
