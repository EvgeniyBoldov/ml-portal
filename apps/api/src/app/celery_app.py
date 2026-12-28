from __future__ import annotations
from app.core.config import get_settings
from celery import Celery
from celery.schedules import crontab
from kombu import Queue

settings = get_settings()
BROKER_URL = settings.CELERY_BROKER_URL
RESULT_BACKEND = settings.CELERY_RESULT_BACKEND

app = Celery(
    "backend",
    broker=BROKER_URL,
    backend=RESULT_BACKEND,
    task_cls="app.workers.periodic_task_tracker:PeriodicTrackedTask",
    include=[
        # RAG ingest pipeline tasks
        "app.workers.tasks_rag_ingest",
        # Collection vectorization tasks
        "app.workers.tasks_collection_vectorize",
        # Collection export tasks
        "app.workers.tasks_collection_export",
        # Template analysis tasks
        "app.workers.tasks_template_analysis",
        # RAG model/status reconcile tasks
        "app.workers.tasks_rag_model_reconcile",
        "app.workers.tasks_rag_status_projection",
        # RAG stale reindex batch tasks
        "app.workers.tasks_rag_reindex",
        # Health monitoring tasks (new)
        "app.workers.tasks_health",
        # Cleanup tasks for retention policies
        "app.workers.tasks_cleanup",
        # LDAP sync tasks
        "app.workers.tasks_ldap_sync",
        # Memory writeback tasks
        "app.workers.tasks_memory",
        # Shadow document study tasks
        "app.workers.tasks_shadow_document_memory",
        "app.workers.tasks_shadow_invocations",
        "app.workers.tasks_durable_runtime",
        "app.workers.tasks_hipporag_document",
        "app.workers.tasks_long_memory_documents",
    ],
    autodiscover_tasks=False,  # Отключаем автообнаружение задач
)

# Alias for compatibility
celery_app = app


