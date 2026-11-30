# ML Portal

ML Portal is a web application for configuring and running enterprise AI
workflows. Product, architecture, developer and operator documentation is
organized under [`docs/`](docs/README.md).

## Start here

- [Documentation index](docs/README.md) — guides, architecture contracts and
  development references.
- [Platform overview](docs/PLATFORM_OVERVIEW.md) — product domains and roles.
- [Architecture map](docs/architecture/ARCHITECTURE_MAP.md) — system boundaries
  and canonical contracts.
- [Repository guidelines](docs/REPOSITORY_GUIDELINES.md) — code organization,
  conventions and common commands.
- [TODO](TODO.md) — open work and unresolved decisions.

## Local development

See [environment setup](docs/admin/ENV.md), [build](docs/admin/BUILD.md) and
[run instructions](docs/admin/RUN.md). The usual container workflow is
`make env`, `make dev-base`, `make dev-build`, then `make dev-up`.

## Integration developers

For a connector that submits external assignments and delivers portal replies,
follow the [Assignment Integration Contract](docs/integrations/ASSIGNMENTS_CONTRACT.md).
