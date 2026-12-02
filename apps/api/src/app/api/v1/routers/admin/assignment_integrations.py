from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_uow, require_admin
from app.models.assignment_integration import AssignmentIntegrationToken
from app.services.assignment_integrations import AssignmentIntegrationsService, DuplicateIntegrationSource

router = APIRouter(prefix="/integration-tokens", tags=["integration-tokens"], dependencies=[Depends(require_admin)])
Session = Annotated[AsyncSession, Depends(db_uow)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class TokenCreate(BaseModel):
    integration_name: Name
    description: Description
    requested_by: Name
    expires_days: int | None = Field(default=None, ge=1, le=3650)


class IntegrationSubject(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    source: str


class TokenView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    integration_id: UUID
    description: str
    requested_by: str
    token_prefix: str
    is_active: bool
    expires_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime


class TokenIssued(TokenView):
    token: str


@router.get("/subjects", response_model=list[IntegrationSubject])
async def list_subjects(session: Session):
    return await AssignmentIntegrationsService(session).repo.list_integrations()


@router.get("", response_model=list[TokenView])
async def list_tokens(session: Session):
    return await AssignmentIntegrationsService(session).repo.list_tokens()


@router.post("", response_model=TokenIssued, status_code=201)
async def issue_token(data: TokenCreate, session: Session, response: Response):
    try:
        _, token, raw = await AssignmentIntegrationsService(session).issue_for_name(
            data.integration_name, data.description, data.requested_by, data.expires_days,
        )
    except (DuplicateIntegrationSource, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return TokenIssued(token=raw, **TokenView.model_validate(token).model_dump())


@router.delete("/{token_id}", status_code=204)
async def revoke_token(token_id: UUID, session: Session) -> Response:
    token = await session.get(AssignmentIntegrationToken, token_id)
    if token is None:
        raise HTTPException(404, "Токен не найден")
    await AssignmentIntegrationsService(session).revoke(token)
    return Response(status_code=204)
