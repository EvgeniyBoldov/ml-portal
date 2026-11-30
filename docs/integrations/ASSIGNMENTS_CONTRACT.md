# Assignment integration contract

The public assignment and durable-run integration endpoints have moved to the
[A2A task interface](clouds-agent/CONTRACT.md). The examples below describe the
previous API and its connector credentials.

This guide is for developers building a connector that submits assignments to
ML Portal and delivers replies back to a chat or messenger. The API is
provider-neutral; the connector owns provider event verification, user identity
mapping, destination resolution, message formatting, delivery retries and
acknowledgement.

## Base URL and authentication

Use `{portal_base_url}/api/v1/integrations/assignments`. Every request uses
HTTPS and both headers:

```http
Authorization: Bearer <connector-token>
X-Assignment-Connector: <type>:<id>
Content-Type: application/json
```

`type` and `id` are lowercase identifiers matching `[a-z0-9][a-z0-9_-]{0,47}`.
An administrator provisions the connector and token in **Platform settings →
Integrations**. Tokens belong to one connector; never share them between
connectors or expose them to a client. The server stores managed tokens hashed.
The connector key in the header must match the authenticated source and the
configured identity mapping.

## Submit an assignment

`POST /` returns `202 Accepted`. The durable runtime must be enabled and the
external identity must resolve to an active portal user and tenant membership.
The request has a stable source event ID; retrying the same event returns the
same logical run. Reusing an event ID for different content conflicts.

```json
{
  "source": {"type": "clouds", "id": "express"},
  "reply_to": {
    "type": "clouds", "id": "express",
    "data": {"chat_id": "chat-17", "message_id": "thread-42"}
  },
  "user": {"clouds": "d25a6879-4c27-44f5-8f05-7f77cc23a5d1"},
  "event_id": "provider-event-123",
  "data": {
    "text": "Проверь статус заявки 184",
    "timezone": "Europe/Moscow",
    "referenced_context": {"ticket": "184"}
  }
}
```

Fields:

- `source`: authenticated connector identity; must equal the header identity.
- `reply_to`: connector that will fetch and deliver replies. `data` is an
  opaque JSON destination object, required, nonempty and at most 2048 bytes.
- `user`: external identity. Supported optional identifiers are `clouds`
  (UUID), `mail` (up to 320 characters), `telegram` (positive integer), and
  `tel` (E.164-like `+` number). Send the identifier verified by the provider;
  identity linking rules are administrator-controlled.
- `event_id`: stable provider event ID, 1–255 characters.
- `data.text`: nonblank assignment text, 1–20,000 characters.
- `data.timezone`: optional IANA time zone, for example `Europe/Moscow`.
- `data.referenced_context`: optional JSON object up to 8192 UTF-8 bytes.

Successful response:

```json
{"chat_id":"<uuid>","run_id":"<uuid>","event_id":"provider-event-123","status":"queued"}
```

Persist `run_id` and the event ID. Do not create a second portal request when
retrying an ambiguous network failure; retry the identical request.

## Fetch and deliver portal events

The configured `reply_to` connector polls `GET /deliveries?limit=100`. The
response is `{"run_ids":["<uuid>"]}`. For each ID, call
`GET /{run_id}/events?after_sequence=0&limit=100` using the same connector
credentials. The response contains ordered `items`, `next_sequence`, `run_id`,
`user` and the original `reply_to` destination. Each item is:

```json
{"event_id":"<uuid>","sequence":1,"kind":"...","payload":{},"created_at":"<ISO-8601>"}
```

Advance `after_sequence` only after processing every returned item. Delivery
polling is at-least-once: deduplicate at the provider using the portal
`event_id` where supported. After successfully sending an outgoing event, call
`POST /{run_id}/events/{event_id}/ack`:

```json
{"external_message_id":"provider-message-456"}
```

The acknowledgement response is `204 No Content`. Do not acknowledge before
provider delivery succeeds. On transient delivery errors, leave the event
unacknowledged and retry. Acknowledge non-delivery events as processed too,
so the delivery queue can advance. Preserve `sequence` ordering when posting
messages to a thread.

## Answers and cancellation

The source connector authenticates these actions and supplies the same
verified user identity as the admitted run. Obtain `pause_id` from the event
payload that requested input or confirmation.

- `POST /{run_id}/responses` with `{"event_id":"provider-event-124","user":{"clouds":"<uuid>"},"pause_id":"<uuid>","value":"answer text"}`.
- For a yes/no confirmation, `value` must be a JSON boolean (`true` or
  `false`), not a string. `false` is a valid refusal.
- `POST /{run_id}/cancel` with `{"event_id":"provider-event-125","user":{"clouds":"<uuid>"}}` cancels the whole run.

Responses are bound to the currently active pause. Send each action with a
stable event ID. A stale pause, invalid value or conflicting duplicate may
return `409` or `422`; fetch current events and do not blindly retry with a new
event ID.

## Status codes and operational behavior

| Status | Meaning | Connector action |
| --- | --- | --- |
| `202` | Assignment accepted | Save `run_id`; begin delivery polling |
| `204` | Event acknowledged | Stop retrying that event |
| `400` / `422` | Invalid request or response | Fix payload; do not retry unchanged |
| `401` | Invalid/missing connector credentials | Check token and connector header |
| `403` | Connector, identity, tenant or route is not allowed | Surface for administrator configuration |
| `404` | Run/event is unknown or outside connector scope | Stop polling that resource |
| `409` | Idempotency conflict, stale pause or invalid lifecycle transition | Read current state; resolve before retry |
| `503` | Durable runtime admission disabled | Retry later with the same event ID |

All JSON request models reject unknown fields. Use bounded HTTP timeouts and
retry transient network/5xx failures with backoff. Never log bearer tokens or
unredacted user data. Keep provider-side event verification and identity
assertions in the connector; the portal cannot verify a provider event on its
behalf.

## Configuration required before rollout

An administrator must enable durable runtime, provision the source connector
and token, configure external identity linking, and allow the selected reply
connector in the source's reply routes. Distinct connectors require distinct
secrets. The `reply_to.data` shape is connector-owned; agree its keys with the
adapter implementation. Current event polling is the supported delivery
interface. Callback delivery configuration does not replace the pull API.

The authoritative implementation models are
`apps/api/src/app/schemas/external_assignment.py` and
`apps/api/src/app/schemas/durable_runtime.py`; endpoint behavior is implemented
in `apps/api/src/app/api/v1/routers/external_assignments.py`.
