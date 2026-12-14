"""
RAG Upload endpoints.
"""
from __future__ import annotations
from typing import Annotated, Optional
import uuid
import json

from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.api.deps import db_uow, get_current_user, get_redis_client
from app.core.config import get_settings
from app.core.exceptions import AppError, UploadValidationError
from app.core.security import UserCtx
from app.core.logging import get_logger
from app.repositories.factory import get_async_repository_factory, AsyncRepositoryFactory
from app.services.document_upload_input import read_document_upload
from app.services.rag_upload_idempotency import reserve_upload

logger = get_logger(__name__)

router = APIRouter()


@router.post("/upload")
async def upload_rag_file(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    tags: Optional[str] = Form(None),
    memory_enabled: Optional[bool] = Form(None),
    session: AsyncSession = Depends(db_uow),
    user: UserCtx = Depends(get_current_user),
    repo_factory: AsyncRepositoryFactory = Depends(get_async_repository_factory),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Upload a RAG file"""
    from app.services.rag_upload_service import RAGUploadService
    from app.services.rag_event_publisher import RAGEventPublisher
    
    logger.info(f"Upload request received: file={file.filename if file else None}, name={name}, tags={tags}")
    
    if not file:
        logger.error("No file provided in upload request")
        raise HTTPException(status_code=400, detail="No file provided")
    
    tenant_id = repo_factory.tenant_id
    if not tenant_id:
        raise HTTPException(status_code=400, detail="User has no tenant assigned")
    
    from app.models.tenant import Tenants
    from sqlalchemy import select
    tenant_check = await session.execute(
        select(Tenants.id).where(
            Tenants.id == tenant_id,
            Tenants.is_active.is_(True),
            Tenants.lifecycle_status != "deprecated",
        )
    )
    if not tenant_check.scalar_one_or_none():
        logger.error(f"Tenant {tenant_id} not found in database for user {user.id}")
        raise HTTPException(
            status_code=400, 
            detail="Your tenant configuration is invalid. Please contact administrator."
        )
    
    try:
        doc_tags = []
        if tags:
            try:
                doc_tags = json.loads(tags)
            except json.JSONDecodeError:
                doc_tags = [tag.strip() for tag in tags.split(',') if tag.strip()]
        
        if not isinstance(doc_tags, list) or any(not isinstance(tag, str) for tag in doc_tags):
            raise HTTPException(422, detail="tags must be a JSON array of strings")
        file_content = await read_document_upload(file, get_settings().UPLOAD_MAX_BYTES)
        receipt = await reserve_upload(session, idempotency_key, tenant_id=tenant_id, user_id=uuid.UUID(str(user.id)),
            request={"digest": file_content.digest, "filename": file.filename, "content_type": file.content_type,
                     "name": name, "tags": doc_tags, "memory_enabled": memory_enabled})
        if receipt is not None and receipt.response is not None:
            return receipt.response
        
        redis = get_redis_client()
        event_publisher = RAGEventPublisher(redis) if redis else None
        
        upload_service = RAGUploadService(
            session=session,
            repo_factory=repo_factory,
            event_publisher=event_publisher
        )
        
        result = await upload_service.upload_document(
            file_content=file_content,
            filename=file.filename or f"upload_{uuid.uuid4()}",
            content_type=file.content_type,
            name=name,
            tags=doc_tags,
            memory_enabled=memory_enabled,
            user_id=user.id
        )
        
        if receipt is not None:
            receipt.document_id = uuid.UUID(result["id"])
            receipt.response = result
        return result

    except HTTPException:
        raise
    except UploadValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AppError:
        raise
    except IntegrityError as e:
        logger.error(f"Database integrity error during upload: {str(e)}", exc_info=True)
        await session.rollback()
        raise HTTPException(
            status_code=400, 
            detail="Database error: tenant or user configuration is invalid"
        )
    except Exception as e:
        logger.error(f"Upload failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload file")
