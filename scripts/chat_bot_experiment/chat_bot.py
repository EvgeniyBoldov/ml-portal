"""Консольный симулятор чат-бота (Telegram-фаза) поверх A2A ml-portal.

Сценарий эксперимента:
  1. Описание чата (``create_json``), токен портала и прочие параметры заданы
     жёстко в ``config.py`` — аргументов командной строки нет.
  2. Команда ``/user <username>`` переключает активного пользователя — от чьего
     имени уходят последующие сообщения (переключение между username из json).
  3. Любое другое сообщение отправляется в ml-portal как A2A-задача, дожидаётся
     ответа и выводится в «чат».

Перед запуском:
  * заполните ``MLP_TOKEN`` в ``config.py`` (интеграционный токен ``mlp_int_…``,
    создаётся в UI: Platform Settings → Integration Tokens);
  * поднимите beat (``make dev-beat-up``) — без него A2A-задачи платформенного
    пути зависают в статусе ``queued``. Обычный ``make dev-up`` beat НЕ
    поднимает: сервис ``beat`` объявлен под профилем ``scheduler``.

Запуск:
    python3 chat_bot.py
"""

import hashlib
import json
import time
import uuid
from typing import Optional

import config
from a2a_client import A2AClient, A2AError, encrypt_run_credential


def conversation_id_for(chat_name: str) -> str:
    """Стабильный идентификатор диалога без пробелов (ограничение TaskIdentifier)."""
    digest = hashlib.sha256(chat_name.encode("utf-8")).hexdigest()[:16]
    return f"tg-{digest}"


def build_credentials(
    client: A2AClient,
    *,
    task_id: str,
    action_token: Optional[str],
    source_slug: str,
) -> Optional[list]:
    """Собрать поле credentials с зашифрованным X-Action-Token (если есть токен)."""
    if not action_token:
        return None
    payload = {"token": action_token, "header": "X-Action-Token"}
    encrypted = encrypt_run_credential(
        bearer_token=client.bearer_token, task_id=task_id, payload=payload,
    )
    return [{
        "source_slug": source_slug,
        "auth_type": "token",
        "token": encrypted,
    }]


def format_answer(result: object) -> str:
    """Достать человекочитаемый текст из результата задачи.

    Платформенный путь возвращает ``{"text": …}``; прямой путь агента —
    его ответ (строка) либо структурированный JSON.
    """
    if result is None:
        return "(пустой ответ)"
    if isinstance(result, str):
        return result.strip() or "(пустой ответ)"
    if isinstance(result, dict):
        text = result.get("text")
        if isinstance(text, str) and text.strip():
            return text
        return json.dumps(result, ensure_ascii=False, indent=2)
    return str(result)


def print_banner(chat: dict, conversation_id: str) -> None:
    chat_name = chat.get("chat_name", "(без названия)")
    users = chat.get("users", [])
    print("╭" + "─" * 60)
    print(f"│ Чат: {chat_name}")
    if users:
        roster = ", ".join(
            f"{u.get('username', '?')} ({u.get('role', '?')})" for u in users
        )
        print(f"│ Участники: {roster}")
    print(f"│ conversation_id: {conversation_id}")
    print("╰" + "─" * 60)
    print("Команды: /user <username> · /users · /help · /exit")
    print()


