# Repository Guidelines

## Local Review Materials

The user calls `/mnt/d/DROP/` «дроп» (drop). This directory contains production logs and other materials the user provides for inspection. When asked to check «дроп», look in this directory.

## Documentation & Architecture

Use the [documentation index](README.md) to find material. For cross-domain work, start with the [architecture map](architecture/ARCHITECTURE_MAP.md); for product roles and business domains, see the [platform overview](PLATFORM_OVERVIEW.md). Read only the relevant domain contracts and the [backend rules](backend/RULES.md) or [frontend rules](frontend/RULES.md) for the area being changed. This guide summarizes repository conventions; detailed contracts belong in their owning documents. Update those documents when behavior changes, and report discrepancies between code and documentation rather than silently redesigning the subsystem.

## Project Structure & Module Organization

- `apps/api/src/app/`: FastAPI backend, models, Alembic migrations, Celery workers, and agent runtime. Keep HTTP validation in `api/`, business logic in `services/`, and queries in `repositories/`.
- `apps/api/tests/`: `unit/`, `integration/`, and `eval/` suites.
- `apps/web/src/`: React/TypeScript `app/`, `domains/`, `entities/`, and `shared/`; reuse `shared/ui/`. Playwright scenarios live in `apps/web/e2e-tests/`.
- `infra/`, `mcp/`, and `scripts/`: infrastructure, connectors, and operational tooling.

## Architectural Boundaries

- Follow [runtime architecture](architecture/AGENT_RUNTIME.md) and the [TurnPreflight ADR](architecture/ADR_TURN_PREFLIGHT_ROUTING.md): root routing precedes planning; orchestration owns task lifecycle.
- Use canonical collection/operation resolution from [Flows](architecture/FLOWS.md). Public collection operations use `collection_slug`; execution bindings stay internal.
- Preserve the separate persistence surfaces in [Memory](architecture/MEMORY.md): document LongMemory is a shared corpus for portal users, dialog facts come from validated evidence, and traces are not memory. `memory.search` selects shared corpus indexes by chat scope; it is not ACL-filtered. Ordinary RAG collections keep their own access checks.
- Derive structured LLM contracts from Pydantic models as described in [Backend Architecture](BACKEND_ARCHITECTURE.md); avoid independent handwritten schema copies.

## Build, Test, and Development Commands

From the root: `make env`, `make dev-base`, `make dev-build`, and `make dev-up` configure, build, and start development. Use `make dev-migrate` for migrations and `make dev-logs` for logs. See [setup](admin/ENV.md) and [run instructions](admin/RUN.md).

Run `make test` for backend/frontend tests; `make test-e2e` runs Playwright. In `apps/web/`, use `npm run type-check`, `npm run lint`, `npm run format:check`, and `npm run build`. For an architectural or externally visible contract change, the corresponding documentation and focused tests/checks are completion requirements; do not report the change complete until both are updated and pass.

## Coding Style & Testing

Python uses four spaces, type hints, async APIs, and `snake_case`; repositories never commit. Respect documented `db_session`/`db_uow` transaction ownership. TypeScript uses two spaces, strict types, Prettier, ESLint, and `PascalCase.tsx`. Use CSS Modules, shared tokens, centralized query keys, and `EntityPageV2`/`Tab` for new admin pages.

Use pytest/pytest-asyncio (`test_*.py`), Vitest/Testing Library (`*.test.ts[x]`), and Playwright (`*.e2e.ts`). Cover regressions and critical access flows. `make test-runtime-core` requires 70% coverage for selected modules.

## Commits, Reviews & Configuration

Use specific imperative commit subjects. PRs explain behavior, validation, migrations, documentation changes, and relevant issues; include screenshots for UI changes.

Never commit secrets or dumps. Reuse permission/credential resolution: `User > Tenant > Default`; tenant identity alone is not an access boundary. Production release targets belong to the GitLab checkout.
