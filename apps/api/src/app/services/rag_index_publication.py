"""Publish and resolve search revisions under Portal's database transaction."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rag_ingest import RAGIndexPublication, RAGIndexRetirement

PUBLICATION_FIELD = "rag_publication_id"


def schedule_unpublished_cleanup(
    session: AsyncSession, document_id: UUID, collection_name: str, publication_id: UUID,
) -> None:
    # This deadline is later than the index task's one-hour hard limit.
    session.add(RAGIndexRetirement(
        id=publication_id, document_id=document_id, collection_name=collection_name,
        publication_id=publication_id, available_at=datetime.now(timezone.utc) + timedelta(hours=2),
    ))


async def publish_index(
    session: AsyncSession, document_id: UUID, collection_name: str, publication_id: UUID, *, chunks_key: str,
) -> None:
    # The index stage holds the document lock through this transaction.
    previous = await session.scalar(select(RAGIndexPublication.publication_id).where(
        RAGIndexPublication.document_id == document_id,
        RAGIndexPublication.collection_name == collection_name,
    ))
    statement = insert(RAGIndexPublication).values(
        document_id=document_id, collection_name=collection_name, publication_id=publication_id, chunks_key=chunks_key,
    )
    await session.execute(statement.on_conflict_do_update(
        index_elements=[RAGIndexPublication.document_id, RAGIndexPublication.collection_name],
        set_={"publication_id": statement.excluded.publication_id, "chunks_key": statement.excluded.chunks_key},
    ))
    await session.execute(delete(RAGIndexRetirement).where(RAGIndexRetirement.id == publication_id))
    if previous != publication_id:
        session.add(RAGIndexRetirement(
            document_id=document_id, collection_name=collection_name, publication_id=previous,
            available_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        ))



async def visible_index_hits(session: AsyncSession, hits: list[tuple[str, str, dict]]) -> list[dict]:
    """Resolve candidate generations together in one database snapshot."""
    candidates = []
    names = set()
    for collection_name, preferred_collection, hit in hits:
        payload = hit.get("payload") or {}
        try:
            document_id = UUID(str(payload.get("source_id")))
        except ValueError:
            continue
        names.update((collection_name, preferred_collection))
        candidates.append((document_id, collection_name, preferred_collection, payload.get(PUBLICATION_FIELD), hit))

    if not candidates:
        return []
    rows = await session.execute(
        select(RAGIndexPublication.document_id, RAGIndexPublication.collection_name, RAGIndexPublication.publication_id)
        .where(
            RAGIndexPublication.collection_name.in_(names),
            RAGIndexPublication.document_id.in_({candidate[0] for candidate in candidates}),
        )
    )
    active = {(document_id, name): str(publication_id) for document_id, name, publication_id in rows}
    # Legacy points remain visible until that document has a publication on the preferred index.
    return [
        hit for document_id, name, preferred, publication_id, hit in candidates
        if (name == preferred or (document_id, preferred) not in active)
        and active.get((document_id, name)) == publication_id
    ]