def build_default_beat_schedule() -> dict:
    """Return canonical periodic task schedule for the platform."""
    schedule = {
        "shadow-invocation-dispatch": {
            "task": "app.workers.tasks_shadow_invocations.dispatch_shadow_invocations",
            "schedule": 15.0,
            "options": {"queue": "maintenance.default"},
        },
        "rag-projection-recovery": {
            "task": "app.workers.tasks_rag_status_projection.recover_rag_status_projections",
            "schedule": 60.0,
            "options": {"queue": "maintenance.default"},
        },
        "durable-runtime-dispatch": {
            "task": "app.workers.tasks_durable_runtime.dispatch_durable_runtime",
            "schedule": 5.0,
            "options": {"queue": "maintenance.default"},
        },
        "a2a-result-delivery": {
            "task": "app.workers.tasks_durable_runtime.deliver_a2a_results",
            "schedule": 5.0,
            "options": {"queue": "maintenance.default"},
        },
        "run-credentials-purge": {
            "task": "app.workers.tasks_durable_runtime.purge_run_credentials",
            "schedule": 3600.0,
            "options": {"queue": "maintenance.default"},
        },
        "long-memory-document-operations": {
            "task": "app.workers.tasks_long_memory_documents.reconcile_long_memory_documents",
            "schedule": 15.0,
            "options": {"queue": "maintenance.default"},
        },
        "long-memory-embedding-reindex": {
            "task": "app.workers.tasks_hipporag_document.reconcile_long_memory_reindex",
            "schedule": 30.0,
            "options": {"queue": "memory"},
        },
        "memory-finalize-outbox-reconcile": {
            "task": "app.workers.tasks_memory.reconcile_memory_finalize_outbox",
            "schedule": 30.0,
            "options": {"queue": "memory"},
        },
        # New health monitoring tasks
        "mcp-connectors-health-check": {
            "task": "app.workers.tasks_health.probe_mcp_connectors",
            "schedule": 60.0,  # 1 minute
        },
        "data-connectors-health-check": {
            "task": "app.workers.tasks_health.probe_data_connectors",
            "schedule": 60.0,  # 1 minute
        },
        "embedding-models-health-check": {
            "task": "app.workers.tasks_health.probe_embedding_models",
            "schedule": 60.0,  # 1 minute
        },
        "rerank-models-health-check": {
            "task": "app.workers.tasks_health.probe_rerank_models",
            "schedule": 60.0,  # 1 minute
        },
        "llm-models-health-check": {
            "task": "app.workers.tasks_health.probe_llm_models",
            "schedule": 600.0,  # 10 minutes
        },
        "discovery-rescan": {
            "task": "app.workers.tasks_health.rescan_discovery",
            "schedule": 600.0,  # 10 minutes
        },
        # Existing maintenance tasks
        "collections-vectorization-reconcile": {
            "task": "app.workers.tasks_collection_vectorize.reconcile_collection_vectorization",
            "schedule": 120.0,  # 2 minutes
        },
        "rag-stale-reindex-reconcile": {
            "task": "app.workers.tasks_rag_reindex.reconcile_stale_rag_reindex",
            "schedule": 900.0,  # 15 minutes
        },
        "rag-ingest-outbox-reconcile": {
            "task": "app.workers.tasks_rag_ingest.reconcile.reconcile_rag_ingest_outbox",
            "schedule": 60.0,
        },
        # LDAP sync (daily at 03:30 UTC by default, configurable via AUTH_LDAP_SYNC_CRON)
        "ldap-users-sync": {
            "task": "app.workers.tasks_ldap_sync.sync_ldap_users",
            "schedule": crontab(
                minute=settings.AUTH_LDAP_SYNC_CRON.split()[0],
                hour=settings.AUTH_LDAP_SYNC_CRON.split()[1],
                day_of_week=settings.AUTH_LDAP_SYNC_CRON.split()[4] if len(settings.AUTH_LDAP_SYNC_CRON.split()) > 4 else "*",
                day_of_month=settings.AUTH_LDAP_SYNC_CRON.split()[2] if len(settings.AUTH_LDAP_SYNC_CRON.split()) > 2 else "*",
                month_of_year=settings.AUTH_LDAP_SYNC_CRON.split()[3] if len(settings.AUTH_LDAP_SYNC_CRON.split()) > 3 else "*",
            ),
        },
        # LDAP health check (every 5 minutes)
        "ldap-health-check": {
            "task": "app.workers.tasks_ldap_sync.ldap_health_check",
            "schedule": 300.0,  # 5 minutes
        },
        "sandbox-sessions-expired-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_expired_sandbox_sessions",
            "schedule": 600.0,  # 10 minutes
        },
        "runtime-tool-results-expired-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_expired_runtime_tool_results",
            "schedule": 3600.0,  # 1 hour
        },
        "rag-index-retirement": {
            "task": "app.workers.tasks_rag_ingest.cleanup.reconcile_rag_index_retirement",
            "schedule": 60.0,
            "options": {"queue": "cleanup_low"},
        },
        "rag-artifact-cleanup": {
            "task": "app.workers.tasks_rag_ingest.cleanup.reconcile_rag_artifact_cleanup",
            "schedule": 15.0,
            "options": {"queue": "cleanup_low"},
        },
        "runtime-events-expired-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_old_runtime_events",
            "schedule": 3600.0,  # 1 hour
            "options": {"queue": "cleanup_low"},
        },
        "complete-tool-payloads-expired-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_expired_tool_payloads",
            "schedule": 3600.0,
        },
        "orphaned-chat-attachments-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_orphaned_chat_attachments",
            "schedule": 3600.0,  # 1 hour
        },
        "expired-chat-attachments-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_expired_chat_attachments",
            "schedule": 3600.0,  # 1 hour
        },
        "private-file-indexes-expired-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_expired_file_data_indexes",
            "schedule": 3600.0,
        },
        "chat-context-expiry-cleanup": {
            "task": "app.workers.tasks_cleanup.expire_chat_context_items",
            "schedule": 3600.0,
        },
        "deprecated-entities-cleanup": {
            "task": "app.workers.tasks_cleanup.cleanup_deprecated_entities",
            "schedule": 3600.0,  # 1 hour
        },
    }

    for slug, entry in schedule.items():
        entry.setdefault("options", {}).setdefault("headers", {})["periodic_slug"] = slug
    return schedule


def get_effective_beat_schedule() -> dict:
    """Read runtime beat schedule with fallback to default declared schedule."""
    return dict((app.conf.beat_schedule or {}) or build_default_beat_schedule())

