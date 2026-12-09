# Environment Setup

Этот документ описывает переменные из `env.example` и их назначение.

## 1. Как подготовить `.env`

```bash
make env
```

После этого отредактируй `.env`.

## 2. Минимум для старта dev

Обязательно задать валидные значения:
- `POSTGRES_PASSWORD`
- `DATABASE_URL`
- `ASYNC_DB_URL`
- `JWT_SECRET`
- `DEFAULT_ADMIN_LOGIN`
- `DEFAULT_ADMIN_PASSWORD`
- `MINIO_ROOT_PASSWORD`

## 3. Переменные по группам

## General
- `ENV` — окружение (`local`, `development` или `production`); по умолчанию `production`, режим разработки задаётся явно.
- `DEBUG` — debug-режим backend; production требует `false`.
- `LOG_LEVEL` — уровень логирования.

## Postgres (primary)
- `POSTGRES_DB` — имя основной БД контейнера `postgres`.
- `POSTGRES_USER` — пользователь основной БД.
- `POSTGRES_PASSWORD` — пароль основной БД.
- `DATABASE_URL` — sync SQLAlchemy DSN для API/воркера.
- `ASYNC_DB_URL` — async SQLAlchemy DSN.

## Postgres (runtime tool results)
- `TOOL_RESULTS_POSTGRES_DB`, `TOOL_RESULTS_POSTGRES_USER`, `TOOL_RESULTS_POSTGRES_PASSWORD` — credentials and database name for the isolated tool-result store.
- `TOOL_RESULTS_DB_URL` — async SQLAlchemy DSN used by runtime result persistence.
- `TOOL_RESULTS_SQL_TIMEOUT_SECONDS` — query timeout for this store.

## Postgres Remote (demo external DB)
- `REMOTE_POSTGRES_HOST` — host удаленной demo-БД для `dbhub-mcp`.
- `REMOTE_POSTGRES_DB` — имя удаленной demo-БД.
- `REMOTE_POSTGRES_USER` — пользователь удаленной demo-БД.
- `REMOTE_POSTGRES_PASSWORD` — пароль удаленной demo-БД.

## Redis / Celery
- `REDIS_URL` — Redis для runtime-хранилищ.
- `CELERY_BROKER_URL` — брокер Celery.
- `CELERY_RESULT_BACKEND` — backend результатов Celery.
- `BEAT` — `1` включает полное расписание Celery Beat; `0` оставляет только восстановление операций LongMemory.

## LDAP (optional)
- `AUTH_LDAP_ENABLED` — enable LDAP authentication.
- `AUTH_LDAP_SERVER_URI`, `AUTH_LDAP_BIND_DN`, `AUTH_LDAP_BIND_PASSWORD` — server and service-account connection.
- `AUTH_LDAP_USER_SEARCH_BASEDN`, `AUTH_LDAP_GROUP_SEARCH_BASEDN`, `AUTH_LDAP_USER_SEARCH_FILTER` — search roots and login filter; keep `{login}` in the filter where the submitted login belongs.
- `AUTH_LDAP_USER_LOGIN_ATTR`, `AUTH_LDAP_USER_EMAIL_ATTR`, `AUTH_LDAP_USER_DISPLAY_NAME_ATTR`, `AUTH_LDAP_GROUP_MEMBER_ATTR` — directory attribute mapping.
- `AUTH_LDAP_USE_TLS`, `AUTH_LDAP_TLS_CA_FILE`, `AUTH_LDAP_TLS_VERIFY`, `AUTH_LDAP_REFERRALS`, `AUTH_LDAP_TIMEOUT_SECONDS` — transport and search behavior. Enable certificate verification in production.
- `AUTH_LDAP_DEFAULT_TENANT_SLUG`, `AUTH_LDAP_DEFAULT_ROLE` — defaults for newly provisioned directory users.
- `AUTH_LDAP_AUTO_CREATE_USERS`, `AUTH_LDAP_UPDATE_PROFILE_ON_LOGIN`, `AUTH_LDAP_SYNC_ENABLED`, `AUTH_LDAP_SYNC_CRON` — provisioning, profile update and scheduled synchronization controls.

