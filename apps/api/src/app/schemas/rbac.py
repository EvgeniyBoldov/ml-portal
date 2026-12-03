"""
Pydantic schemas for RBAC rules API.
"""
from typing import Literal, Optional
from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field, ConfigDict, model_validator

from app.models.rbac import RbacEffect, ResourceType


class RbacRuleCreate(BaseModel):
    level: str = Field(..., description="platform | tenant | user | integration")
    resource_type: str = Field(..., description="agent | tool | instance")
    resource_id: UUID
    effect: str = Field(..., description="allow | deny")
    owner_user_id: Optional[UUID] = Field(None, description="User owner (for user-level rules)")
    owner_tenant_id: Optional[UUID] = Field(None, description="Tenant owner (for tenant-level rules)")
    owner_integration_id: UUID | None = None
    owner_platform: bool = Field(False, description="Platform owner (for platform-level rules)")


class RbacRuleUpdate(BaseModel):
    level: Optional[str] = Field(None, description="platform | tenant | user | integration")
    effect: Optional[str] = Field(None, description="allow | deny")
    resource_type: Optional[str] = Field(None, description="agent | tool | instance")
    resource_id: Optional[UUID] = None
    owner_user_id: Optional[UUID] = Field(None, description="User owner when level=user")
    owner_tenant_id: Optional[UUID] = Field(None, description="Tenant owner when level=tenant")
    owner_integration_id: UUID | None = None
    owner_platform: Optional[bool] = Field(None, description="Platform owner when level=platform")


class RbacRuleResponse(BaseModel):
    id: UUID
    level: str
    owner_user_id: Optional[UUID]
    owner_tenant_id: Optional[UUID]
    owner_integration_id: UUID | None = None
    owner_platform: bool
    resource_type: str
    resource_id: UUID
    effect: str
    lifecycle_status: str = "active"
    created_at: datetime
    created_by_user_id: Optional[UUID]

    model_config = ConfigDict(from_attributes=True)


class CheckAccessRequest(BaseModel):
    user_id: UUID
    tenant_id: UUID
    resource_type: str
    resource_id: UUID


class CheckAccessResponse(BaseModel):
    effect: str
    resource_type: str
    resource_id: UUID


class ExplainAccessRequest(BaseModel):
    user_id: UUID | None = None
    tenant_id: UUID | None = None
    integration_id: UUID | None = None
    resource_type: ResourceType
    resource_id: UUID

    @model_validator(mode="after")
    def validate_scope(self) -> "ExplainAccessRequest":
        if sum(value is not None for value in (self.user_id, self.tenant_id, self.integration_id)) > 1:
            raise ValueError("Select one access subject")
        return self


class AccessDecisionLayer(BaseModel):
    level: Literal["user", "tenant", "platform", "integration", "default"]
    owner_name: str | None = None
    rule_id: UUID | None = None
    effect: RbacEffect | None = None


class ExplainAccessResponse(BaseModel):
    effect: RbacEffect
    layers: list[AccessDecisionLayer]


# ─── Enriched Rules Response ─────────────────────────────────────────

class EnrichedOwnerInfo(BaseModel):
    level: str
    name: str
    user_id: Optional[str] = None
    tenant_id: Optional[str] = None
    integration_id: str | None = None
    platform: bool = False

class EnrichedResourceInfo(BaseModel):
    type: str
    id: str
    name: str
    slug: Optional[str] = None

class EnrichedRuleResponse(BaseModel):
    id: str
    owner: EnrichedOwnerInfo
    resource: EnrichedResourceInfo
    effect: str
    created_at: str
    created_by_user_id: Optional[str] = None
    created_by_name: Optional[str] = None
    lifecycle_status: str = "active"
