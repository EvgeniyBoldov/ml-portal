# Clouds Gateway MCP

`clouds-mcp` exposes the external-system endpoints from the Clouds Gateway
API through the Portal's JSON-RPC MCP transport. It follows the NetBox shim's
request-scoped credential broker, fixed tool catalog, correlation logging and
structured MCP result envelope.

## Tools

| MCP tool | Clouds API | Risk |
| --- | --- | --- |
| `clouds_search_user` | `POST /api/v1/users/search` | `safe` |
| `clouds_get_chat_messages` | `GET /api/v1/chats/{chat_id}/messages` | `safe` |
| `clouds_send_message` | `POST /api/v1/messages` | `risky` |
| `clouds_send_notification` | `POST /api/v1/notifications` | `risky` |

User search accepts either `email` or both `ad_login` and `ad_domain`; `bot_id`
is optional for route-scoped API keys. Chat history requires both `chat_id` and
the assignment `run_id`; `limit` is 1–500. Sending requires exactly one of
`chat_id`, `run_id`, `user_huid` or `email`, plus non-empty text. `direct=true`
is valid only with `run_id` and sends privately to the assignment author.
Successful sends return the Clouds job receipt. The MCP shim does not retry
write requests because a timed-out send may already have been queued.

These tool contracts mirror the Clouds repository's `API_CONTRACT.md`. The
separate assignment callback contract is for automated durable-run delivery;
it is not exposed as a model-callable MCP tool.

## Authentication and URL resolution

Register the MCP provider at `http://clouds-mcp:8080/` on the Portal Docker
network. Link its provider instance to a data connector whose URL is the
Clouds Gateway base URL and whose credential uses `auth_type=api_key` with the
integration key in `api_key`. The connector's data-instance URL is the target;
the model cannot override it with a tool argument. URL suffixes `/api` and
`/api/v1` are normalized before the fixed endpoint paths are appended.

Each call resolves the current credential through the Portal broker and sends
it as `X-API-Key`, matching the Clouds external API contract. Broker or
authentication failures do not fall back to another credential or scheme.
TLS verification is enabled by default. Configure `CLOUDS_VERIFY_SSL`,
`CLOUDS_CA_BUNDLE` and `CLOUDS_TIMEOUT_SECONDS` for the deployment. Never put
the API key into an operation argument or log it.

All tools are discovered from the MCP provider. Safe reads follow ordinary
credential scope resolution; write tools require user-owned credentials and
remain subject to the Portal's operation authorization and confirmation
policy. Admins must assign risk and publish access to the intended agents.

## Deployment and diagnostics

The dev Compose service is `clouds-mcp` and publishes its health port on
loopback `8020` by default. Production builds publish the immutable image
`mcp-clouds:${APP_IMAGE_TAG}`; the deployment service list must include
`clouds-mcp` when the integration is enabled.

`GET /healthz` returns `{"status":"ok"}`. The shim forwards
`x-portal-request-id` to its logs and records the destination origin, endpoint
path, response status and byte count. It does not log request bodies, response
bodies or credential values. HTTP errors preserve the status and endpoint path
as MCP error data; response bodies are not exposed.
