"""Policy and public errors for A2A user confirmation."""

CONFIRMATION_NOT_ALLOWED = "confirmation_not_allowed"
INPUT_REQUIRED = "input_required"
CONFIRMATION_DECLINED = "confirmation_declined"
CONFIRMATION_EXPIRED = "confirmation_expired"
CONFIRMATION_ERRORS = {
    CONFIRMATION_NOT_ALLOWED: (
        "Операция требует подтверждения, но поручение запущено без возможности взаимодействия с пользователем."
    ),
    INPUT_REQUIRED: "Для выполнения поручения требуется уточнение пользователя.",
    CONFIRMATION_DECLINED: "Пользователь отклонил операцию. Поручение остановлено.",
    CONFIRMATION_EXPIRED: "Время на подтверждение операции истекло. Поручение остановлено.",
}


def confirmation_failure(code: str) -> dict[str, str]:
    return {"code": code, "content": CONFIRMATION_ERRORS[code]}