## Document extraction
- `DOCLING_URL` — внутренний URL Docling Serve; основной parser backend для поддерживаемых файлов.
- `DOCLING_TIMEOUT_SECONDS` — максимальное ожидание конвертации до переключения на локальный fallback.
- `DOCLING_NUM_THREADS` — число CPU threads для Docling Serve.
- `DOCLING_PORT` — loopback host port published for local API access; production does not publish this port.

## Auth / JWT / PAT / Confirmation
- `JWT_SECRET` — основной секрет для JWT (обязательно заменить в prod).
- `JWT_ALGORITHM` — алгоритм подписи JWT.
- `JWT_ISSUER` — issuer токенов.
- `JWT_AUDIENCE` — audience токенов.
- `JWT_ACCESS_TTL_MINUTES` — TTL access токена.
- `JWT_REFRESH_TTL_DAYS` — TTL refresh токена.
- `JWT_JWKS_JSON` — optional JWKS JSON (если используется внешняя подпись/ротация).
- `JWT_KID` — key id для JWT/JWKS.
- `PAT_ENABLED` — разрешены ли Personal Access Tokens.
- `CREDENTIALS_MASTER_KEY` — ключ шифрования/подписи credential-уровня.
- `CONFIRMATION_SECRET` — секрет confirmation-token (рекомендуется отдельный от JWT).
- `CONFIRMATION_TTL_SECONDS` — TTL confirmation-токена в секундах.

## Password policy
- `PASSWORD_MIN_LENGTH` — минимальная длина пароля.
- `PASSWORD_REQUIRE_UPPERCASE` — требовать uppercase.
- `PASSWORD_REQUIRE_LOWERCASE` — требовать lowercase.
- `PASSWORD_REQUIRE_DIGITS` — требовать цифры.
- `PASSWORD_REQUIRE_SPECIAL` — требовать спецсимволы.
- `PASSWORD_PEPPER` — дополнительный pepper для хеширования.

## Default admin bootstrap
- `DEFAULT_ADMIN_LOGIN` — логин bootstrap-админа.
- `DEFAULT_ADMIN_PASSWORD` — пароль bootstrap-админа.
- `DEFAULT_ADMIN_EMAIL` — email bootstrap-админа.

## Runtime / RBAC
- `RUNTIME_RBAC_ALLOW_UNDEFINED` — поведение для неописанных правил.

## LLM
- `LLM_PROVIDER` — провайдер LLM.
- `LLM_BASE_URL` — endpoint OpenAI-compatible API.
- `LLM_API_KEY` — ключ провайдера.
- `LLM_DEFAULT_MODEL` — модель по умолчанию.
- `LLM_TIMEOUT` — timeout запроса LLM.
- `HTTP_TIMEOUT_SECONDS` — базовый HTTP timeout.
- `HTTP_MAX_RETRIES` — число повторов HTTP.
- `TIMEOUT_SECONDS` — общий fallback timeout.
- `CB_LLM_FAILURES_THRESHOLD` — threshold circuit-breaker LLM.
- `CB_LLM_OPEN_TIMEOUT_SECONDS` — open interval circuit-breaker LLM.
- `CB_LLM_HALF_OPEN_MAX_CALLS` — half-open calls LLM.
- `CB_EMB_FAILURES_THRESHOLD` — threshold circuit-breaker embedding.
- `CB_EMB_OPEN_TIMEOUT_SECONDS` — open interval circuit-breaker embedding.
- `CB_EMB_HALF_OPEN_MAX_CALLS` — half-open calls embedding.

## HippoRAG document memory

