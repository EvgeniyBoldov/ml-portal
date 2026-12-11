# FIXED — журнал изменений сессии 2026-12-10

Все изменения, внесённые за сессию (интеграция dcplaner MCP + фиксы чата/коллекций/тулзов).
Пара к `FINDINGS.md` (там — нерешённые находки / техдолг).

**Состояние git:** ветка `askostyuchenko`, на 3 коммита впереди `main` (`dd07b5b1`):
`cab5127c "fixes"`, `9359048b "123"`, `12795143 "123"` + незакоммиченный working tree
(2 веб-файла — UI выбор режима MCP). Суммарное расхождение от main: **41 код-файл
(+2071 / −88) + 2 док-файла** (`FINDINGS.md`, `FIXED.md`) — итого 43 файла (полный список — в приложении).
Ничего не запушено.

---

## A. Код — MCP direct-режим (интеграция dcplaner)

Нативное подключение к внешнему MCP-серверу через HTTP-транспорт аутентификации (без
платформенного adapter/broker). Новый режим подключения MCP-провайдера:
`adapter` (дефолт, shim+broker) / `direct` (нативный внешний сервер).

**Новое:**
- `services/mcp_direct_auth.py` (+106) — канонические аксессоры: `mcp_connection_mode(instance)`,
  `is_direct_mcp_provider(instance)`, `transport_auth_headers(auth_type, payload)`.
- Миграция `migrations/versions/0224_mcp_connection_mode.py` (+31) — колонка
  `mcp_connection_mode` в `tool_instances` (применена к БД).

**Модель / схемы / API:**
- `models/tool_instance.py` (+8) — колонка `mcp_connection_mode` (server_default `'adapter'`) +
  CheckConstraint `ck_mcp_connection_mode`.
- `schemas/tool_instances.py` (+12) — поле в Create/Update/ListItem/Response + валидатор
  (разрешено только для mcp-коннекторов).
- `api/v1/routers/admin/tool_instances.py` (+8) — проброс в list/create/get/update.
- `agents/contracts.py` (+3) — `ProviderExecutionTarget.mcp_connection_mode`.

**Исполнение (direct-ветка):**
- `agents/operation_executor.py` (+218) — direct-режим: per-chat токен `X-Action-Token` из
  `ctx.extra["run_credential_overrides"]` (по slug провайдера); `_merge_direct_mcp_args` вычищает
  платформенные routing-поля (у dcplaner `additionalProperties: false`); кэш MCP-сессий изолирован
  по auth-идентичности (`_mcp_session_cache_key` = sha256 от auth_headers).
- `agents/operation_builder.py` (+20) — direct-ветка.
- `services/mcp_jsonrpc_client.py` (+61) — параметр `auth_headers` в `mcp_initialize` / `mcp_call_tool`.
- Двухслойная auth: транспортный `Authorization: Bearer` из Credential провайдера (PLATFORM_FIRST)
  + per-chat `X-Action-Token` из run-scoped A2A credentials.

**Discovery / health:**
- `services/health/adapters.py` (+46) — `MCPHealthAdapter` поддержка direct.
- `services/tool_instance/health_service.py` (+37), `services/tool_discovery_service.py` (+44) — wiring.
- `api/v1/routers/admin/collections_core.py` (+18) — SQL-discovery flow несёт credential провайдера
  (`auth_headers` в `mcp_initialize` / `mcp_call_tool`).
- `workers/tasks_health.py` (+2 / −1) — регистрация `MCPHealthAdapter(session)`.

**Тесты:** `test_mcp_direct_auth.py` (новый, +486), `test_health_adapters.py` (+98),
`test_admin_collections_core_router.py` (+37), `test_admin_tool_instances_http.py` (+1).

---

## B. Код — Risk-классификация (анинотации dcplaner)

- `agents/mcp_discovery.py` (+10) — приоритет `risk_level`: валидный `x-runtime` → MCP-анинотации
  (`destructive`→`risky`, `read_only`→`safe`) → `unclassified` (исключается из графа). Ручное
  значение в БД приоритетнее (coalesce в `_upsert`). Добавлен `_normalize_policy_risk`.
