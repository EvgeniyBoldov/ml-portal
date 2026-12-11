from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue


class ExternalRequestSummary(BaseModel):
    run_id: UUID
    source: str
    status: str
    user_name: str
    created_at: datetime
    updated_at: datetime
    task_id: str | None = None
    conversation_id: str | None = None
    initiator: dict[str, JsonValue] | None = None
    route: str = "planner"
    agent_slug: str | None = None
    agent_name: str | None = None
    wake_at: datetime | None = None


class ExternalRequestListItem(ExternalRequestSummary):
    text_preview: str


class ExternalRequestPage(BaseModel):
    items: list[ExternalRequestListItem]
    total: int


class ExternalRequestTimelineItem(BaseModel):
    id: UUID
    kind: str
    pause_id: UUID | None = None
    occurred_at: datetime
    text: str | None = None
    answer: str | bool | None = None
    wake_at: datetime | None = None
    resolved_at: datetime | None = None
    delivery_status: str | None = None
    delivered_at: datetime | None = None
    delivery_attempts: int = 0


class ExternalRequestDetail(ExternalRequestSummary):
    text: str
    completed_at: datetime | None
    timeline: list[ExternalRequestTimelineItem]
    data: dict[str, JsonValue] | None = None
    result: JsonValue = None
    response_mode: str | None = None
    agent_execution_ids: list[str] = Field(default_factory=list)