- `MEMORY_SEARCH_BACKEND=hipporag` — document-memory backend for API and workers.
- `HIPPO_WORKER_URL=http://hipporag:8080` — internal graph worker endpoint.
- `HIPPO_CALLBACK_URL=http://api:8000/api/v1/internal/hipporag` — API callback URL,
  reachable from the HippoRAG container.
- `HIPPO_TIMEOUT_SECONDS=1800` — worker request timeout and capability lifetime
  basis; indexing can take longer than interactive search.
- `HIPPO_CHUNK_TOKENS=480` — conservative UTF-8 byte limit used by graph chunking.
- `HIPPO_LLM_MAX_ATTEMPTS=3` — total attempts per LLM request in the HippoRAG
  container. Temporary transport/provider failures and invalid output use bounded
  retries; credentials, permissions, unsupported contracts and refusals fail immediately.
- `HIPPO_LLM_RETRY_BASE_SECONDS=2`, `HIPPO_LLM_RETRY_MAX_SECONDS=30` — exponential
  retry delay and maximum local wait. Longer provider `Retry-After` delays are
  deferred to durable operation recovery.
- `HIPPO_OPERATION_MAX_ATTEMPTS=4` — maximum durable document-operation attempts.
- `HIPPO_OPERATION_RETRY_DELAY_SECONDS=60` — minimum delay before recovering a
  failed operation in API/Celery. A longer provider cooldown takes precedence.
- `HIPPO_SEARCH_WORKERS=8` — maximum parallel scope searches within a worker process.
- `HIPPO_PROGRESS_POLL_SECONDS=1` — polling interval for a running document operation.
- `HIPPO_OPERATION_LEASE_SECONDS=60` — operation claim lease before a worker claim can be recovered.

Production keeps `/data` in the named volume `hipporag_data` (SQLite corpus,
graphs, embeddings and extraction cache). There is one graph worker process;
the volume is not intended to be shared by multiple worker replicas.
Native document memory uses the system-default LLM and the embedding model
marked “Использовать для LongMemory” in the application registry, through
capability-authenticated API callbacks. Only one encoder can be selected.
Changing it queues an embedding-only rebuild of the persistent corpus, reusing
saved passages and OpenIE facts. Changing the general embedding default does
not affect LongMemory. Search reports a rebuilding state until the new index
is ready. Model URLs, credentials, context size and vector dimensions are
resolved by the API; production `worker:app` has no provider-model environment
variables. The separate experimental `server:app` remains in the source tree.

## Embeddings
- `EMB_BASE_URL` — base URL embedding-сервиса для API.
- `EMB_MODEL_ALIAS` — алиас embedding модели.
- `EMB_MODEL_PATH` — путь к локальной модели.
- `EMB_MODEL_DIMENSIONS` — размерность embedding.
- `EMB_MODEL_MAX_TOKENS` — max tokens embedding-модели.
- `EMB_MODEL_VERSION` — версия embedding-модели.
- `EMB_MODEL_PARALLELISM` — параллелизм в embedding-сервисе.
- `EMB_BATCH_SIZE` — размер батча embedding.
- `EMB_MAX_WAIT_MS` — max wait для батчинга.
- `EMB_OFFLINE` — offline-режим загрузки моделей.

## Qdrant
- `QDRANT_URL` — URL Qdrant.
- `QDRANT_API_KEY` — API key Qdrant (если включен).

## MinIO / S3
- `MINIO_ROOT_USER` — root user MinIO.
- `MINIO_ROOT_PASSWORD` — root password MinIO.
- `MINIO_CONSOLE_PORT` — внешний HTTP-порт MinIO Console (по умолчанию `9002`).
- `S3_ENDPOINT` — endpoint S3-совместимого хранилища.
- `S3_ACCESS_KEY` — access key.
- `S3_SECRET_KEY` — secret key.
- `S3_SECURE` — использовать HTTPS для S3.
- `S3_BUCKET_RAG` — бакет под RAG-артефакты.
- `S3_BUCKET_ARTIFACTS` — бакет под прочие артефакты.
- `CHAT_ATTACHMENT_RETENTION_DAYS` (30) — возраст чата, после которого плановая очистка удаляет его вложения и связанные производные данные. RAG-документы не затрагиваются.
- `UPLOAD_MAX_BYTES` — лимит загрузки файла.
- `UPLOAD_ALLOWED_MIME` — разрешенные MIME-типы.