- Тесты: `test_mcp_discovery_runtime_flags.py` (+82), `test_tool_discovery_service.py` (+16).

---

## C. Код — delete_collection: hard delete deprecated-коллекции (фикс 404)

**Проблема.** В UI: Коллекции → `dcplaner` → «Удалить» → чекбокс «Удалить сейчас»
(`DELETE /api/v1/admin/lifecycle/collection/{id}?mode=hard&force=true`) → **404 Not Found**.
Коллекция в статусе `deprecated` не удалялась hard-delete'ом вообще.

**Причина.** Цепочка `hard_delete` → `delete_collection(slug)` → `get_by_slug(slug)`. Метод
`get_by_slug` по умолчанию фильтрует `is_active=True AND lifecycle_status != 'deprecated'`, поэтому
deprecated-коллекция «не находилась» → `ValueError("not_found")` → 404. Тот же корень ломал
GC-задачу `deprecated-entities-cleanup` (тихо пропускала not_found).

**Исправление.** Проброс параметра `include_inactive` через цепочку удаления:
1. `services/collection/lifecycle_service.py` (+10) — kwarg `include_inactive: bool = False`,
   проброс в `get_by_slug(slug, include_inactive=include_inactive)`.
2. `services/collection_service.py` (+7) — тот же kwarg, проброс в lifecycle.
3. `services/lifecycle_admin_service.py` (+4) — `hard_delete` вызывает
   `delete_collection(collection.slug, drop_table=True, include_inactive=True)`.

Slug в `collections` глобально уникален (`uq_collections_slug`) → `scalar_one_or_none` безопасен.

**Тесты:** добавлены `test_hard_delete_collection_accepts_deprecated_collection`,
`test_hard_delete_collection_raises_when_delete_reports_not_found`
(`test_lifecycle_admin_service.py` +63); обновлены `test_hard_delete_collection_unbinds_agents_and_drops_table`
(`test_lifecycle_admin_service_extended.py` +4), `test_delete_collection_delegates`
(`test_collection_service.py` +9).

**Проверка:** 814 тестов (collection/lifecycle) зелёные; живой dry-run с rollback; UI подтвердил
успешное удаление. **Побочный эффект:** GC `deprecated-entities-cleanup` теперь тоже может
hard-delete deprecated-коллекции.

**Не путать** с латентным багом tenant-cascade (id вместо slug) — он в `FINDINGS.md`, не исправлялся.

---

## D. Код — delete_instance: guard 409 + зачистка discovered_tools

- `services/tool_instance_service.py` —
  1. Удаление инстанса, привязанного к коллекции, вместо сырого 500 (FK violation
     `fk_collections_data_instance_id_tool_instances`) отдаёт **409 `ProtectedError`** со списком
     блокирующих коллекций.
  2. Явный `DELETE` discovered_tools провайдера перед удалением инстанса — иначе сироты остаются
     (см. `FINDINGS.md`: FK drift, каскада в БД нет). Proper-фикс (миграция FK) — решение не принято.
- Тесты: `test_tool_instance_service_guards.py` (+74).

---

## E. Код — Model verify fallback

- `services/model_metadata_service.py` (+18) — origin fallback health probe (ранний блокер чата;
  проверено healthy).

---

## F. Код — инфра / startup

- `core/startup.py` (+44) — startup-таск `ensure_s3_buckets`: создаёт MinIO-бакеты
  `chat-uploads`, `rag`, `artifacts`.

---

## G. Данные / конфиг / инфра (не код)

- `system_llm_roles`: все 9 ролей → `llm.chat.default` (ранний блокер чата).
- MinIO-бакеты созданы: `chat-uploads`, `rag`, `artifacts`.
- Регистрация dcplaner (через скрипты): MCP-провайдер, Credential (bearer, platform owner),
  data-инстанс, коллекция (тип `api`), onboard 4 тулзов, привязка к агенту `dcplaner-expert`,
  версия 1 published+current.
- Миграция `0224_mcp_connection_mode` применена к БД.
- Зачистка dcplaner: hard delete deprecated-коллекции (через починенный UI), удаление 4 осиротевших
  `discovered_tools` (ручной SQL).

---

## H. Временные скрипты (`scripts_tmp/`, закоммичены в `9359048b`)

