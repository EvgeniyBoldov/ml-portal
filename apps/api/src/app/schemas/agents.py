"""
Agent schemas v2 - versioned agent container.

Pattern:
- AgentListItem       — short schema for lists (no nested objects)
- AgentDetailResponse  — detail schema with nested version list
"""
from typing import Annotated, Any, Dict, List, Optional
from datetime import datetime
from uuid import UUID
from pydantic import BaseModel, Field, ConfigDict
from app.models.agent import AgentLaunchMode, AgentType

LaunchModes = Annotated[set[AgentLaunchMode], Field(min_length=1, max_length=2)]


# ─────────────────────────────────────────────────────────────────────────────
# AGENT CONTAINER
# ─────────────────────────────────────────────────────────────────────────────

class AgentCreate(BaseModel):
    slug: str = Field(..., description="Unique identifier")
    agent_type: AgentType = AgentType.REGULAR
    launch_modes: LaunchModes | None = None
    name: str = Field(..., description="Display name")
    description: Optional[str] = None
    tags: Optional[List[str]] = Field(default=None, description="Agent tags for catalog filtering")
    logging_level: str = Field(default="brief", description="none | error | brief | full")
    model: Optional[str] = Field(default=None, description="LLM model alias")
    temperature: Optional[float] = Field(default=None, description="LLM temperature (orchestration default if None)")
    requires_confirmation_for_write: Optional[bool] = Field(default=None, description="Require confirmation for write ops")
    risk_level: Optional[str] = Field(default=None, description="low, medium, high")
    allow_all_collections: bool = Field(default=False, description="If true, agent may access all current and future collections allowed by RBAC.")
    allowed_collection_ids: Optional[List[UUID]] = Field(default=None, description="Whitelist of Collection IDs bound to agent. Empty/NULL with allow_all_collections=false means no collection access.")
    provides_keys: Optional[List[str]] = Field(default=None, description="Machine keys this agent can resolve for planner needs-routing (e.g. ['lun_uuid']).")


class AgentUpdate(BaseModel):
    agent_type: Optional[AgentType] = None
    launch_modes: LaunchModes | None = None
    name: Optional[str] = None
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    logging_level: Optional[str] = Field(default=None, description="none, error, brief, full")
    model: Optional[str] = Field(default=None, description="LLM model alias")
    temperature: Optional[float] = None
    requires_confirmation_for_write: Optional[bool] = None
    risk_level: Optional[str] = None
    allow_all_collections: Optional[bool] = None
    allowed_collection_ids: Optional[List[UUID]] = None
    provides_keys: Optional[List[str]] = None


class AgentResponse(BaseModel):
    id: UUID
    slug: str
    agent_type: AgentType = AgentType.REGULAR
    launch_modes: list[AgentLaunchMode] = Field(default_factory=lambda: [AgentLaunchMode.RUNTIME])
    name: str
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    current_version_id: Optional[UUID] = None
    logging_level: str = Field(default="brief", description="none | error | brief | full")
    model: Optional[str] = None
    temperature: Optional[float] = None
    requires_confirmation_for_write: Optional[bool] = None
    risk_level: Optional[str] = None
    allow_all_collections: bool = False
    allowed_collection_ids: Optional[List[UUID]] = None
    provides_keys: Optional[List[str]] = None
    lifecycle_status: str = "active"
    deprecated_at: Optional[datetime] = None
    retention_days: int = 14
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AgentListItem(BaseModel):
    """Short schema for GET /agents list."""
    id: UUID
    slug: str
    agent_type: AgentType = AgentType.REGULAR
    launch_modes: list[AgentLaunchMode] = Field(default_factory=lambda: [AgentLaunchMode.RUNTIME])
    name: str
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    current_version_id: Optional[UUID] = None
    logging_level: str = "brief"
    model: Optional[str] = None
    temperature: Optional[float] = None
    requires_confirmation_for_write: Optional[bool] = None
    risk_level: Optional[str] = None
    allow_all_collections: bool = False
    allowed_collection_ids: Optional[List[UUID]] = None
    provides_keys: Optional[List[str]] = None
    lifecycle_status: str = "active"
    deprecated_at: Optional[datetime] = None
    retention_days: int = 14
    versions_count: int = 0
    current_version_number: Optional[int] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ─────────────────────────────────────────────────────────────────────────────
# AGENT VERSION
# ─────────────────────────────────────────────────────────────────────────────

class AgentVersionCreate(BaseModel):
    # Prompt parts
    identity: Optional[str] = Field(default=None, description="Role/persona")
    mission: Optional[str] = Field(default=None, description="What the agent does")
    scope: Optional[str] = Field(default=None, description="Boundaries: what it does / does NOT do")
    rules: Optional[str] = Field(default=None, description="Guidelines/algorithm")
    tool_use_rules: Optional[str] = Field(default=None, description="How/when to call tools")
    output_format: Optional[str] = Field(default=None, description="Response structure/JSON schema")
    examples: Optional[str] = Field(default=None, description="Few-shot examples")
    planner_short_info: Optional[str] = Field(default=None, description="Короткое описание для планера")
    # Safety prompt constraints
    never_do: Optional[str] = Field(default=None, description="Explicit prohibitions")
    allowed_ops: Optional[str] = Field(default=None, description="Allowed operations")
    tags: Optional[List[str]] = Field(default=None, description="Version-specific tags")
    task_contracts: Optional[List[Dict[str, Any]]] = Field(default=None, description="Published named task contracts")
    supports_dynamic_contracts: Optional[bool] = Field(default=None, description="Allow compiler-validated dynamic contracts")
    requires_fresh_retrieval: Optional[bool] = Field(default=None, description="Require a fresh tool retrieval for every task")
    # Meta
    notes: Optional[str] = None
    parent_version_id: Optional[UUID] = Field(default=None, description="Parent version ID for data inheritance")


class AgentVersionUpdate(BaseModel):
    # Prompt parts
    identity: Optional[str] = None
    mission: Optional[str] = None
    scope: Optional[str] = None
    rules: Optional[str] = None
    tool_use_rules: Optional[str] = None
    output_format: Optional[str] = None
    examples: Optional[str] = None
    planner_short_info: Optional[str] = None
    # Safety prompt constraints
    never_do: Optional[str] = None
    allowed_ops: Optional[str] = None
    tags: Optional[List[str]] = None
    task_contracts: Optional[List[Dict[str, Any]]] = None
    supports_dynamic_contracts: Optional[bool] = None
    requires_fresh_retrieval: Optional[bool] = None
    # Meta
    notes: Optional[str] = None


class AgentVersionResponse(BaseModel):
    id: UUID
    agent_id: UUID
    version: int
    status: str
    # Prompt parts
    identity: Optional[str] = None
    mission: Optional[str] = None
    scope: Optional[str] = None
    rules: Optional[str] = None
    tool_use_rules: Optional[str] = None
    output_format: Optional[str] = None
    examples: Optional[str] = None
    planner_short_info: Optional[str] = None
    # Safety prompt constraints
    never_do: Optional[str] = None
    allowed_ops: Optional[str] = None
    tags: Optional[List[str]] = None
    task_contracts: List[Dict[str, Any]] = Field(default_factory=list)
    supports_dynamic_contracts: bool = True
    requires_fresh_retrieval: bool = False
    # Meta
    parent_version_id: Optional[UUID] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# ─────────────────────────────────────────────────────────────────────────────
# AGENT DETAIL (container + versions)
# ─────────────────────────────────────────────────────────────────────────────

class AgentDetailResponse(AgentResponse):
    versions: List[AgentVersionResponse] = Field(default=[])
