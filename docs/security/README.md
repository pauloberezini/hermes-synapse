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
| Gateway pre-tool hook | **deny** (hook protocol; not an HTTP 503) |
| `GET /api/status` | **200**, `status: online`, `db: down` |
| Recovery | After the cooldown, traffic resumes without restarting the process |

This is fail-closed: the process does not treat a failed lookup as an anonymous viewer or as a role deny. A one-off lookup error (for example a busy SQLite file in tests) does not trip the process-wide cooldown; connection and timeout failures do.

Related: [Signed audit log](./signed-audit-log.md).