`e2e_dcplaner_direct.py`, `raw_dcplaner_probe.py`, `register_dcplaner_stage1-4.py`,
`verify_dcplaner_graph.py` — E2E-проверка и регистрация/верификация dcplaner. Не часть продуктового
кода (черновик для отладки).

---

## I. UI — выбор режима подключения MCP (frontend)

**Проблема.** При создании MCP-коннектора через UI поля для выбора режима подключения не было вовсе,
поэтому `mcp_connection_mode` всегда получал дефолт `adapter`. Из-за этого dcplaner (внешний
нативный MCP-сервер) уходил в **Unhealthy**: в `adapter`-режиме health-check не подставляет Bearer-токен
→ dcplaner отвечает `401`.

**Исправление.** В форму создания/редактирования коннектора добавлено поле-селект «Режим подключения
MCP» (`adapter` / `direct`), отображается только при `connector_type === 'mcp'`. Пользователь может
перевести коннектор в `direct` через UI.

**Изменённые файлы (только frontend, БД не менялась):**
- `apps/web/src/shared/api/toolInstances.ts` (+3) — поле `mcp_connection_mode?: string` в интерфейсы
  `ToolInstance`, `ToolInstanceCreate`, `ToolInstanceUpdate`.
- `apps/web/src/domains/admin/pages/InstancePage.tsx` (+30/−1):
  - новый `FieldConfig`-селект в блоке «Классификация» (опции Adapter / Direct, с tooltip);
  - виден только при `connector_type === 'mcp'` (фильтр через новую производную `isMcpInstance`);
  - проброс в `getInitialFormData` (дефолт `adapter`), `viewData` (view-режим), `transformCreate`,
    `transformUpdate` (шлётся только для MCP, иначе `undefined` — чтобы не словить валидацию бэкенда
    «mcp_connection_mode только для mcp»).

**Проверка:**
- `tsc --noEmit` (внутри frontend-контейнера): **0 ошибок** по всему проекту.
- Vite hot-reload подхватил правку, модуль компилируется без ошибок, dev-сервер отвечает `200`.
- Бэкенд уже принимает `mcp_connection_mode` в create/update (паттерн `^(adapter|direct)$`, только для
  mcp) — из коммита «123».
- Формат креденшала совпал: UI bearer-форма пишет `{"token": …}`, а `transport_auth_headers` его читает.

---

## J. UI — страница «Чат-раны»: трейс чат-ходов в админке (frontend)

**Проблема.** Полный персистентный трейс чат-рана существует на бэкенде
(`GET /admin/runtime-runs`, `GET /admin/runtime-runs/{run_id}` — все
`runtime_execution_events` хода: preflight, planner LLM-вызовы, schema_validation-
ошибки, synthesis), но фронт эти эндпоинты не вызывал нигде (grep 0 совпадений).
Чат-ран, упавший до запуска агента (как planning-провал `00000000-…-de8daff7aa00`),
не виден ни в `/admin/agent-runs` (только `agent_execution`-события), ни где-либо
ещё — только API/БД/логи контейнера.

**Исправление.** Минимальные frontend-правки, бэкенд не менялся:
- `apps/web/src/shared/api/admin.ts` (+28) — типы `ChatRunListItem`, `ChatRunDetail`
  и `chatRunsApi` (`list` с limit/offset, `get` с limit=2000) под существующие
  `/admin/runtime-runs`.
- `apps/web/src/domains/admin/pages/ChatRunsPage.tsx` (новый) — список чат-ранов:
  run_id, chat_id, время запуска, уровень логирования; клиентская пагинация
  (DataTable), refetch 15с; клик по строке → трейс. Колонки RUN ID / ЧАТ выводят
  полный UUID (моноширинный `<code>`, ширина 340px) — без усечения.
- `apps/web/src/domains/admin/pages/ChatRunPage.tsx` (новый) — трейс рана:
  переиспользуются `ExecutionTrace` + `TraceInspector` + `downloadTraceLog`
  («Скачать лог») + `replayRuntimeJournal` (паттерн `MemoryJobPage`/`RunChat`);
  чат-журнал универсален для projection (run/orchestrator/route_policy/
  planner_iteration/llm_call/plan/synthesis_run — те же entity_type, что у
  песочницы). Для незавершённого рана (нет `run_end`) — поллинг 5с; при
  `has_more` — пометка об усечении (показаны первые 2000 событий).
