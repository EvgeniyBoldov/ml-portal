# chat_bot_experiment — консольный симулятор Telegram-бота поверх A2A

Мини-приложение для эксперимента со схемой, которая позже будет прикручена к
реальному Telegram-боту. Чат симулируется в консоли: сообщения уходят в
ml-portal как **A2A-задачи**, ответ возвращается и печатается в «чат».

## Что делает

1. Берёт описание чата (`create_json`) из `config.py`:
   ```python
   CREATE_JSON = {
       "chat_name": 'Установка и настройка МДЗ "Соболь"',
       "users": [
           {"mail": "aasmirnov@rt-dc.ru", "role": "admin", "username": "aasmirnov"},
           {"mail": None, "role": "user", "username": "admin"},
       ],
       "action_token": "vnxWKah3QDKoxJ4SClZXlwJGIhkQsWpQnYrxzHbSIw4",
   }
   ```
2. `/user <username>` переключает активного пользователя — от чьего имени
   (`mail`/`username`/`role`) уходят последующие сообщения. Переключение —
   между `username` из json.
3. Любой текст отправляется в ml-portal как A2A-задача (`POST /a2a/tasks`),
   дожидаётся терминального состояния опросом `GET /a2a/tasks/{id}` и печатается.

`action_token` (per-chat токен dcplaner) подставляется в каждую задачу как
run-credential: портал расшифровывает его и подставляет заголовок
`X-Action-Token` во все MCP-вызовы провайдера `dcplaner` в рамках рана.

## Файлы

| Файл | Назначение |
|------|------------|
| `config.py` | Все настройки эксперимента (жёстко, без аргументов CLI) |
| `chat_bot.py` | REPL «чата»: переключение пользователей, отправка/приём сообщений |
| `a2a_client.py` | A2A-клиент + шифрование run-credential (зеркало `a2a_run_token_crypto.py`) |
| `requirements.txt` | Зависимости: `requests`, `cryptography` |

## Запуск

Все настройки задаются в `config.py` — аргументов командной строки нет.

1. Откройте `config.py` и заполните `MLP_TOKEN` — интеграционный токен портала
   (`mlp_int_…`, создаётся в UI: админка → Платформа → Настройки → вкладка
   «Токены интеграций» → «Выпустить токен»).
2. Создайте виртуальное окружение и установите зависимости (однократно):

