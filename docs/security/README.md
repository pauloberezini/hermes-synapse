---
title: Security notes
description: Auth behaviour when the database is unavailable, plus pointers to the signed audit log.
---

# Security notes

Role checks, approvals, and the hash chain are described in [Security model](../guide/security.md). This page records the auth contract operators hit when storage is down.

## Database unavailability

When Postgres (or the configured backend) cannot complete a session or user lookup:

| Surface | Behaviour |
|---|---|
| Authenticated HTTP (`/api/*` except public auth and `/api/status`) | **503** `{"detail":"database unavailable"}` with `Retry-After` |
| WebSocket `/api/ws` | Close code **1013** (handshake or later lookup) |

## WebSocket session after connect

`/api/ws` uses the same session check as HTTP (`authenticate_request` / `validate_session` plus `authorize()` via `check_rbac_permission`) on every client message that can write or start work. The only write type today is `chat_message` (operator+).

| Close code | When | Reason string |
|---|---|---|
| **1008** | Session expired, revoked, or invalid | empty |
| **1013** | Database unavailable | empty |

Heartbeats (`ping` / `pong` / `heartbeat`) skip the database lookup but still honour the expiry cached at connect (`min(JWT exp, session expires_at)`). An idle socket is closed at that deadline (checked at least every 30s). Role changes take effect within the existing role cache TTL (**5s**). Close events are logged as `ws_close code=<n> reason=policy|try_again` (ids only). Close **1008** or a client disconnect cancels that socket's in-flight agent run and any pending title task, and clears the per-socket `chat_message` queue (max 3 waiting; overflow is `{"type":"error","code":"busy"}`). Each queued `chat_message` is re-checked when dequeued.
| Gateway pre-tool hook | **deny** (hook protocol; not an HTTP 503) |
| `GET /api/status` | **200**, `status: online`, `db: down` |
| Recovery | After the cooldown, traffic resumes without restarting the process |

This is fail-closed: the process does not treat a failed lookup as an anonymous viewer or as a role deny. A one-off lookup error (for example a busy SQLite file in tests) does not trip the process-wide cooldown; connection and timeout failures do.

Related: [Signed audit log](./signed-audit-log.md).
