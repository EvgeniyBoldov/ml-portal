# ML Portal Documentation

Open work and architectural questions are tracked in the [root TODO](../TODO.md).
Documents below describe current behavior and contracts.


## Start Here
- [Platform Overview](PLATFORM_OVERVIEW.md) — обзор платформы и бизнес-контуров
- [Корпоративный глоссарий](GLOSSARY.md) — определения из документов
- [Термины разработки](DEVELOPER_TERMS.md) — понятия реализации портала

## Admin Guides
- [Admin Docs Index](admin/README.md) — навигация для администраторов
- [Environment Setup](admin/ENV.md) — как подготовить `.env`
- [Build Guide](admin/BUILD.md) — как собрать сервисы
- [Run Guide](admin/RUN.md) — как запускать и останавливать стенд

## Role-based Guides
- [User Guide](guides/USER_GUIDE.md) — работа пользователя в системе
- [Admin Guide](guides/ADMIN_GUIDE.md) — управление доступами и эксплуатацией
- [AI Engineer Guide](guides/AI_ENGINEER_GUIDE.md) — runtime/data/tool контуры

## Architecture
- [Data Model](architecture/DATA_MODEL.md)
- [Agent Runtime](architecture/AGENT_RUNTIME.md)
- [Authentication and Sessions](architecture/AUTHENTICATION.md)
- [ADR: TurnPreflight Routing](architecture/ADR_TURN_PREFLIGHT_ROUTING.md)
- [Flows](architecture/FLOWS.md)
- [Collection Asset Refactor](architecture/COLLECTION_ASSET_REFACTOR.md)
- [MCP Credential Flow](architecture/MCP_CREDENTIAL_FLOW.md)
- [DCBox MCP](architecture/DCBOX_MCP.md)
- [Sandbox Runtime](architecture/SANDBOX_RUNTIME.md)
- [Runtime Interactions](architecture/RUNTIME_INTERACTIONS.md)
- [Runtime Memory](architecture/RUNTIME_MEMORY.md)
- [Runtime Tool Results and Data Workspace](architecture/RUNTIME_TOOL_RESULTS.md)
- [Memory](architecture/MEMORY.md) — текущие диалоговые и документные memory-контуры
- [Chat Context Memory](architecture/CHAT_CONTEXT_MEMORY.md)
- [Memory Risks and Accepted Decisions](architecture/MEMORY_RISKS.md)
- [Chat File Attachments](architecture/CHAT_FILE_ATTACHMENTS.md)
- [File Data: Document-local Search](architecture/FILE_DATA.md)

## Development Rules
- [Repository Guidelines](../AGENTS.md) — руководство для участников и coding agents; команды, границы архитектуры и ссылки на правила
- [Testing](TESTING.md) — уровни тестов, размещение и обычный цикл проверки
- [Backend Rules](backend/RULES.md)
- [Backend Patterns](backend/PATTERNS.md)
- [Tool Developer Guide](backend/TOOL_DEVELOPER_GUIDE.md)
- [Tool Developer Rules](backend/TOOL_DEVELOPER_RULES.md)
- [Frontend Rules](frontend/RULES.md)
- [Frontend Patterns](frontend/PATTERNS.md)

## Implementation Notes
- [Base Functionality](implementation/base-functionality/)