- `apps/web/src/app/router.tsx` (+4) — lazy-импорты и роуты `chat-runs`,
  `chat-runs/:id`.
- `apps/web/src/domains/admin/components/AdminSidebar.tsx` (+1) — пункт
  «Чат-раны» в группе «Мониторинг».

**Проверка:**
- `tsc --noEmit` (frontend-контейнер): **0 ошибок**.
- Smoke-тест API (логин admin → `GET /admin/runtime-runs` → `GET /admin/runtime-runs/{run_id}`):
  список содержит провалившийся ран (chat `0cc124af-…`), деталь отдаёт 51 событие
  (`run_start` → `run_end`), `has_more: false`.
- Vite HMR подхватил правки, новые модули компилируются (`200`), тесты не затронуты.

---

## Приложение — полный список файлов (`git diff main --stat`)

```
 apps/api/src/app/agents/contracts.py               |   3 +
 apps/api/src/app/agents/mcp_discovery.py           |  10 +-
 apps/api/src/app/agents/operation_builder.py       |  20 +-
 apps/api/src/app/agents/operation_executor.py      | 218 ++++++++-
 .../app/api/v1/routers/admin/collections_core.py   |  18 +-
 .../src/app/api/v1/routers/admin/tool_instances.py |   8 +
 apps/api/src/app/core/startup.py                   |  44 ++
 .../versions/0224_mcp_connection_mode.py           |  31 ++
 apps/api/src/app/models/tool_instance.py           |   8 +
 apps/api/src/app/schemas/tool_instances.py         |  12 +
 apps/api/src/app/services/collection/lifecycle_service.py |  10 +-
 apps/api/src/app/services/collection_service.py    |   7 +-
 apps/api/src/app/services/health/adapters.py       |  46 +-
 apps/api/src/app/services/lifecycle_admin_service.py |   4 +-
 apps/api/src/app/services/mcp_direct_auth.py       | 106 +++++
 apps/api/src/app/services/mcp_jsonrpc_client.py    |  61 --
 apps/api/src/app/services/model_metadata_service.py |  18 +-
 apps/api/src/app/services/tool_discovery_service.py |  44 +-
 apps/api/src/app/services/tool_instance/health_service.py |  37 +-
 apps/api/src/app/services/tool_instance_service.py |  38 ++
 apps/api/src/app/workers/tasks_health.py           |   2 +-
 .../integration/test_admin_tool_instances_http.py  |   1 +
 .../unit/test_admin_collections_core_router.py     |  37 +-
 apps/api/tests/unit/test_collection_service.py     |   9 +-
 apps/api/tests/unit/test_health_adapters.py        |  98 ++++-
 .../api/tests/unit/test_lifecycle_admin_service.py |  63 +++
 .../unit/test_lifecycle_admin_service_extended.py  |   4 +-
 .../api/tests/unit/test_mcp_direct_auth.py         | 486 +++++++++++++++++++++
 .../tests/unit/test_mcp_discovery_runtime_flags.py |  82 ++++
 .../tests/unit/test_tool_discovery_service.py      |  16 +-
 .../unit/test_tool_instance_service_guards.py      |  74 ++++
 apps/web/src/domains/admin/pages/InstancePage.tsx  |  31 +-
 apps/web/src/shared/api/toolInstances.ts           |   3 +
 docker-compose.yml                                 |   2 +-
 scripts_tmp/e2e_dcplaner_direct.py                 | 156 +++++++
 scripts_tmp/raw_dcplaner_probe.py                  |  64 +++
 scripts_tmp/register_dcplaner_stage1.py            |  68 +++
 scripts_tmp/register_dcplaner_stage2.py            |  77 ++++
 scripts_tmp/register_dcplaner_stage3.py            |  35 ++
 scripts_tmp/register_dcplaner_stage4.py            |  58 ++
 scripts_tmp/verify_dcplaner_graph.py               |  50 +++
 41 files changed, 2071 insertions(+), 88 deletions(-)
```