"""
Agent model v2 - versioned agent container.

Architecture:
- Agent (container) - holds metadata, model + generation params, safety config, collection bindings
- AgentVersion - holds prompt parts and routing fields only
- Runtime routing is resolved by operation metadata and bindings.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional, List

import enum

from sqlalchemy import String, DateTime, Text, ForeignKey, Boolean, Float, CheckConstraint
from sqlalchemy.dialects.postgresql import UUID, ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.mixins.lifecycle import LifecycleMixin


class AgentType(str, enum.Enum):
    REGULAR = "regular"
    SHADOW = "shadow"


class AgentLaunchMode(str, enum.Enum):
    RUNTIME = "runtime"
    A2A = "a2a"


def agent_launch_modes(agent: "Agent") -> list[AgentLaunchMode]:
    modes = getattr(agent, "execution_modes", None)
    if modes is not None:
        return [AgentLaunchMode(mode) for mode in modes]
    return [AgentLaunchMode.A2A if agent.agent_type == AgentType.SHADOW else AgentLaunchMode.RUNTIME]


class LoggingLevel(str, enum.Enum):
    """Agent logging verbosity level"""
    NONE = "none"
    ERROR = "error"
    BRIEF = "brief"
    FULL = "full"


class Agent(Base, LifecycleMixin):
    """
    Agent container - holds human-readable metadata.

    Each agent can have multiple versions (AgentVersion).
    current_version_id points to the published version.
    Routing metadata is stored in AgentVersion.
    """
    __tablename__ = "agents"
    __table_args__ = (
        CheckConstraint("agent_type IN ('regular', 'shadow')", name="ck_agents_agent_type"),
        CheckConstraint(
            "execution_modes IN (ARRAY['runtime'], ARRAY['a2a'], ARRAY['runtime','a2a'])",
            name="ck_agents_execution_modes",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # ── Info (for humans) ───────────────────────────────────────────────
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    agent_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentType.REGULAR.value, server_default="regular",
    )
    execution_modes: Mapped[list[str] | None] = mapped_column(ARRAY(Text))

    @property
    def launch_modes(self) -> list[AgentLaunchMode]:
        return agent_launch_modes(self)

    # ── Catalog metadata ───────────────────────────────────────────────────
    tags: Mapped[Optional[List[str]]] = mapped_column(ARRAY(String), nullable=True)

    current_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey('agent_versions.id', ondelete='SET NULL', use_alter=True),
        nullable=True,
        index=True
    )

    allowed_collection_ids: Mapped[Optional[List[uuid.UUID]]] = mapped_column(
        ARRAY(UUID(as_uuid=True)),
        nullable=True,
        comment="Whitelist of Collection IDs bound to this agent container. Empty/NULL with allow_all_collections=false means no collection access."
    )

    allow_all_collections: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="If true, agent may access all current and future collections still allowed by RBAC."
    )

    provides_keys: Mapped[Optional[List[str]]] = mapped_column(
        ARRAY(String),
        nullable=True,
        comment="Machine-readable keys this agent can resolve (e.g. ['lun_uuid', 'vlan_id']). Used by planner to route agent needs. NULL = no explicit capability declaration."
    )

    logging_level: Mapped[str] = mapped_column(
        String(10),
        default=LoggingLevel.BRIEF.value,
        nullable=False,
        server_default="brief",
    )

    # ── Execution config (single source of truth, was split across Agent + AgentVersion) ──
    model: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
        comment="LLM model alias for this agent (-> orchestration default if None)"
    )
    temperature: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True,
        comment="LLM temperature override (orchestration default if None)"
    )
    # ── Safety config ───────────────────────────────────────────────────
    requires_confirmation_for_write: Mapped[Optional[bool]] = mapped_column(
        Boolean, nullable=True,
        comment="Require user confirmation before write operations"
    )
    risk_level: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True,
        comment="Risk level: low, medium, high"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    versions: Mapped[List["AgentVersion"]] = relationship(
        "AgentVersion",
        back_populates="agent",
        cascade="all, delete-orphan",
        order_by="desc(AgentVersion.version)",
        foreign_keys="AgentVersion.agent_id"
    )

    current_version: Mapped[Optional["AgentVersion"]] = relationship(
        "AgentVersion",
        foreign_keys=[current_version_id],
        post_update=True
    )

    def __repr__(self):
        return f"<Agent {self.slug}>"
