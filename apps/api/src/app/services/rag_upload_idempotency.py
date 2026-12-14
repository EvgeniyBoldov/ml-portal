"""Serialize uploads sharing a request key in the document transaction."""
from hashlib import sha256
import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError, UploadValidationError
from app.models.rag import RAGDocument
from app.models.rag_ingest import DocumentCollectionMembership, RAGUploadReceipt


async def reserve_upload(
    session: AsyncSession, key: str | None, *, tenant_id: UUID, user_id: UUID,
    request: dict, collection_id: UUID | None = None,
) -> RAGUploadReceipt | None:
    if key is None:
        return None
    key = key.strip()
    if not key or len(key) > 255:
        raise UploadValidationError("Idempotency-Key must be nonblank and at most 255 characters")
    identity = {
        "tenant_id": tenant_id, "user_id": user_id, "destination": f"collection:{collection_id}" if collection_id else "rag",
        "key": sha256(key.encode()).hexdigest(),
    }
    fingerprint = sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    # A competing INSERT waits for the document transaction to commit or roll back.
    created = await session.scalar(insert(RAGUploadReceipt).values(**identity, fingerprint=fingerprint)
                                   .on_conflict_do_nothing(index_elements=list(identity)).returning(RAGUploadReceipt))
    if created is not None:
        return created

    receipt = await session.get(RAGUploadReceipt, identity)
    if receipt.response is None or receipt.fingerprint != fingerprint:
        raise ConflictError("Idempotency-Key was already used for a different upload",
                            details={"reason": "upload_idempotency_conflict"})
    document = select(RAGDocument.id).where(RAGDocument.id == receipt.document_id)
    if collection_id is not None:
        document = document.join(DocumentCollectionMembership, DocumentCollectionMembership.source_id == RAGDocument.id).where(
            DocumentCollectionMembership.collection_id == collection_id,
        )
    else:
        document = document.where(RAGDocument.tenant_id == tenant_id)
    if await session.scalar(document) is None:
        raise NotFoundError("Uploaded document", receipt.document_id)
    return receipt
