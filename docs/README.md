# ML Portal Documentation

Open work and unresolved architectural questions are tracked in the [root TODO](../TODO.md).
Documents below describe current behavior and contracts. For a cross-domain technical orientation, start with the [Architecture Map](architecture/ARCHITECTURE_MAP.md); read the linked owning contract for details.

## Start Here
- [A2A task contract](integrations/clouds-agent/CONTRACT.md) — submitting and polling external tasks for the platform and individual agents
- [Backend Architecture](BACKEND_ARCHITECTURE.md) — backend contracts and implementation boundaries
- [Embedding Model Management](EMBEDDING_MODEL_MANAGEMENT.md) — model registry and document-memory encoder lifecycle
- [Prompt References](prompts/README.md) — optional prompt text and runtime source-of-truth locations
- [Platform Overview](PLATFORM_OVERVIEW.md) — обзор платформы и бизнес-контуров
- [Корпоративный глоссарий](GLOSSARY.md) — определения из документов
- [Термины разработки](DEVELOPER_TERMS.md) — понятия реализации портала

## Admin Guides
- [Admin Docs Index](admin/README.md) — навигация для администраторов
- [Environment Setup](admin/ENV.md) — как подготовить `.env`
- [Build Guide](admin/BUILD.md) — как собрать сервисы
- [Run Guide](admin/RUN.md) — как запускать и останавливать стенд
- [Release Workflow](admin/RELEASE_WORKFLOW.md) — сборка, публикация и выкладка production-релиза
- [Deployment Checklist](admin/DEPLOY_CHECKLIST.md) — production preflight, smoke checks and rollback
- [Production Host Setup](admin/PRODUCTION_HOST_SETUP.md) — настройка production host and deployment controller

## Role-based Guides
- [User Guide](guides/USER_GUIDE.md) — работа пользователя в системе
- [Admin Guide](guides/ADMIN_GUIDE.md) — управление доступами и эксплуатацией
- [AI Engineer Guide](guides/AI_ENGINEER_GUIDE.md) — runtime/data/tool контуры

## Architecture

### Orientation and core model
- [Architecture Map](architecture/ARCHITECTURE_MAP.md) — system boundaries, invariants and source-of-truth map
- [Data Model](architecture/DATA_MODEL.md) — canonical entities and relationships
- [Flows](architecture/FLOWS.md) — lifecycle, routing and integration flows
- [ADR: TurnPreflight Routing](architecture/ADR_TURN_PREFLIGHT_ROUTING.md) — accepted routing decision
- [ADR: RootRoutePolicy Recommendation](architecture/ADR_ROOT_ROUTE_RECOMMENDATION.md) — accepted advisory policy contract; TurnPreflight remains final router
- [ADR: Runtime Trace Entity Tree](architecture/ADR_RUNTIME_TRACE_ENTITY_TREE.md) — accepted trace hierarchy decision

### Runtime and chat
- [Agent Runtime](architecture/AGENT_RUNTIME.md)
- [Runtime Interactions](architecture/RUNTIME_INTERACTIONS.md) — clarification, confirmation and resume contract
- [Chat Turn Lifecycle](architecture/CHAT_TURN_LIFECYCLE.md) — persisted turn status, runtime stages, per-run SSE and global reconciled status stream
- [Durable Runtime](architecture/DURABLE_RUNTIME.md) — messenger admission, scoped continuation and event delivery
- [Runtime Tool Results and Data Workspace](architecture/RUNTIME_TOOL_RESULTS.md)
- [Runtime Trace Specification](architecture/RUNTIME_TRACE_SPEC.md)
- [Chat Context Memory](architecture/CHAT_CONTEXT_MEMORY.md)
- [Chat File Attachments](architecture/CHAT_FILE_ATTACHMENTS.md)
- [Chat Runtime Error Contract](architecture/CHAT_RUNTIME_ERROR_CONTRACT.md)
- [SSE Status Streams](architecture/SSE_STATUS_STREAMS.md)
- [Sandbox Runtime](architecture/SANDBOX_RUNTIME.md)

### Identity, data and integrations
- [Authentication and Sessions](architecture/AUTHENTICATION.md)
- [Memory](architecture/MEMORY.md) — document LongMemory and dialog memory boundaries
- [Runtime Memory](architecture/RUNTIME_MEMORY.md)
- [Memory Risks and Accepted Decisions](architecture/MEMORY_RISKS.md)
- [File Data: Document-local Search](architecture/FILE_DATA.md)
- [MCP Credential Flow](architecture/MCP_CREDENTIAL_FLOW.md)
- [MCP Runtime Flags](MCP_RUNTIME_FLAGS.md) — operation risk and credential scope contract
- [Shared HTTP MCP Adapter](architecture/MCP_ADAPTER.md)
- [Atlassian MCP Adapter](architecture/ATLASSIAN_MCP_ADAPTER.md)
- [DCBox MCP](architecture/DCBOX_MCP.md)
- [Clouds Gateway MCP](architecture/CLOUDS_MCP.md)
- [Outlook MCP](architecture/OUTLOOK_MCP.md)
- [GitLab MCP](architecture/GITLAB_MCP.md)
- [ML Inference MCP](architecture/ML_INFERENCE_MCP.md)
- [Health Monitoring](architecture/HEALTH_MONITORING.md)
- [Collection Access and Runtime Binding](architecture/COLLECTION_ACCESS.md) — access rules and provider resolution

## Development Rules
- [Repository Guidelines](REPOSITORY_GUIDELINES.md) — руководство для участников и coding agents; команды, границы архитектуры и ссылки на правила
- [Testing](TESTING.md) — уровни тестов, размещение и обычный цикл проверки
- [Backend Rules](backend/RULES.md)
- [Backend Patterns](backend/PATTERNS.md)
- [Tool Developer Guide](backend/TOOL_DEVELOPER_GUIDE.md)
- [Tool Developer Rules](backend/TOOL_DEVELOPER_RULES.md)
- [Frontend Rules](frontend/RULES.md)
- [Frontend Patterns](frontend/PATTERNS.md)

## Entity Reference
- [Base Functionality](implementation/base-functionality/)
- [Collection Template](collections/TEMPLATE_COLLECTION.md) — collection metadata and publishing template
