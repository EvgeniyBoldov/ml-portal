"""Publish and resolve search revisions under Portal's database transaction."""
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rag_ingest import RAGIndexPublication

PUBLICATION_FIELD = "rag_publication_id"


async def publish_index(session: AsyncSession, document_id: UUID, collection_name: str, publication_id: UUID) -> None:
    statement = insert(RAGIndexPublication).values(
        document_id=document_id, collection_name=collection_name, publication_id=publication_id,
    )
    await session.execute(statement.on_conflict_do_update(
        index_elements=[RAGIndexPublication.document_id, RAGIndexPublication.collection_name],
        set_={"publication_id": statement.excluded.publication_id},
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