## Idempotency
- `IDEMPOTENCY_ENABLED` — включить idempotency.
- `IDEMP_TTL_HOURS` — TTL idempotency ключей.
- `IDEMPOTENCY_MAX_BYTES` — лимит размера payload для idempotency.

## CORS
- `CORS_ALLOW_ORIGINS` — разрешенные origins.

## Frontend (Vite)
- `VITE_API_BASE_URL` — API base URL, обычно относительный `/api/v1`.
- `VITE_API_PROXY_TARGET` — target dev-proxy фронта.
- `VITE_APP_NAME` — имя приложения в UI.
- `VITE_APP_ENV` — окружение фронта.
- `VITE_PORT` — порт Vite.

## Nginx
- `NGINX_PORT_HTTP` — внешний HTTP порт nginx.
- `NGINX_CLIENT_MAX_BODY_SIZE` — max body size.
- `NGINX_PROXY_TIMEOUT` — timeout прокси.

## MCP

URL провайдера, включая порт и путь, задаётся в MCP-коннекторе Portal. Порты публикации Docker нужны для доступа к контейнеру с хоста. У шлюза `mcp-adapter` есть отдельный адрес внешнего MCP, к которому он пересылает вызовы. Этот адрес задаётся в `MCP_ADAPTER_UPSTREAM_URL`. [Настройка шлюза](../architecture/MCP_ADAPTER.md)