def handle_command(line: str, state: dict) -> bool:
    """ОбработатьSlash-команду. Возвращает False, если нужно выйти."""
    parts = line.split(maxsplit=1)
    command = parts[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command in {"/exit", "/quit", "/q"}:
        print("Выход из чата. Пока!")
        return False

    if command == "/help":
        print("  /user <username>  — переключить активного пользователя")
        print("  /users            — показать список участников")
        print("  /help             — эта справка")
        print("  /exit             — выйти")
        print("  любой текст       — отправить команду в ml-portal (A2A)")
        return True

    if command == "/users":
        for user in state["users"]:
            marker = "→" if user is state["current_user"] else " "
            print(f" {marker} {user.get('username', '?')} ({user.get('role', '?')})"
                  f" mail={user.get('mail')}")
        return True

    if command == "/user":
        if not argument:
            print("Укажите username: /user <username>")
            return True
        match = next(
            (u for u in state["users"]
             if str(u.get("username", "")).lower() == argument.lower()),
            None,
        )
        if match is None:
            known = ", ".join(str(u.get("username", "?")) for u in state["users"])
            print(f"Пользователь '{argument}' не найден. Доступны: {known}")
            return True
        state["current_user"] = match
        print(f"Активный пользователь: {match.get('username')} ({match.get('role')})")
        return True

    print(f"Неизвестная команда: {command}. Наберите /help.")
    return True


def send_and_wait(
    client: A2AClient,
    *,
    chat: dict,
    conversation_id: str,
    current_user: dict,
    text: str,
    source_slug: str,
    agent: Optional[str],
    poll_timeout: float,
) -> None:
    """Отправить одно сообщение и напечатать ответ из чата."""
    task_id = f"msg-{uuid.uuid4().hex}"
    action_token = chat.get("action_token")
    credentials = build_credentials(
        client, task_id=task_id, action_token=action_token, source_slug=source_slug,
    )

    print(f"  ⏳ Отправляю в ml-portal (task {task_id})…")
    try:
        client.send_task(
            task_id=task_id,
            conversation_id=conversation_id,
            text=text,
            user=current_user,
            agent=agent,
            credentials=credentials,
        )
    except A2AError as exc:
        print(f"  ✖ Портал отклонил задачу: {exc.detail}")
        return

    started = time.monotonic()

    def on_status(task_state: dict) -> None:
        status = task_state.get("status")
        elapsed = time.monotonic() - started
        if status == "queued" and elapsed > config.QUEUED_HINT_SECONDS:
            print(f"  ⏳ {status} уже {elapsed:.0f}с — проверьте, что beat запущен "
                  "(docker compose --profile scheduler up -d beat)")
        else:
            print(f"  ⏳ Статус: {status} ({elapsed:.0f}с)")

    try:
        final = client.poll_task(task_id, timeout=poll_timeout, on_status=on_status)
    except A2AError as exc:
        print(f"  ✖ Ошибка опроса задачи: {exc.detail}")
        return

    status = final.get("status")
    print()
    if status == "succeeded":
        print(f"🤖 Бот: {format_answer(final.get('result'))}")
    elif status == "failed":
        error = final.get("error") or {}
        code = error.get("code", "execution_failed")
        message = error.get("message", "Не удалось выполнить поручение.")
        print(f"🤖 Бот: ✖ Ошибка [{code}] {message}")
    elif status == "cancelled":
        print("🤖 Бот: поручение отменено.")
    else:
        print(f"🤖 Бот: ⏳ задача не завершилась за отведённое время "
              f"(последний статус: {status}).")
    print()


def main() -> None:
    token = (config.MLP_TOKEN or "").strip()
    if not token:
        raise SystemExit(
            "Укажите интеграционный токен портала в config.py: MLP_TOKEN (mlp_int_…)."
        )

    chat = config.CREATE_JSON
    users = chat.get("users", [])
    if not users:
        raise SystemExit("В config.CREATE_JSON нет списка users.")

    client = A2AClient(config.API_URL, token)
    conversation_id = conversation_id_for(str(chat.get("chat_name", "")))

    state = {"users": users, "current_user": users[0]}
    print_banner(chat, conversation_id)
    print(f"Активный пользователь: {state['current_user'].get('username')} "
          f"({state['current_user'].get('role')})")
    print()

    while True:
        username = state["current_user"].get("username", "?")
        try:
            line = input(f"[{username}] > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nВыход из чата. Пока!")
            break
        if not line:
            continue
        if line.startswith("/"):
            if not handle_command(line, state):
                break
            continue
        send_and_wait(
            client,
            chat=chat,
            conversation_id=conversation_id,
            current_user=state["current_user"],
            text=line,
            source_slug=config.SOURCE_SLUG,
            agent=config.AGENT,
            poll_timeout=config.POLL_TIMEOUT,
        )


if __name__ == "__main__":
    main()
