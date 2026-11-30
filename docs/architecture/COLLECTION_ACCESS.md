# Collection Access and Runtime Binding

## Current model

`Collection` is the semantic data asset. It owns the collection slug, type,
schema, published semantic profile, and usage metadata. `ToolInstance` describes
runtime access and provider connections. Credentials are resolved through the
existing credential scope rules.

Supported collection types are `table`, `document`, `template`, `sql`, and
`api`. Local collection types select a shared local provider by collection type.
Remote SQL and API collections resolve their data instance and configured MCP
provider chain.

The user catalogue lists persisted collections only. The glossary is a separate
read-only catalogue; legacy Project Memory and Global Memory views are removed.
HippoRAG document operations and the shared memory scope catalogue remain active.

### Portal catalogue and detail views

The tenant collection list and detail endpoints return display metadata in the
same response as the collection: its source name, current published version
number, description and usage purpose. Version text is omitted unless the
current version is published. The source field contains a display name only;
values that look like a URI or contain control characters fall back to a generic
source label. The source display metadata contains neither provider
configuration nor credentials.

The catalogue may show the published description and source alongside the
collection name. It displays the structured count (`value`, `kind`, `unit`)
when known. Local table, document and template collections retain their existing
content views and known counts.

Remote `api` and `sql` collections remain visible and navigable, but their detail
page is an information view rather than a table of rows. It uses the collection
response already loaded for the page and does not request remote content to
render. The structured count is unknown (`value`, `kind` and `unit` are null),
and the legacy `total_rows` field remains zero for older clients; that legacy
value must not be presented as the remote source's actual count. The response
also reports `status=unknown` with no status details because local collection
status and count calculations do not describe remote source availability. This
UI behavior does not change how runtime resolves operations for remote
collections.

Public collection routes apply the effective collection permissions. An explicit
collection deny returns 404 before reading or mutating its contents. Membership
checks use active database memberships rather than cached token ordering; membership
alone never overrides the effective collection policy.

Every content write requires a current membership with `is_tenant_admin` or
`is_data_editor` for the collection's tenant. The tenant must be active and not
deprecated. Platform-admin status alone does not grant collection content write
access. This includes table row/CSV writes, document upload and deletion, LongMemory
add/delete, template upload/analysis/approval/update/deletion, and
ingest/reindex/revectorize controls. Checks run after collection resolution and
effective collection ACL, and before upload bytes are read or mutation side effects
are started.

The tenant-scoped collection list and detail responses include `tenant_id`,
`capabilities`, and `capability_reasons`. `capabilities.view_content` reflects the
effective collection read ACL. `capabilities.can_edit_content` reflects the tenant
role and active-tenant check, independently of collection readiness. Operation
capabilities (for example `upload_csv`, `mutate_rows`, `ingest`, and
`approve_templates`) also account for collection type, active state, and available
storage. Reasons explain denied or temporarily unavailable capabilities. These
fields guide the UI; API authorization remains authoritative.

Read operations, CSV preview, export/download, lists, search, and status views keep
the effective collection read policy. Collection schema and source configuration
remain platform control-plane operations.

Legacy `/rag` writes by document ID are also guarded when the document has
`DocumentCollectionMembership` links. They require the tenant content-edit role and
effective collection access for every linked collection; a mismatch or deny in any
linked collection blocks the document-wide operation. This covers tags,
archive/unarchive, delete, scope changes, and ingest start/stop/retry. Standalone
RAG documents without collection links and `/rag/upload` keep their existing
authorization behavior. Changing a linked document's scope to `global` retains the
additional platform-admin requirement; a tenant editor may change it to `local`.

In the UI, users without the tenant content-edit role (including platform admins
without that tenant role) see the same read-only view, with read/export/download
and status features retained. Editors see only actions supported by the collection;
temporarily unavailable actions include a reason. If edit rights are revoked while
a template edit is open, submission is disabled and the draft remains visible with
an inline permission message. Mutation 403 responses refresh capabilities and do
not show success.

The API enforces the configured upload
size before sending the original to object storage, validates declared metadata
types, and rejects inactive collections. Failed uploads clean up the original
artifact when the database transaction has not been committed.

The ingest run and each stage command are durable outbox records. Workers persist
stage results and the next commands in one database transaction; duplicate
deliveries return the saved result. Dispatch keeps commands recoverable across
broker failures, and stop increments the document generation so in-flight work
cannot complete as the current ingest. Vector indexing accepts an embeddings
artifact only when it has exactly one valid vector for every canonical chunk.
Reindex writes generation-scoped points, then removes older points after the new
index is complete, preserving the previous index when an upload or upsert fails.

## Runtime resolution

The runtime resolves a public `collection_slug` to an active collection, checks
its effective permissions and readiness, then resolves the source/provider and
its available tools. `CollectionRuntimeResolver` owns collection-to-source and
provider resolution. `CollectionToolResolver` loads active discovered tools for
that provider and adds platform collection defaults. The resulting execution
bindings remain internal; agent-facing prompts expose tool names, descriptions,
and schemas.

Provider discovery does not require a product-code publication rule for each
new capability. Active provider tools are eligible for the collections bound to
that provider, subject to collection compatibility, permissions, and readiness.

## Important boundaries

- `collection_slug` is the public collection selector; persistence IDs and
  execution bindings remain internal.
- Provider identity does not replace collection identity. A shared local provider
  may serve multiple collections, and each call retains its explicit collection
  target.
- `instance.domain` may supply compatibility/fallback metadata, but collection
  type and relational bindings drive collection behavior.
- Collection schema and semantic metadata describe data. Provider configuration
  and credentials describe access.
- Resolved operations are internal execution contracts; the LLM protocol uses
  tool calls.

See [Flows](FLOWS.md) and [Agent Runtime](AGENT_RUNTIME.md) for the provider
discovery and tool-resolution contract.