- `NETBOX_URL` — URL NetBox для `netbox-mcp-custom`. Credentials с `auth_type=token` передаются через общий broker adapter на каждый вызов; для локальной совместимости raw credentials требуют `MCP_ADAPTER_ALLOW_RAW_CREDENTIALS=true` и `ENV=local|dev|development`.
- `CLOUDS_MCP_PORT` — loopback host port for the Clouds MCP shim (default `8020`). The Clouds Gateway API URL is configured on the linked data connector, not in this variable.
- `CLOUDS_TIMEOUT_SECONDS` — timeout for Clouds Gateway API requests (default `30`).
- `CLOUDS_VERIFY_SSL` — verify the TLS certificate for Clouds Gateway requests (default `true`).
- `CLOUDS_CA_BUNDLE` — optional CA bundle path available inside the MCP container when Clouds uses a private certificate authority.
- `OUTLOOK_TENANT_ID` — UUID арендатора Microsoft Entra для OAuth client credentials.
- `OUTLOOK_MCP_PORT` — локальный порт Outlook MCP (по умолчанию `8021`).
- `OUTLOOK_TIMEOUT_SECONDS` — таймаут запросов к Microsoft Graph и Entra (по умолчанию `20`).
- `GITLAB_MCP_PORT` — локальный порт GitLab MCP (по умолчанию `8022`).
- `GITLAB_TIMEOUT_SECONDS` — таймаут запросов к GitLab API (по умолчанию `20`).
- `GITLAB_CA_BUNDLE` — путь к дополнительному PEM-файлу CA внутри контейнера GitLab MCP.
- `NETBOX_MCP_ENABLED_TOOLS`, `OUTLOOK_MCP_ENABLED_TOOLS`, `GITLAB_MCP_ENABLED_TOOLS` — точные имена инструментов через запятую. Пустое значение включает полный встроенный каталог. Списки в `env.example` можно перенести в production env. Через `MCP_ADAPTER_TOOL_DESCRIPTORS` можно переопределить встроенные дескрипторы, включая уровень риска.
- `JIRA_CA_BUNDLE`, `JIRA_TIMEOUT_SECONDS`, `JIRA_MCP_MAX_RESULTS` — настройки старого самописного Jira MCP (`atlassian-jira-legacy-mcp`).
- URL Jira/Confluence задаются в источниках данных Portal. Adapter получает подтверждённый `source_url` вместе с credentials через broker на каждый вызов. `ATLASSIAN_JIRA_URL`, `ATLASSIAN_CONFLUENCE_URL` и `ATLASSIAN_ALLOWED_URL_DOMAINS` для adapter не нужны. API и adapter используют одинаковые `MCP_CREDENTIAL_BROKER_BASE_URL` / `MCP_CREDENTIAL_BROKER_RESOLVE_PATH` для адреса самого Portal broker; это не адреса источников.
- `ATLASSIAN_JIRA_MCP_ENABLED_TOOLS` / `ATLASSIAN_CONFLUENCE_MCP_ENABLED_TOOLS` — независимые comma-separated allowlists инструментов соответствующих mcp-atlassian services.
- `ATLASSIAN_MCP_TIMEOUT_SECONDS` — timeout обращения адаптера к upstream MCP.
- `ATLASSIAN_JIRA_ADAPTER_PORT` / `ATLASSIAN_CONFLUENCE_ADAPTER_PORT` — локальные host ports adapter services (по умолчанию `8017` и `8018`).
- `VERIFY_SSL`, `NETBOX_CA_BUNDLE`, `NETBOX_TIMEOUT_SECONDS` — параметры контейнера NetBox MCP для его запросов к REST API NetBox. Штатный Compose фиксирует `VERIFY_SSL=false` и таймаут 20 секунд прямо в сервисе. Для передачи этих настроек из env понадобится изменить конфигурацию сервиса.
- `MCP_HTTP_VERIFY_SSL`, `MCP_HTTP_CA_BUNDLE` — проверка TLS и необязательный путь к CA внутри контейнера Portal для исходящих HTTP-соединений, включая **Portal → MCP**, LLM и эмбеддинги. По умолчанию проверка включена, используется системное хранилище сертификатов. Задавайте эти переменные в env при необходимости переопределить настройки.
- `MCP_ADAPTER_UPSTREAM_URL`, `MCP_ADAPTER_PORT`, `MCP_ADAPTER_AUTH_PROFILE` — optional shared HTTP MCP gateway target, host port and auth profile.
- `MCP_ADAPTER_ENABLED_TOOLS` — exact comma-separated tool allowlist; empty publishes no tools and `*` explicitly enables all upstream tools.
- `MCP_ADAPTER_TOKEN_HEADER`, `MCP_ADAPTER_TOKEN_SCHEME`, `MCP_ADAPTER_API_KEY_HEADER`, `MCP_ADAPTER_TARGET_URL_HEADER` — configured upstream auth and source URL headers.
- `MCP_ADAPTER_TOOL_DESCRIPTORS` — JSON map of upstream tool descriptors; every enabled operation needs an explicit `x-runtime.risk_level` of `safe` or `risky`.
- `MCP_ADAPTER_TIMEOUT_SECONDS`, `MCP_ADAPTER_VERIFY_SSL`, `MCP_ADAPTER_CA_BUNDLE` — таймаут, проверка TLS и необязательный CA для отдельного соединения **шлюз `mcp-adapter` → внешний MCP**. По умолчанию таймаут 120 секунд и проверка TLS включена.