# Определение очередей с приоритетами
app.conf.task_queues = (
    # Celery's default route is used by generic/manual tasks without a route.
    # Keep a consumer for that queue so such tasks cannot remain stranded.
    Queue('celery', routing_key='celery', priority=0),
    # Критический приоритет - чат
    Queue('chat_critical', routing_key='chat_critical', priority=10),
    
    # Высокий приоритет - загрузка файлов
    Queue('upload_high', routing_key='upload_high', priority=8),
    
    # Средний приоритет - анализ документов
    Queue('analyze_medium', routing_key='analyze_medium', priority=5),
    
    # Низкий приоритет - RAG индексация
    Queue('rag_low', routing_key='rag_low', priority=2),
    Queue('cleanup_low', routing_key='cleanup_low', priority=1),
    
    # Health monitoring queue
    Queue('health', routing_key='health', priority=3),
    
    # RAG ingest pipeline queues
    Queue('ingest.extract', routing_key='ingest.extract', priority=7),
    Queue('ingest.normalize', routing_key='ingest.normalize', priority=6),
    Queue('ingest.chunk', routing_key='ingest.chunk', priority=5),
    Queue('ingest.embed', routing_key='ingest.embed', priority=4),
    Queue('ingest.index', routing_key='ingest.index', priority=3),
    # Reindex queues
    Queue('reindex.default', routing_key='reindex.default', priority=2),
    
    # Maintenance queues
    Queue('maintenance.default', routing_key='maintenance.default', priority=1),
    
    
    # Memory writeback queue (low priority, background)
    Queue('memory', routing_key='memory', priority=1),
    # Dead letter queue
    Queue('dlq', routing_key='dlq', priority=0),
)

# Маршрутизация задач по очередям
app.conf.task_routes = {
    "app.workers.tasks_durable_runtime.execute_durable_runtime_segment": {"queue": "chat_critical", "priority": 10},
    "app.workers.tasks_durable_runtime.dispatch_durable_runtime": {"queue": "maintenance.default", "priority": 2},
    "app.workers.tasks_durable_runtime.deliver_a2a_results": {"queue": "maintenance.default", "priority": 2},
    "app.workers.tasks_shadow_invocations.execute_shadow_invocation": {"queue": "maintenance.default", "priority": 1},
    "app.workers.tasks_shadow_invocations.dispatch_shadow_invocations": {"queue": "maintenance.default", "priority": 1},
    # RAG ingest pipeline tasks
    "app.workers.tasks_rag_ingest.extract.extract_document": {"queue": "ingest.extract", "priority": 7},
    "app.workers.tasks_rag_ingest.normalize.normalize_document": {"queue": "ingest.normalize", "priority": 6},
    "app.workers.tasks_rag_ingest.chunk.chunk_document": {"queue": "ingest.chunk", "priority": 5},
    "app.workers.tasks_rag_ingest.embed.embed_chunks_model": {"queue": "ingest.embed", "priority": 4},
    "app.workers.tasks_rag_ingest.index.index_model": {"queue": "ingest.index", "priority": 3},
    "app.workers.tasks_rag_ingest.dispatch.dispatch_rag_ingest_outbox": {"queue": "maintenance.default", "priority": 2},
    "app.workers.tasks_rag_ingest.dispatch.dispatch_rag_ingest_stage_outbox": {"queue": "maintenance.default", "priority": 2},
    "app.workers.tasks_rag_ingest.reconcile.reconcile_rag_ingest_outbox": {"queue": "maintenance.default", "priority": 1},
    "app.workers.tasks_rag_status_projection.refresh_rag_status_projection": {"queue": "maintenance.default", "priority": 1},
    # Collection vectorization tasks
    "app.workers.tasks_collection_vectorize.vectorize_collection_rows": {"queue": "ingest.embed", "priority": 4},
    "app.workers.tasks_collection_vectorize.reconcile_collection_vectorization": {"queue": "maintenance.default", "priority": 1},
    "app.workers.tasks_collection_export.export_collection_csv": {"queue": "analyze_medium", "priority": 5},
    "app.workers.tasks_template_analysis.generate_template_description": {"queue": "analyze_medium", "priority": 5},
    "app.workers.tasks_template_analysis.generate_template_schema": {"queue": "analyze_medium", "priority": 5},
    "app.workers.tasks_rag_model_reconcile.reconcile_rag_statuses_for_embedding_model": {
        "queue": "maintenance.default",
        "priority": 1,
    },
    # Health monitoring tasks
    "app.workers.tasks_health.probe_mcp_connectors": {"queue": "health", "priority": 3},
    "app.workers.tasks_health.probe_data_connectors": {"queue": "health", "priority": 3},
    "app.workers.tasks_health.probe_embedding_models": {"queue": "health", "priority": 3},
    "app.workers.tasks_health.probe_rerank_models": {"queue": "health", "priority": 3},
    "app.workers.tasks_health.probe_llm_models": {"queue": "health", "priority": 3},
    "app.workers.tasks_health.rescan_discovery": {"queue": "health", "priority": 3},
    # LDAP tasks
    "app.workers.tasks_ldap_sync.sync_ldap_users": {"queue": "maintenance.default", "priority": 2},
    "app.workers.tasks_ldap_sync.ldap_health_check": {"queue": "health", "priority": 3},
    "app.workers.tasks_cleanup.cleanup_expired_sandbox_sessions": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_expired_runtime_tool_results": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_expired_tool_payloads": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_orphaned_chat_attachments": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_expired_chat_attachments": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_expired_file_data_indexes": {"queue": "cleanup_low", "priority": 1},
    "app.workers.tasks_cleanup.expire_chat_context_items": {"queue": "cleanup_low", "priority": 1},
    
    # Memory writeback tasks
    "app.workers.tasks_memory.finalize_memory": {"queue": "memory", "priority": 1},
    "app.workers.tasks_memory.reconcile_collection_memory_policy": {"queue": "maintenance.default", "priority": 1},
    "app.workers.tasks_shadow_document_memory.shadow_study_rag_document": {"queue": "memory", "priority": 1},
    "app.workers.tasks_shadow_document_memory.hipporag_study_rag_document": {"queue": "memory", "priority": 1},
    "app.workers.tasks_shadow_document_memory.study_shadow_document_sections": {"queue": "memory", "priority": 1},
    "app.workers.tasks_shadow_document_memory.finalize_shadow_document_study": {"queue": "memory", "priority": 1},
    "app.workers.tasks_cleanup.cleanup_deprecated_entities": {"queue": "cleanup_low", "priority": 1},

    # Reindex tasks
    "app.workers.tasks_rag_reindex.reconcile_stale_rag_reindex": {"queue": "maintenance.default", "priority": 1},
}

