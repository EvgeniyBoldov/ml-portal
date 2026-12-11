from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.api.v1.routers.admin.agent_runs import _response_trace_events
from app.models.runtime_observability import RuntimeExecutionEvent
from app.schemas.admin_external_requests import ExternalRequestTimelineItem


def test_response_trace_keeps_durable_segments_and_background_events_separate():
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    first_pause, second_pause = uuid4(), uuid4()
    timeline = [
        ExternalRequestTimelineItem(
            id=pause_id, pause_id=pause_id, kind="waiting_timer",
            occurred_at=start + timedelta(seconds=offset),
            resolved_at=start + timedelta(seconds=offset + 1),
        )
        for pause_id, offset in [(first_pause, 4), (second_pause, 10)]
    ]
    timeline.append(ExternalRequestTimelineItem(
        id=uuid4(), kind="completed", occurred_at=start + timedelta(seconds=15),
    ))

    def event(sequence, kind, *, origin="chat", **payload):
        return RuntimeExecutionEvent(
            sequence=sequence, event_type=kind, origin=origin,
            occurred_at=start + timedelta(seconds=sequence), payload=payload,
        )

    events = [
        event(1, "run_start"),
        event(2, "planner_iteration_start"),
        event(3, "status", stage="timer_paused", pause_id=str(first_pause)),
        event(4, "run_end", status="waiting_timer"),
        event(6, "run_start"),
        event(7, "status", stage="timer_resumed", pause_id=str(first_pause)),
        event(8, "status", stage="timer_paused", pause_id=str(second_pause)),
        event(9, "run_end", status="waiting_timer"),
        event(12, "run_start"),
        event(13, "planner_iteration_start"),
        event(14, "final_answer_marker"),
        event(16, "run_end", status="completed"),
        event(17, "agent_start", origin="worker"),
    ]

    assert [
        [row.sequence for row in _response_trace_events(events, answer, timeline)]
        for answer in timeline
    ] == [[1, 2, 3, 4], [6, 7, 8, 9], [12, 13, 14, 16]]
    assert _response_trace_events([], timeline[0], timeline) == []
