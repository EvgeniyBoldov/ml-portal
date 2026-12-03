"""Push terminal durable events to the configured agent connector."""
import asyncio
import logging

import httpx

from app.core.config import get_settings
from app.models.durable_runtime import DurableRuntimeEvent
from app.schemas.external_assignment import DeliveryConnector
from app.services.a2a_results import result_payload
from app.services.durable_runtime_service import DurableRuntimeService
from app.workers.session_factory import get_worker_session

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 8


async def deliver_result(client: httpx.AsyncClient, event: DurableRuntimeEvent) -> None:
    task = event.recipient["a2a"]
    key = DeliveryConnector.model_validate(task["reply_to"]).key
    route = get_settings().A2A_RESULT_ROUTES.get(key)
    status = None
    retryable = route is None
    if route is not None and event.attempts <= MAX_ATTEMPTS:
        try:
            async with asyncio.timeout(10):
                response = await client.post(
                    str(route.url), json=result_payload(event),
                    headers={"Authorization": f"Bearer {route.token.get_secret_value()}"},
                )
            status = response.status_code
            retryable = status == 429 or 500 <= status < 600
        except (TimeoutError, httpx.RequestError):
            retryable = True

    async with get_worker_session() as session:
        service = DurableRuntimeService(session)
        if status == 204:
            if await service.ack_outgoing(event.id, claim_id=event.claim_id):
                logger.info(
                    "a2a_result_delivered task_id=%r run_id=%s event_id=%s connector=%s",
                    task["task_id"], event.run_id, event.id, key,
                )
        else:
            retry_after = 5 * 2 ** (event.attempts - 1) if retryable and event.attempts < MAX_ATTEMPTS else None
            await service.fail_a2a_delivery(event.id, event.claim_id, retry_after=retry_after)
            logger.warning(
                "a2a_result_delivery_failed task_id=%r run_id=%s event_id=%s connector=%s "
                "http_status=%s attempt=%s retry_after=%s",
                task["task_id"], event.run_id, event.id, key, status, event.attempts, retry_after,
            )
        await session.commit()


async def deliver_pending_results() -> None:
    async with get_worker_session() as session:
        events = await DurableRuntimeService(session).claim_outgoing("a2a", limit=10, a2a=True)
        await session.commit()
    if events:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            outcomes = await asyncio.gather(*(deliver_result(client, event) for event in events), return_exceptions=True)
        for event, outcome in zip(events, outcomes):
            if isinstance(outcome, BaseException):
                logger.error("a2a_result_delivery_worker_failed event_id=%s", event.id, exc_info=outcome)
