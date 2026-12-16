"""Public representation of terminal platform A2A tasks."""
from app.models.durable_runtime import DurableRuntimeEvent


def result_payload(event: DurableRuntimeEvent) -> dict:
    task = event.recipient["a2a"]
    payload = {
        "event_id": str(event.id),
        "task_id": task["task_id"],
        "conversation_id": task["conversation_id"],
    }
    if event.kind == "completed" and task.get("agent") and "direct_result" in event.payload:
        return {**payload, "status": "succeeded", "result": event.payload["direct_result"]}
    content = event.payload.get("content")
    if event.kind == "completed" and isinstance(content, str) and content.strip():
        return {**payload, "status": "succeeded", "result": {"text": content}}

    codes = {
        "cancelled": ("cancelled", "Поручение отменено."),
        "completed": ("empty_result", "Почемучка вернула пустой результат."),
    }
    code, message = codes.get(event.kind, ("execution_failed", "Не удалось выполнить поручение."))
    if event.kind == "failed":
        code = event.payload.get("code", code)
        content = content or event.payload.get("error")
        if isinstance(content, str) and content.strip():
            message = content
    return {**payload, "status": "failed", "error": {"code": code, "message": message}}
