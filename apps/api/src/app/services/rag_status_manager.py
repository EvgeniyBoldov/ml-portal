"""
RAG Status Manager - управление статусами этапов обработки документов
"""
from __future__ import annotations
from typing import Dict, List, Optional, Any
from uuid import UUID
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import StatusTransitionError
from app.core.logging import get_logger
from app.repositories.rag_status_repo import AsyncRAGStatusRepository
from app.repositories.factory import AsyncRepositoryFactory
from app.services.status_aggregator import calculate_aggregate_status
from app.services.rag_target_model_service import RAGTargetModelService
from app.services.rag_status_views import build_document_status, build_ingest_policy
from app.services.rag_status_policy import (
    PipelineStage,
    StageStatus,
    VALID_TRANSITIONS,
    format_stage_name,
    is_retry_supported,
    split_stage_name,
)
from app.models.collection import RAGProjectionRequest
from app.models.rag import RAGDocument
from app.models.tenant import Tenants
from app.models.model_registry import ModelRegistry, ModelType, ModelStatus, HealthStatus
from sqlalchemy import select, update, event

logger = get_logger(__name__)

_POST_COMMIT_QUEUE_KEY = "rag_status_post_commit_queue"


def _dispatch_rag_status_queue(sync_session) -> None:
    if sync_session.in_nested_transaction():
        return
    payload = sync_session.info.pop(_POST_COMMIT_QUEUE_KEY, None)
    if not payload:
        return
    try:
        from app.workers.tasks_rag_status_projection import refresh_rag_status_projection

        refresh_rag_status_projection.delay(payload)
    except Exception:
        logger.exception("Failed to dispatch post-commit RAG status projection")


def _discard_rag_status_queue(sync_session) -> None:
    if not sync_session.in_nested_transaction():
        sync_session.info.pop(_POST_COMMIT_QUEUE_KEY, None)