```bash
cd scripts/chat_bot_experiment
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

3. Запустите:

```bash
.venv/bin/python chat_bot.py
```

Остальные настройки в `config.py` (при необходимости поправьте):

```
API_URL             базовый URL API (по умолчанию http://localhost:8000/api/v1)
SOURCE_SLUG         slug MCP-инстанса для X-Action-Token (по умолчанию dcplaner)
AGENT               slug агента для прямой маршрутизации (по умолчанию dcplaner-expert)
POLL_TIMEOUT        таймаут ожидания ответа, сек (по умолчанию 180)
QUEUED_HINT_SECONDS через сколько секунд в queued напомнить про beat (по умолчанию 20)
```

## Маршрутизация: planner или напрямую

`AGENT` в `config.py` определяет, как портал обрабатывает задачу:

* `AGENT = None` — **платформенный путь (planner)**: задача уходит в durable
  runtime, planner сам решает, какого агента задействовать; доступна история
  диалога. Нужны beat и таска `durable-runtime-dispatch` (см. «Предусловия»).
* `AGENT = "dcplaner-expert"` — **прямой путь (direct)**: задача уходит сразу
  указанному агенту, минуя planner; текст сообщения агент получает как вход
  задачи (`data.text`).

Условия прямого пути:

1. У агента должен быть включён режим запуска **A2A**: админка → Агенты →
   карточка агента → «Способы запуска» → чекбокс **A2A**. Без него платформа
   молча игнорирует слаг и роутит задачу через planner (задача не отклоняется —
   просто слаг не применяется).
2. У агента должна быть опубликованная версия.
3. RBAC-правило «Агент» для интеграции (см. раздел ниже).

Особенности прямого пути:

* задача диспетчеризуется сразу (inline-диспетч на admission) и не зависит от
  beat и `durable-runtime-dispatch`; periodic-таска `shadow-invocation-dispatch`
  («Отправка запросов Shadow») нужна только как механизм восстановления при
  сбоях брокера;
* **история диалога не передаётся** — каждое сообщение независимая задача;
* агент отвечает по своей миссии (instructions карточки агента), результат —
  его ответ (строка) либо структурированный JSON;
* `reply_to` (push-доставка) для прямого пути не поддерживается — только
  опрос `GET /a2a/tasks/{id}` (бот так и работает).

## Команды чата

```
/user <username>   переключить активного пользователя
/users             список участников (→ текущий)
/help              справка
/exit              выход
<любой текст>      отправить команду в ml-portal
```

## обязательные предусловия деплоя

Платформенный путь (planner, `AGENT = None`) идёт через **durable runtime**,
поэтому для сквозной работы нужно:

1. **Интеграционный токен** `mlp_int_…` — создаётся в UI портала:
   *Platform Settings → Integration Tokens*. Он же — bearer авторизации A2A.
2. **`DURABLE_RUNTIME_ENABLED=True`** в `.env` + перезапуск API. По умолчанию
   `False` — тогда `POST /a2a/tasks` отвечает `503 Durable runtime admission is
   disabled`. (Чат портала при этом работает: он идёт in-process через
   `chat_runtime_runner`, а не через durable runtime.)
3. **Запущенный beat** — `make dev-beat-up` (это `docker compose --profile
   scheduler up -d beat`). ⚠️ Обычный `make dev-up` beat НЕ поднимает: сервис
   `beat` объявлен под профилем `scheduler`, а `dev-up` выполняет
   `docker compose up -d` без этого профиля. Поэтому после `make dev-down
   dev-up` отдельно выполните `make dev-beat-up`. Платформенный рантайм
   диспетчеризуется только periodic-задачей `durable-runtime-dispatch`
   (раз в 5 с). Без beat задача принимается (202), но навсегда остаётся
   в статусе `queued`.
4. **RBAC-права интеграции на тулзы dcplaner** — см. раздел ниже. Без них агент
   `dcplaner-expert` помечается `blocked_by_rbac`, и бот отвечает только
   системными тулзами (история чата, файлы, память), не трогая dcplaner.

## Доступ к тулзам dcplaner (RBAC интеграции)

A2A-ран выполняется от имени **runtime-владельца интеграции** — аккаунта
`@integration:<id>` с `auth_provider='integration'`. Это происходит, потому что
`user.mail` из `create_json` не сопоставляется ни с одним пользователем портала:
on-behalf-of матчится **только по email** (`_match_on_behalf_user`), а
`aasmirnov@rt-dc.ru` в БД нет, у `admin` — `mail=None`. Переключение `/user`
этого не меняет: пока у выбранного пользователя нет реального `mail` портала,
ран всегда пойдёт от интеграционного owner.

**Ключевой нюанс RBAC.** Интеграционный аккаунт видит **только правила уровня
`integration`** (`owner_integration_id`); platform/tenant/user-правила к нему
**не применяются** (`permission_service.resolve_permissions` грузит их лишь для
не-интеграционных аккаунтов). Поэтому даже существующее platform-правило
«разрешить агента `dcplaner-expert`» для интеграции не действует: агент
помечается `blocked_by_rbac`, планировщик не может его выбрать.

**Что выдать в UI** — админка → «Права доступа» → «Создать правило». Для
интеграции `chat_bot` нужно **два** правила, «Для кого» = «Интеграция» →
`chat_bot`, «Решение» = «Разрешить доступ»:

| Тип ресурса | Ресурс | Что открывает |
|---|---|---|
| **Агент** | `dcplaner_expert` (slug `dcplaner-expert`) | право планировщику делегировать запрос агенту |
| **Коллекция** | `DCPlaner` (slug `dcplaner`) | доступ к тулзам dcplaner |

Нужны **оба**:
* без правила «Агент» планировщик не делегирует запрос агенту (он `unavailable`);
* без правила «Коллекция» агент запустится, но тулзы dcplaner не подтянутся —
  рантайм-доступ к MCP-операциям выводится из доступа к коллекции
  (agent → allowed_collections → mcp-провайдер → discovered tools), а для
  интеграции `default_collection_allow=False`.

*Альтернатива:* указать в `create_json` у пользователя реальный `mail`,
совпадающий с email пользователя портала (напр. `admin@test.com`). Тогда ран
пойдёт от этого пользователя и на него подействуют platform/user-правила. Но
текущий `create_json` (неизвестный mail / `mail=None`) всегда откатывается на
интеграционного owner.

## Как это работает (цепочка)

```
CLI ──POST /a2a/tasks──▶ ml-portal
                          ├─ auth: integration token (mlp_int_…) или JWT
                          ├─ credentials: X-Action-Token расшифровывается
                          │    ключом из bearer-токена, хранится per-run
                          ├─ agent = None → платформенный путь:
                          │    data валидируется как AssignmentData {text,…}
                          │    создаётся durable run (status=queued)
                          │    beat ──dispatch_durable_runtime──▶ worker
                          │      ──execute segment──▶ planner → агент → MCP
                          └─ agent = "dcplaner-expert" (и у агента есть
                             режим A2A) → прямой путь:
                               создаётся shadow-invocation (queued)
                               inline-диспетч ──▶ worker ──▶ агент → MCP
                               (без planner и без истории диалога)
CLI ──GET /a2a/tasks/{id}──▶ status: queued → running → succeeded/failed
```

Шифрование `action_token` (в `a2a_client.encrypt_run_credential`) повторяет
серверное `app/services/a2a_run_token_crypto.py`:
HKDF-SHA256(ikm=bearer, salt=`ml-portal-a2a-run-credential`,
info=`a2a-run-credential-v1`) → AES-256-GCM, AAD=`a2a-run-token-v1|{task_id}`,
блоб = base64(version‖nonce‖ciphertext+tag).

## Примечания

* `source_slug` run-credential должен совпадать со slug MCP-инстанса в
  `tool_instances` (для dcplaner это `dcplaner`, не `dcplaner-mcp`).
* On-behalf-of: портал сопоставляет `user.mail` с существующим пользователем
  портала. Если mail не найден (как `aasmirnov@rt-dc.ru` в текущей БД), рантайм
  работает от имени runtime-владельца интеграции — это штатное поведение.
* `task_id` генерируется уникальным на каждое сообщение (`msg-<uuid>`);
  повтор одного `task_id` с другим текстом даст `409`.
