"""Recovery deadlines for a stage outbox command and its admitted execution."""
from datetime import timedelta

from sqlalchemy import and_, func, or_

from app.celery_app import app as celery_app
from app.models.rag_ingest import RAGIngestStageOutbox as Command, RAGIngestStageRun as Stage

QUEUE_GRACE = timedelta(minutes=15)
MAX_DELIVERIES = 4
LEGACY_MEMORY_STAGES = frozenset({"shadow", "hipporag"})


def delivery_due(now):
    # Running work owns the stage until Celery's configured hard timeout plus
    # a grace period. A worker that never started uses the shorter queue deadline.
    running_grace = timedelta(seconds=celery_app.conf.task_time_limit or 3600, minutes=5)
    admitted = and_(Stage.status == "processing", Stage.started_at.is_not(None))
    return and_(
        Command.status == "dispatched",
        Command.available_at <= now,
        or_(Stage.id.is_(None), Stage.status.in_(("pending", "queued", "processing"))),
        or_(
            and_(admitted, Stage.started_at <= now - running_grace),
            and_(or_(Stage.id.is_(None), ~admitted),
                 func.coalesce(Command.dispatched_at, Command.updated_at) <= now - QUEUE_GRACE),
        ),
    )