class RAGStatusManager:
    """
    Менеджер статусов RAG документов
    
    Отвечает за:
    - Валидацию переходов статусов
    - Обновление статусов в БД (через репозиторий)
    - Публикацию событий в Redis
    - Cascade обновления зависимых этапов
    """
    
    def __init__(
        self,
        session: AsyncSession,
        repo_factory: AsyncRepositoryFactory,
        event_publisher: Optional[Any] = None  # RAGEventPublisher
    ):
        self.session = session
        self.repo_factory = repo_factory
        self.status_repo = AsyncRAGStatusRepository(session)
        self.target_models = RAGTargetModelService(session, repo_factory)
        self.event_publisher = event_publisher

    def _queue_post_commit(self, *, events: list[dict[str, Any]] | None = None,
                           collection_ids: list[UUID] | None = None) -> None:
        sync_session = self.session.sync_session
        payload = sync_session.info.setdefault(_POST_COMMIT_QUEUE_KEY, {"events": [], "collection_ids": []})
        if events:
            payload["events"].extend(events)
        if collection_ids:
            # Keep a durable request even if the process dies before after_commit.
            # Separate inserts also respect rollback of individual savepoints.
            for collection_id in set(collection_ids):
                self.session.add(RAGProjectionRequest(collection_id=collection_id))
            existing = set(payload["collection_ids"])
            payload["collection_ids"] = sorted(existing | {str(item) for item in collection_ids})
        if not event.contains(sync_session, "after_commit", _dispatch_rag_status_queue):
            event.listen(sync_session, "after_commit", _dispatch_rag_status_queue)
        if not event.contains(sync_session, "after_rollback", _discard_rag_status_queue):
            event.listen(sync_session, "after_rollback", _discard_rag_status_queue)

    def schedule_collection_projection(self, collection_id: UUID) -> None:
        """Refresh derived collection status after the owning transaction commits."""
        self._queue_post_commit(collection_ids=[collection_id])

    async def _lock_document_row(self, doc_id: UUID):
        return await self.session.scalar(
            select(RAGDocument)
            .where(RAGDocument.id == doc_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _format_stage_name(node_type: str, node_key: str) -> str:
        """Convert status node identity into public stage slug."""
        return format_stage_name(node_type, node_key)

    @staticmethod
    def _split_stage_name(stage: str) -> tuple[str, str]:
        """Convert public stage slug into node_type/node_key."""
        return split_stage_name(stage)

    @staticmethod
    def is_retry_supported(stage: str) -> bool:
        """Check whether the platform supports direct retry dispatch for a stage."""
        return is_retry_supported(stage)
    
    async def initialize_document_statuses(
        self,
        doc_id: UUID,
        tenant_id: UUID,
        embed_models: List[str]
    ) -> None:
        """
        Инициализация статусов при создании документа
        
        Args:
            doc_id: ID документа
            tenant_id: ID тенанта
            embed_models: Список моделей эмбеддинга тенанта
        """
        logger.info(f"Initializing statuses for document {doc_id}")
        document = await self._lock_document_row(doc_id)
        if document is None:
            raise ValueError(f"Document {doc_id} not found during status initialization")
        
        # Upload всегда completed сразу (файл уже загружен)
        await self.status_repo.upsert_node(
            doc_id=doc_id,
            node_type='pipeline',
            node_key=PipelineStage.UPLOAD.value,
            status=StageStatus.COMPLETED.value,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc)
        )
        
        # Остальные pipeline этапы в pending
        for stage in [PipelineStage.EXTRACT, PipelineStage.NORMALIZE, PipelineStage.CHUNK]:
            await self.status_repo.upsert_node(
                doc_id=doc_id,
                node_type='pipeline',
                node_key=stage.value,
                status=StageStatus.PENDING.value
            )
        
        # Embedding этапы для каждой модели в pending
        for model in embed_models:
            await self.status_repo.upsert_node(
                doc_id=doc_id,
                node_type='embedding',
                node_key=model,
                status=StageStatus.PENDING.value
            )
        
        # Index этапы для каждой модели в pending
        for model in embed_models:
            await self.status_repo.upsert_node(
                doc_id=doc_id,
                node_type='index',
                node_key=model,
                status=StageStatus.PENDING.value
            )
        
        # Публикуем событие инициализации
        if self.event_publisher:
            self._queue_post_commit(events=[{
                "kind": "initialized", "doc_id": str(doc_id), "tenant_id": str(tenant_id),
            }])
        
        # Пересчитать агрегированный статус (будет 'uploaded')
        await self._update_aggregate_status(doc_id)
        
        logger.info(f"Initialized {4 + len(embed_models) * 2} status nodes for document {doc_id}")
    
    async def transition_stage(
        self,
        doc_id: UUID,
        stage: str,
        new_status: StageStatus,
        error: Optional[str] = None,
        metrics: Optional[Dict[str, Any]] = None,
        celery_task_id: Optional[str] = None,
        model_version: Optional[str] = None,
    ) -> None:
        """
        Изменить статус этапа с валидацией
        
        Args:
            doc_id: ID документа
            stage: Название этапа (extract, chunk, embed.model_id)
            new_status: Новый статус
            error: Сообщение об ошибке (если failed)
            metrics: Метрики этапа
            celery_task_id: ID Celery задачи
        """
        # Serialize all status writers by locking the owning document before
        # touching a RAGStatus row. This is the common parent -> child order
        # used by Source metadata publication and collection reassignment.
        document = await self._lock_document_row(doc_id)
        tenant_id = document.tenant_id if document is not None else None

        # Получаем текущий статус
        node_type, node_key = self._split_stage_name(stage)
        
        current_node = await self.status_repo.get_node(doc_id, node_type, node_key)
        
        if current_node:
            try:
                current_status = StageStatus(current_node.status)
            except Exception:
                current_status = None
            
            if current_status is not None:
                if new_status not in VALID_TRANSITIONS.get(current_status, set()):
                    raise StatusTransitionError(
                        f"Invalid transition: {current_status} -> {new_status} for stage {stage}"
                    )
        
        # Обновляем статус
        update_data = {
            'doc_id': doc_id,
            'node_type': node_type,
            'node_key': node_key,
            'status': new_status.value,
        }
        
        if celery_task_id:
            update_data['celery_task_id'] = celery_task_id
        
        if error:
            update_data['error_short'] = error
        
        if metrics:
            update_data['metrics_json'] = metrics
        if model_version is not None:
            update_data['model_version'] = model_version
        
        # Временные метки
        if new_status == StageStatus.PROCESSING:
            update_data['started_at'] = datetime.now(timezone.utc)
        elif new_status in [StageStatus.COMPLETED, StageStatus.FAILED, StageStatus.CANCELLED]:
            update_data['finished_at'] = datetime.now(timezone.utc)
            # Clear task_id when stage finishes
            update_data['celery_task_id'] = None
        
        await self.status_repo.upsert_node(**update_data)
        
        # Публикуем событие
        if self.event_publisher and tenant_id:
            self._queue_post_commit(events=[{
                "kind": "status_update", "doc_id": str(doc_id), "tenant_id": str(tenant_id),
                "stage": stage, "status": new_status.value, "error": error, "metrics": metrics or {},
            }])
        
        # Cascade обновления при ошибке или отмене
        if new_status in [StageStatus.FAILED, StageStatus.CANCELLED]:
            await self._cascade_reset_downstream(doc_id, stage)
        
        # Пересчитать агрегированный статус документа
        await self._update_aggregate_status(doc_id)
        
        logger.info(f"Status transition: {doc_id} - {stage} -> {new_status.value}")
    
    async def check_ingest_allowed(self, doc_id: UUID) -> Dict[str, Any]:
        policy = await self.get_ingest_policy(doc_id)
        if not policy["start_allowed"]:
            return {
                "allowed": False,
                "reason": policy.get("start_reason"),
                "active_stages": policy.get("active_stages", []),
            }
        return {"allowed": True}

    async def get_ingest_policy(self, doc_id: UUID) -> Dict[str, Any]:
        return await build_ingest_policy(self.status_repo, self.target_models, doc_id)


    async def start_ingest(self, doc_id: UUID) -> None:
        """
        Запустить инжест: перевести все pending этапы в queued
        
        Args:
            doc_id: ID документа
        """
        logger.info(f"Starting ingest for document {doc_id}")
        if await self._lock_document_row(doc_id) is None:
            raise ValueError(f"Document {doc_id} not found")
        
        # Получаем все этапы в pending
        pipeline_nodes = await self.status_repo.get_pipeline_nodes(doc_id)
        embedding_nodes = await self.status_repo.get_embedding_nodes(doc_id)
        index_nodes = await self.status_repo.get_index_nodes(doc_id)
        
        if not pipeline_nodes and not embedding_nodes and not index_nodes:
            result = await self.session.execute(select(RAGDocument).where(RAGDocument.id == doc_id))
            document = result.scalar_one_or_none()
            tenant_id = document.tenant_id if document else None
            embed_models = await self._get_target_models(doc_id)
            if tenant_id is not None:
                await self.initialize_document_statuses(doc_id, tenant_id, embed_models)
                pipeline_nodes = await self.status_repo.get_pipeline_nodes(doc_id)
                embedding_nodes = await self.status_repo.get_embedding_nodes(doc_id)
                index_nodes = await self.status_repo.get_index_nodes(doc_id)
        
        # Reset pipeline/model stages for a fresh run.
        # Important: rerun after completed ingest must not keep extract=completed,
        # otherwise worker transition completed->processing becomes invalid.
        for node in pipeline_nodes:
            if node.node_key == PipelineStage.UPLOAD.value:
                continue
            await self._reset_stage_if_needed(
                doc_id,
                node.node_key,
                StageStatus.PENDING,
                force=True,
            )

        for node in embedding_nodes:
            await self._reset_stage_if_needed(
                doc_id,
                f"embed.{node.node_key}",
                StageStatus.PENDING,
                force=True,
            )

        for node in index_nodes:
            await self._reset_stage_if_needed(
                doc_id,
                f"index.{node.node_key}",
                StageStatus.PENDING,
                force=True,
            )

        # Kick off from extract stage only. Downstream stages are picked by the chain.
        await self.transition_stage(
            doc_id=doc_id,
            stage=PipelineStage.EXTRACT.value,
            new_status=StageStatus.QUEUED,
        )
        
        logger.info(f"Ingest started for document {doc_id}")

    async def stop_stage(self, doc_id: UUID, stage: str) -> Optional[str]:
        """
        Остановить выполнение этапа
        
        Args:
            doc_id: ID документа
            stage: Название этапа
            
        Returns:
            celery_task_id если нужно убить задачу, иначе None
        """
        logger.info(f"Stopping stage {stage} for document {doc_id}")
        document = await self._lock_document_row(doc_id)
        
        node_type, node_key = self._split_stage_name(stage)
        
        current_node = await self.status_repo.get_node(doc_id, node_type, node_key)
        
        if not current_node:
            logger.warning(f"Stage {stage} not found for document {doc_id}")
            return None
        
        if document is not None:
            await self.session.refresh(current_node)
        if current_node.status not in {"queued", "processing"}:
            raise StatusTransitionError(f"Stage {stage} is no longer running")

        # Сохраняем task_id до перехода статуса
        task_id = getattr(current_node, 'celery_task_id', None)
        
        # Переводим в cancelled
        await self.transition_stage(
            doc_id=doc_id,
            stage=stage,
            new_status=StageStatus.CANCELLED
        )
        
        # Cascade: останавливаем последующие этапы
        await self._cascade_reset_downstream(doc_id, stage)
        
        if document is not None:
            await self._cancel_stage_commands(doc_id, document.ingest_generation, stage)

        # Возвращаем task_id для отмены в Celery
        return task_id

    async def _cancel_stage_commands(self, doc_id: UUID, generation: int, stage: str) -> None:
        from app.models.rag_ingest import RAGIngestOutbox, RAGIngestRun, RAGIngestStageOutbox, RAGIngestStageRun

        run = await self.session.scalar(select(RAGIngestRun).where(
            RAGIngestRun.doc_id == doc_id, RAGIngestRun.generation == generation,
            RAGIngestRun.status.in_(("queued", "running")),
        ))
        if run is None:
            return
        stages = (stage, f"index.{stage.split('.', 1)[1]}") if stage.startswith("embed.") else (stage,)
        pipeline = stage in {"extract", "normalize", "chunk"}
        now = datetime.now(timezone.utc)
        stage_rows = (await self.session.scalars(select(RAGIngestStageRun).where(
            RAGIngestStageRun.run_id == run.id,
        ))).all()
        active = {"pending", "queued", "processing"}
        for item in stage_rows:
            if item.status in active and (pipeline or item.stage_key in stages):
                item.status = "cancelled"
                item.finished_at = now
        commands = update(RAGIngestStageOutbox).where(
            RAGIngestStageOutbox.run_id == run.id, RAGIngestStageOutbox.status.in_(("pending", "dispatched")),
        )
        if not pipeline:
            commands = commands.where(RAGIngestStageOutbox.stage_key.in_(stages))
        await self.session.execute(commands.values(status="cancelled"))
        if pipeline:
            await self.session.execute(update(RAGIngestOutbox).where(
                RAGIngestOutbox.run_id == run.id, RAGIngestOutbox.status == "pending",
            ).values(status="cancelled"))
            run.status = "cancelled"
            run.finished_at = now
        elif stage_rows and all(item.status not in active for item in stage_rows):
            if any(item.status == "failed" for item in stage_rows):
                run.status = "failed"
            elif any(item.status == "completed" and item.stage_key.startswith("index.") for item in stage_rows):
                run.status = "completed"
            else:
                run.status = "cancelled"
            run.finished_at = now

    async def stop_ingest(self, doc_id: UUID) -> Dict[str, Any]:
        """
        Stop all active ingest stages (queued/processing) for a document.

        Returns:
            {
                "stopped_stages": list[str],
                "task_ids": list[str],  # Celery task ids to revoke
            }
        """
        # Fence workers that are already doing network/model work. Revoking a
        # Celery task is best effort; the generation check is the durable stop.
        document = (await self.session.execute(
            select(RAGDocument).where(RAGDocument.id == doc_id).with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if document is not None:
            document.ingest_generation = int(document.ingest_generation or 0) + 1
            from app.models.rag_ingest import (
                RAGIngestRun, RAGIngestOutbox, RAGIngestStageRun, RAGIngestStageOutbox,
            )
            now = datetime.now(timezone.utc)
            runs = (await self.session.execute(
                select(RAGIngestRun).where(
                    RAGIngestRun.doc_id == doc_id,
                    RAGIngestRun.status.in_(["queued", "running"]),
                ).with_for_update()
            )).scalars().all()
            run_ids = [run.id for run in runs]
            for run in runs:
                run.status = "cancelled"
                run.error_short = "stopped by user"
                run.finished_at = now
            if run_ids:
                run_commands = (await self.session.execute(
                    select(RAGIngestOutbox).where(RAGIngestOutbox.run_id.in_(run_ids))
                )).scalars().all()
                stage_commands = (await self.session.execute(
                    select(RAGIngestStageOutbox).where(RAGIngestStageOutbox.run_id.in_(run_ids))
                )).scalars().all()
                stage_runs = (await self.session.execute(
                    select(RAGIngestStageRun).where(RAGIngestStageRun.run_id.in_(run_ids))
                )).scalars().all()
                for command in [*run_commands, *stage_commands]:
                    if command.status in {"pending", "dispatched"}:
                        command.status = "cancelled"
                for stage_run in stage_runs:
                    if stage_run.status in {"pending", "queued", "processing"}:
                        stage_run.status = "cancelled"
                        stage_run.finished_at = now

        nodes = await self.status_repo.get_nodes_by_doc_id(doc_id)
        stopped_stages: list[str] = []
        task_ids: list[str] = []

        active_statuses = {
            StageStatus.PENDING.value,
            StageStatus.QUEUED.value,
            StageStatus.PROCESSING.value,
        }

        for node in nodes:
            if node.node_type == "memory" and node.node_key in {"knowledge", "graph"}:
                continue  # Independent LongMemory commands are cancelled by a newer delete operation.
            stage = self._format_stage_name(node.node_type, node.node_key)
            if node.status not in active_statuses:
                continue

            if getattr(node, "celery_task_id", None):
                task_ids.append(str(node.celery_task_id))

            await self.transition_stage(
                doc_id=doc_id,
                stage=stage,
                new_status=StageStatus.CANCELLED,
            )
            stopped_stages.append(stage)

        return {
            "stopped_stages": stopped_stages,
            "task_ids": task_ids,
        }
    
    async def retry_stage(self, doc_id: UUID, stage: str) -> None:
        """
        Перезапустить этап (failed/cancelled -> queued)
        
        Args:
            doc_id: ID документа
            stage: Название этапа
        """
        logger.info(f"Retrying stage {stage} for document {doc_id}")
        await self._lock_document_row(doc_id)

        await self.transition_stage(
            doc_id=doc_id,
            stage=stage,
            new_status=StageStatus.QUEUED,
        )

        if stage.startswith('embed.'):
            model_key = stage.replace('embed.', '', 1)  # Только первое вхождение
            await self._reset_stage_if_needed(
                doc_id,
                f'index.{model_key}',
                StageStatus.PENDING,
                force=True,
            )
            return

        if stage.startswith('index.'):
            return

        await self._cascade_reset_downstream(doc_id, stage, reset_to_pending=True)

    async def archive_document(self, doc_id: UUID) -> None:
        """Архивировать документ."""
        logger.info(f"Archiving document {doc_id}")
        await self._lock_document_row(doc_id)

        await self.status_repo.upsert_node(
            doc_id=doc_id,
            node_type='archive',
            node_key='archive',
            status=StageStatus.COMPLETED.value,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
        )
        await self._update_aggregate_status(doc_id)

    async def unarchive_document(self, doc_id: UUID) -> None:
        """Разархивировать документ."""
        logger.info(f"Unarchiving document {doc_id}")
        await self._lock_document_row(doc_id)

        await self.status_repo.delete_node(doc_id, 'archive', 'archive')
        await self._update_aggregate_status(doc_id)

    async def get_document_status(self, doc_id: UUID) -> Dict[str, Any]:
        return await build_document_status(self.status_repo, doc_id)

    async def _cascade_reset_downstream(
        self,
        doc_id: UUID,
        failed_stage: str,
        reset_to_pending: bool = False,
    ) -> None:
        """Сбросить статусы последующих этапов при ошибке или отмене."""
        target_status = StageStatus.PENDING if reset_to_pending else StageStatus.CANCELLED

        if failed_stage.startswith('embed.'):
            model = failed_stage.replace('embed.', '', 1)  # Только первое вхождение
            await self._reset_stage_if_needed(
                doc_id,
                f'index.{model}',
                target_status,
                force=target_status == StageStatus.PENDING,
            )
            return

        if failed_stage.startswith('index.'):
            return

        stage_order = ['upload', 'extract', 'normalize', 'chunk']

        if failed_stage not in stage_order:
            return

        failed_index = stage_order.index(failed_stage)

        for stage_name in stage_order[failed_index + 1:]:
            await self._reset_stage_if_needed(
                doc_id,
                stage_name,
                target_status,
                force=target_status == StageStatus.PENDING,
            )

        embedding_nodes = await self.status_repo.get_embedding_nodes(doc_id)
        for node in embedding_nodes:
            await self._reset_stage_if_needed(
                doc_id,
                f'embed.{node.node_key}',
                target_status,
                force=target_status == StageStatus.PENDING,
            )
            await self._reset_stage_if_needed(
                doc_id,
                f'index.{node.node_key}',
                target_status,
                force=target_status == StageStatus.PENDING,
            )

    async def _reset_stage_if_needed(
        self,
        doc_id: UUID,
        stage: str,
        target_status: StageStatus,
        force: bool = False,
    ) -> None:
        """Сбросить статус этапа, если он не в финальном состоянии."""
        await self._lock_document_row(doc_id)
        node_type, node_key = self._split_stage_name(stage)

        current_node = await self.status_repo.get_node(doc_id, node_type, node_key)

        if current_node:
            if not force and current_node.status in (
                StageStatus.COMPLETED.value,
                StageStatus.CANCELLED.value,
            ):
                return

            current_node.status = target_status.value
            if target_status == StageStatus.PENDING:
                current_node.started_at = None
                current_node.finished_at = None
                current_node.error_short = None
                current_node.metrics_json = None
            elif target_status == StageStatus.CANCELLED:
                current_node.finished_at = datetime.now(timezone.utc)
            current_node.updated_at = datetime.now(timezone.utc)
            await self.session.flush()
        else:
            await self.status_repo.upsert_node(
                doc_id=doc_id,
                node_type=node_type,
                node_key=node_key,
                status=target_status.value,
                started_at=None,
                finished_at=datetime.now(timezone.utc) if target_status == StageStatus.CANCELLED else None,
                error_short=None,
                metrics_json=None,
            )

    async def _update_aggregate_status(self, doc_id: UUID) -> None:
        """Пересчитать и обновить агрегированный статус документа."""
        # Serialize aggregate calculations before reading stage nodes. Without
        # this lock, concurrent model branches can each observe the other as
        # still running and both persist a stale `processing` projection.
        document = await self._lock_document_row(doc_id)
        if document is None:
            return
        pipeline_nodes = await self.status_repo.get_pipeline_nodes(doc_id)
        embedding_nodes = await self.status_repo.get_embedding_nodes(doc_id)
        index_nodes = await self.status_repo.get_index_nodes(doc_id)
        archive_node = await self.status_repo.get_node(doc_id, "archive", "archive")

        target_models = await self._get_target_models(doc_id)
        default_alias, secondary_alias, model_availability = await self._resolve_status_model_context(doc_id)

        agg_status, agg_details = calculate_aggregate_status(
            doc_id=doc_id,
            pipeline_nodes=pipeline_nodes,
            embedding_nodes=embedding_nodes,
            target_models=target_models,
            index_nodes=index_nodes,
            archived=archive_node is not None,
            default_model_alias=default_alias,
            tenant_secondary_model_alias=secondary_alias,
            model_availability=model_availability,
        )
        current_versions = await self._get_current_model_versions(target_models)
        current_fingerprints = await self._get_current_model_fingerprints(target_models)
        self._annotate_stale_models(agg_details, index_nodes, current_versions, target_models, current_fingerprints)

        # Читаем текущий статус для дедупликации
        prev_result = await self.session.execute(
            select(RAGDocument.tenant_id, RAGDocument.agg_status, RAGDocument.agg_details_json)
            .where(RAGDocument.id == doc_id)
        )
        prev_row = prev_result.one_or_none()
        tenant_id = prev_row[0] if prev_row else None
        prev_agg_status = prev_row[1] if prev_row else None
        prev_effective = (prev_row[2] or {}).get("effective_status") if prev_row else None

        new_effective = agg_details.get("effective_status")
        status_changed = (agg_status != prev_agg_status) or (new_effective != prev_effective)

        lifecycle_status = {
            "uploaded": "uploaded",
            "processing": "processing",
            "ready": "ready",
            "partial": "processed",
            "failed": "failed",
            "archived": "archived",
        }.get(agg_status)
        document_values = {
            "agg_status": agg_status,
            "agg_details_json": agg_details,
        }
        # Keep the legacy lifecycle field a valid projection of the graph for
        # old API consumers and SQL filters.  Never erase an explicit archive
        # with a non-archive aggregate.
        if lifecycle_status:
            document_values["status"] = lifecycle_status

        await self.session.execute(
            update(RAGDocument)
            .where(RAGDocument.id == doc_id)
            .values(**document_values)
        )

        # Публикуем только если пользователь-видимый статус изменился
        if self.event_publisher and tenant_id and status_changed:
            self._queue_post_commit(events=[{
                "kind": "aggregate", "doc_id": str(doc_id), "tenant_id": str(tenant_id),
                "agg_status": agg_status, "agg_details": agg_details,
            }])

        await self._refresh_collection_statuses_for_document(doc_id)

        logger.debug(f"Updated aggregate status for {doc_id}: {agg_status}")

    async def _resolve_status_model_context(
        self, doc_id: UUID
    ) -> tuple[Optional[str], Optional[str], Dict[str, bool]]:
        """Resolve default/secondary embedding aliases and serving availability map."""
        tenant_id = None
        tenant_row = await self.session.execute(
            select(RAGDocument.tenant_id).where(RAGDocument.id == doc_id)
        )
        tenant_id = tenant_row.scalar_one_or_none()

        default_q = await self.session.execute(
            select(ModelRegistry.alias)
            .where(
                (ModelRegistry.type == ModelType.EMBEDDING)
                & (ModelRegistry.default_for_type == True)
                & (ModelRegistry.enabled == True)
                & (ModelRegistry.status == ModelStatus.AVAILABLE)
                & (ModelRegistry.deleted_at.is_(None))
            )
            .limit(1)
        )
        default_alias = default_q.scalar_one_or_none()

        secondary_alias: Optional[str] = None
        if tenant_id:
            tenant_q = await self.session.execute(
                select(Tenants.embedding_model_alias).where(Tenants.id == tenant_id)
            )
            secondary_alias = tenant_q.scalar_one_or_none()

        aliases = {a for a in [default_alias, secondary_alias] if a}
        model_availability: Dict[str, bool] = {}
        if aliases:
            rows = await self.session.execute(
                select(
                    ModelRegistry.alias,
                    ModelRegistry.enabled,
                    ModelRegistry.status,
                    ModelRegistry.health_status,
                    ModelRegistry.deleted_at,
                ).where(ModelRegistry.alias.in_(list(aliases)))
            )
            for alias, enabled, status, health_status, deleted_at in rows.all():
                available = bool(
                    alias
                    and enabled
                    and deleted_at is None
                    and status == ModelStatus.AVAILABLE
                    and health_status == HealthStatus.HEALTHY
                )
                model_availability[str(alias)] = available

        return default_alias, secondary_alias, model_availability

    @staticmethod
    def _annotate_stale_models(
        agg_details: Dict[str, Any],
        index_nodes: List[Any],
        current_versions: Dict[str, str],
        target_models: List[str],
        current_fingerprints: Dict[str, str] | None = None,
    ) -> None:
        stale_models: List[str] = []
        for node in index_nodes:
            alias = str(getattr(node, "node_key", "") or "")
            if not alias or alias not in target_models:
                continue
            indexed_version = getattr(node, "model_version", None)
            current_version = current_versions.get(alias)
            indexed_fingerprint = (getattr(node, "metrics_json", None) or {}).get("embedding_fingerprint")
            current_fingerprint = (current_fingerprints or {}).get(alias)
            if ((indexed_version and current_version and indexed_version != current_version)
                    or (current_fingerprint and indexed_fingerprint != current_fingerprint)):
                stale_models.append(alias)

        stale_models = sorted(set(stale_models))
        agg_details["stale_models"] = stale_models
        counters = agg_details.setdefault("counters", {})
        counters["stale_models"] = len(stale_models)
        if stale_models and agg_details.get("policy") == "all_index_ready":
            agg_details["policy"] = "index_ready_but_stale"

    async def _get_current_model_fingerprints(self, aliases: List[str]) -> Dict[str, str]:
        from app.models.model_registry import Model
        from app.services.model_capabilities import embedding_fingerprint
        if not aliases:
            return {}
        rows = (await self.session.execute(select(Model).where(Model.alias.in_(aliases)))).scalars().all()
        result = {}
        for model in rows:
            try:
                result[model.alias] = embedding_fingerprint(model)
            except ValueError:
                continue  # Unknown capabilities need verification, never a guessed dimension.
        return result

    async def _get_current_model_versions(self, model_aliases: List[str]) -> Dict[str, str]:
        aliases = [a for a in model_aliases if a]
        if not aliases:
            return {}
        from app.models.model_registry import ModelRegistry

        result = await self.session.execute(
            select(ModelRegistry.alias, ModelRegistry.model_version).where(
                ModelRegistry.alias.in_(aliases)
            )
        )
        return {
            str(row[0]): str(row[1])
            for row in result.all()
            if row[0] and row[1]
        }

    async def _refresh_collection_statuses_for_document(self, doc_id: UUID) -> None:
        """Schedule readiness refresh after commit, without locking collections here."""
        from sqlalchemy import text

        result = await self.session.execute(
            text(
                "SELECT dcm.collection_id AS id "
                "FROM document_collection_memberships dcm "
                "WHERE dcm.source_id = :doc_id"
            ),
            {"doc_id": doc_id},
        )
        collection_ids = [row.id for row in result.mappings().all()]
        if collection_ids:
            self._queue_post_commit(collection_ids=collection_ids)

    async def _get_target_models(self, doc_id: UUID) -> List[str]:
        """Получить список target-моделей для документа."""
        return await self.target_models.get_target_models(doc_id)

    async def get_target_models_for_tenant(self, tenant_id: UUID) -> List[str]:
        """Resolve effective embedding models for a tenant: global default + optional tenant-specific model."""
        return await self.target_models.get_target_models_for_tenant(tenant_id)