## MCP / Runtime Security
- `MCP_CREDENTIAL_BROKER_ENABLED` — local/dev override. В production, staging и других non-local окружениях broker-flow включён принудительно. Если `MCP_CREDENTIAL_BROKER_REQUIRED=true`, broker включается и в local/dev.
- `MCP_CREDENTIAL_BROKER_REQUIRED` — требовать broker token в local/dev; во всех non-local окружениях требование включено принудительно. В production Compose также явно заданы `ENV=production` и `MCP_CREDENTIAL_BROKER_ENABLED=true`.
- `MCP_ALLOW_RAW_CREDENTIAL_FALLBACK` — разрешить legacy raw credential fallback только в local/dev; в non-local окружениях он отключён принудительно.
- `MCP_CREDENTIAL_TOKEN_TTL_SECONDS` — TTL broker access token.
- `MCP_CREDENTIAL_BROKER_BASE_URL` — base URL credential broker endpoint.
- `MCP_CREDENTIAL_BROKER_RESOLVE_PATH` — path resolve endpoint для MCP side.
- `SQL_MCP_REQUIRE_READONLY` — запрет write SQL в SQL MCP shim по умолчанию.

## Collections Runtime
- `COLLECTION_SCHEMA_STALE_HOURS` — через сколько часов SQL schema sync считается stale в runtime readiness contract.

## External assignment integrations

The provider-neutral assignment API is documented in the
[Assignment Integration Contract](../integrations/ASSIGNMENTS_CONTRACT.md).
Managed connector identities and tokens should be configured in **Platform
settings → Integrations**. The following API settings are optional environment
fallbacks and are not present in the sample `.env`:

- `DURABLE_RUNTIME_ENABLED=false` — keep admission disabled until the worker,
  Beat schedule, connector identity and delivery path are ready.
- `DURABLE_RUNTIME_LEASE_SECONDS=900` — worker claim lease (allowed range
  60–86400 seconds).
- `ASSIGNMENT_CONNECTOR_TOKENS` — JSON object mapping `type:id` connector keys
  to fallback bearer secrets. Prefer managed, hashed connector tokens.
- `ASSIGNMENT_REPLY_ROUTES` — JSON object mapping source keys to allowed reply
  connector keys, for example `{"clouds:express":["clouds:express"]}`.

## 4. Prod baseline

Для первого production-релиза минимум:

- `ENV=production`
- `DEBUG=false`
- сложные секреты: `POSTGRES_PASSWORD`, `JWT_SECRET`, `MINIO_ROOT_PASSWORD`, `S3_SECRET_KEY`, `CREDENTIALS_MASTER_KEY`, `CONFIRMATION_SECRET`
- ограниченный `CORS_ALLOW_ORIGINS` (не `*`)
- рабочие `DATABASE_URL`/`ASYNC_DB_URL` на production БД

## 5. Проверка после изменения `.env`

```bash
make down
make up
make ps
docker compose logs --tail=200 api
```

### Chat file context

- `CHAT_FILE_READ_MAX_CHARS` (32000), `CHAT_FILE_READ_MAX_BYTES` (8388608): existing bounded extraction profile limits.
- `CHAT_FILE_EXTRACTION_VERSION` (1): increment when an extraction change must invalidate saved representations.
- `FILE_DATA_MAX_BYTES` (52428800), `FILE_DATA_MAX_CHARS` (500000): complete canonical extraction limits for `file.data.*`; oversize output fails without creating a partial index.
- `FILE_DATA_CHUNK_CHARS` (2000), `FILE_DATA_CHUNK_OVERLAP` (200): private vector index character spans; overlap must be smaller than chunk size.
- `FILE_DATA_INDEX_TTL_SECONDS` (86400): lifetime of private file indexes, enforced at search and collected by an independent hourly cleanup task.
- `ROOT_CONTEXT_MAX_TOOL_CALLS` (6): root-role contextual tool-loop limit.
- `CHAT_HISTORY_PAGE_LIMIT` (20), `CHAT_HISTORY_MESSAGE_MAX_CHARS` (4000): bounded explicit history reads.
- `SYNTHESIS_MAX_FILES` (8): maximum new files in one synthesis response.

Migration 0195 adds representation/run-context tables and updates active root/synthesis
prompts while preserving model and call settings. Existing files acquire representations
on explicit reads; no bulk extraction or HippoRAG indexing is performed.