app.conf.update(
    # Serialization
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    
    # Reliability settings
    task_acks_late=True,
    task_acks_on_failure_or_timeout=False,
    worker_prefetch_multiplier=1,
    
    # Connection settings
    broker_heartbeat=20,
    broker_pool_limit=10,
    broker_connection_retry_on_startup=True,
    
    # Time limits
    task_time_limit=60 * 60,  # 1 hour
    task_soft_time_limit=55 * 60,  # 55 minutes
    
    # Retry settings
    task_default_retry_delay=60,  # 1 minute
    task_max_retries=3,
    
    # Dead letter queue
    task_reject_on_worker_lost=True,
    task_ignore_result=False,
    
    # Monitoring
    worker_send_task_events=True,
    task_send_sent_event=True,
)

# RAG ingest tasks are now imported from tasks_rag_ingest module

if settings.BEAT == 1:
    app.conf.beat_schedule = build_default_beat_schedule()
else:
    # LongMemory switches require durable queue recovery even on test stands
    # with general periodic maintenance disabled.
    app.conf.beat_schedule = {
        "shadow-invocation-dispatch": build_default_beat_schedule()["shadow-invocation-dispatch"],
        "rag-projection-recovery": build_default_beat_schedule()["rag-projection-recovery"],
        "durable-runtime-dispatch": build_default_beat_schedule()["durable-runtime-dispatch"],
        "a2a-result-delivery": build_default_beat_schedule()["a2a-result-delivery"],
        "long-memory-embedding-reindex": build_default_beat_schedule()["long-memory-embedding-reindex"],
        "long-memory-document-operations": build_default_beat_schedule()["long-memory-document-operations"],
        "memory-finalize-outbox-reconcile": build_default_beat_schedule()["memory-finalize-outbox-reconcile"],
    }

# Инициализация задач эмбеддингов
# Временно отключено из-за зависимости от torch
# from app.tasks.embedding_worker import create_embedding_worker_tasks
# from app.services.embedding_dispatcher import create_dispatcher_tasks

# Регистрируем задачи
# create_embedding_worker_tasks(app)
# create_dispatcher_tasks(app)

# Worker sessions are created lazily per task via get_worker_session().

# Celery fork workers create a fresh event loop per task; any cached
# AsyncOpenAI / httpx clients bound to the previous loop will raise
# "Future attached to a different loop".  Reset the singleton before
# every task run so that the client is recreated on the new loop.
from celery.signals import task_prerun

@task_prerun.connect
def _on_task_prerun(*args, **kwargs) -> None:  # noqa: ARG001
    from app.core.di import reset_llm_client
    from app.core.db import reset_db_engine

    reset_llm_client()
    reset_db_engine()


# Register periodic task tracking and enable/disable enforcement.
from app.workers import periodic_task_tracker  # noqa: F401,E402
