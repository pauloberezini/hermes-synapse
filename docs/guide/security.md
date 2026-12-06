---
title: Security model
description: How Hermes Synapse ties approvals to the exact tool call and arguments, consumes them once, hash-chains the decision log, redacts secrets, and gates execute_code.
---

# Security model

Hermes Synapse is a **runtime governance layer** for AI agents: high-risk tool calls wait for a human, the approval is tied to the exact tool call and arguments and is usable once, and every decision is appended to a chain you can verify without the app. It is not a claim that every code path is gated.

This page describes the mechanisms in the current tree. File references are the source of truth.

## What is gated

`execute_tool` calls `gate_tool` before the tool body (`backend/tools.py`, `backend/governance.py`). `execute_code` (Code Engineer / Data Analyst) calls the same gate before the sandbox POST (`backend/subagents.py`).

Built-in high-risk names (`HIGH_RISK_TOOLS` in `backend/governance.py`):

- `execute_command`
- `execute_code` (Code Engineer / Data Analyst sandbox)
- `create_obsidian_note`
- `delete_todoist_task`
- `create_subagent`, `update_subagent`, `delete_subagent`
- `change_agent_skills`, `assign_role`
- `clear_history`, `clear_decision_logs`, `set_log_level`
- `export_or_purge_audit`

Plugins extend that set through `high_risk_tools()`. MCP tools use `mcp_tool_needs_approval` (`backend/mcp_client.py`): omitted annotations follow MCP defaults (`readOnlyHint` false, `destructiveHint` true) and wait; a tool opts out with `readOnlyHint: true` or `destructiveHint: false`.

The match key is **session id + action + payload**. An approval granted in chat A cannot be spent in chat B. `agent_id` on the request is the session-scoped match key. The display name (for example Sys Ops) is shown in CLAIM and stored in unhashed `links.agent`.

## Approvals tied to the exact tool call and arguments, usable once

1. First high-risk call → `PENDING`, an `approval_evidence` row, a `REQUESTED` log event. The model sees `PENDING_APPROVAL` and a hint to call again with identical arguments after approval.
2. The operator opens **Governance Approvals**. CLAIM shows the tool, agent name, session, pretty-printed args, and `bundle_hash`. SOURCE shows the planner step, or the user instruction plus `direct_route` on a direct chat.
3. **Approve does not run the tool.** It writes `APPROVED` with the operator `Principal` (`local-admin` for OTP, JWT `sub` otherwise) (`backend/identity.py`).
4. The next identical call in that session runs `ApprovalQueue.consume`: `APPROVED` → `CONSUMED`, then the tool body runs **once**. `CONSUMED` is written by `system`.
5. Sending the same prompt again opens a **new** `PENDING` request. Consumed approvals are not reused.
6. Different args are a different payload key (`_payload_key` sorts JSON keys). `df -h /` and `df -h /tmp` never share an approval.
7. `REJECTED` stays blocking in that session (no cooldown today; tracked as R2-2).

<figure class="shot">

![Pending queue with two execute_command requests for different paths](../assets/screenshots/approvals-two-pending-different-args.png)

<figcaption>Different arguments produce different hashes and sit as separate PENDING items.</figcaption>
</figure>

## Evidence hash (`bundle_hash`)

For a new request, `gate_tool` runs **build → redact → cap → hash → insert** (`backend/evidence.py`). Redaction happens before hashing, so the digest binds what the reviewer can see.

Hashed (`hash_view`):

- `schema_ver`, `agent_id`, `action_name`, `inputs`
- `plan` (agent, instructions, step_index, step_count)
- upstream `{kind, name, sha256, truncated, reason}`
- `flags`

**Not hashed:** `description`, excerpt text, `links`, `step_context` (the step body is hashed as an upstream item instead). Editing only the human-readable description does not fail the verifier. Editing `inputs`, plan, upstream hashes, or flags does.

Canonical JSON is RFC 8785-style (`backend/canonical.py`: sorted keys, no extra whitespace). Each decision row also stores `payload_hash` = `sha256(canonical_json(payload))`.

## Secret redaction

`PIIGuard` (`backend/governance.py`) masks known formats in evidence, list/detail API payloads, and resolver notes: OpenAI-style `sk-…` keys, GitHub `gh*_` tokens, bearer tokens, generic `api_key=` assignments, emails, phones, card numbers, US SSNs. The UI renders tokens such as `[API_KEY_OPENAI_REDACTED]`.

<figure class="shot">

![Approvals evidence with Authorization Bearer token replaced by API_KEY_OPENAI_REDACTED](../assets/screenshots/evidence-api-key-redacted.png)

<figcaption>A curl with a mock key is stored and shown as API_KEY_OPENAI_REDACTED, not the raw secret.</figcaption>
</figure>

Limits:

- Known regexes only. A novel secret shape can slip through. Do not paste live keys into demos.
- `approval_requests.payload` is still stored as raw JSON so retries can be compared (R2-4). HTTP list/detail responses mask it.
- Tool arguments may also appear in server logs.

`MemoryGuard` scans documents for common prompt-injection markers before RAG indexing.

## Append-only hash chain

`approval_decisions` is a per-tenant chain (`backend/decision_log.py`). Each `entry_hash` covers tenant, request, event, actor, roles, auth method, action, `payload_hash`, `bundle_hash`, reason, timestamp, and `prev_hash`. Genesis `prev_hash` is 64 zeros.

Actor identifiers and free text are masked **before** hashing (`backend/decision_log.py`: `chain_subject`, `mask_chain_text`, then `PIIGuard`). Email-like values in `actor_subject`, `action_name`, `reason`, `auth_method`, and `actor_roles` look like `o***@domain`. `tenant_id` is not masked. Existing rows are not rewritten. Exports and the signed bundle show the stored (masked) values.

SQLite and Postgres triggers abort `UPDATE`/`DELETE` on `approval_decisions` and `UPDATE` on `approval_evidence` (`backend/database.py`). `DELETE` on evidence is allowed so a request can cascade. `/decisions/verify` then reports `evidence missing`.

<figure class="shot">

![sqlite rejecting UPDATE and DELETE on approval_decisions; verify returns evidence missing after an evidence DELETE](../assets/screenshots/db-append-only-evidence-missing.png)

<figcaption>Direct SQL cannot rewrite the chain. Deleting an evidence row is caught by the verifier.</figcaption>
</figure>

<figure class="shot">

![GET /api/governance/decisions showing seq, event, actor, entry_hash, prev_hash](../assets/screenshots/decision-log-hash-chain-api.png)

<figcaption>Each row points at the previous entry_hash. APPROVED is the operator; CONSUMED is system.</figcaption>
</figure>

The zip export is **tamper-evident**, not encrypted. Someone who rewrites the whole chain *and* the copy of the head hash you kept can still pass an unpinned check. Pin the head with `--pin`. Signed checkpoints (`docs/security/signed-audit-log.md`) add an Ed25519 signature over the chain head; that stops post-export edits and non-admin rewrites, not root on the host.

## Verify and export

| Endpoint | Role |
|---|---|
| `GET /api/governance/decisions/verify` | Walk the chain, recompute `entry_hash` / `prev_hash`, re-hash stored evidence. |
| `GET /api/governance/decisions` | Paginated log (`before_seq`, `limit`). |
| `GET /api/governance/decisions/export` and `/export.zip` | Zip of `decisions.jsonl`, `evidence/<id>.json`, `manifest.json`, `VERIFY.md`. |
| `GET /api/governance/decisions/export.signed.json` | Signed JSON bundle: records, checkpoints, public key. |
| `GET /api/governance/audit/key` | Installation public key + fingerprint. Does not create the key. |
| `POST /api/governance/audit/key` | Create the installation key if missing. Admin only. |
| `GET /api/governance/approvals` | Summaries; `payload` is masked. |
| `POST /api/governance/approvals/{id}/resolve` | `APPROVED` or `REJECTED`. A client-supplied `bundle_hash` in the body is ignored. |

The checker is **not** inside the zip. It lives at `scripts/verify_decision_log.py` (Python 3.11+ standard library only):

```bash
curl -f -H "Authorization: Bearer <TOKEN>" \
  "http://127.0.0.1:9119/api/governance/decisions/export.zip" -o decisions.zip

python3 scripts/verify_decision_log.py decisions.zip --pin <head_hash>
```

Exit 0 prints `ok checked=N head=H`. Exit 1 prints `FAIL seq=N <reason>`. A missing pin prints `pinned entry missing`.

<figure class="shot">

![Offline verify succeeds with --pin, then bundle_hash, entry_hash, and count mismatch failures](../assets/screenshots/export-offline-verify-ok-tamper-fail.png)

<figcaption>Tamper A (command in evidence), B (resolver note), C (dropped tail) each fail.</figcaption>
</figure>

## Login, identity, intersection, budgets

- Dashboard login is a 6-digit OTP (5 minute TTL, single use, hashed in the database, 5 failed attempts lock the code out). It is sent on Telegram and, in development, written to `backend/data/.current_otp` (mode `0600`). The plaintext code is not written to logs (`backend/auth.py`).
- Local OTP sessions are stored as SHA-256 token hashes in `auth_sessions` (12h sliding TTL, logout sets `revoked_at`) so they survive restarts and work across replicas.
- Optional `JWT_SECRET` enables HS256 JWT sessions (`alg=none` is rejected). Roles come from the user record (admin > editor > operator > viewer). Tokens without a roles claim are viewer (read-only). Set `HERMES_OWNER_EMAIL` so the instance owner is admin. Authorization is pluggable: unset `HERMES_AUTHZ_PROVIDER` uses that built-in hierarchy; a named provider is loaded from the `hermes.authz_providers` entry-point group.
- If the database is unavailable, session and role lookups fail closed: HTTP **503** `{"detail":"database unavailable"}` plus `Retry-After` (never a role **403**, never 200 with data). `/api/ws` closes **1013**. Gateway pre-tool returns **deny**. `GET /api/status` remains 200 with `db: down`. Service resumes after the cooldown without a process restart. See [Database unavailability](../security/README.md#database-unavailability).
- `/api/ws` re-checks the session on every write message (`chat_message`). Close **1008** means the session is no longer valid (empty reason); close **1013** means the database is down. Heartbeats skip the DB lookup but still honour JWT/`expires_at`. Idle sockets close at that deadline (poll ≤30s). Role cache TTL is **5s**. Close **1008** or a client disconnect cancels that socket's in-flight agent run and any pending title task, and clears the per-socket chat queue (max 3 waiting; overflow `busy`). Queued messages are re-checked when dequeued. See [WebSocket session after connect](../security/README.md#websocket-session-after-connect).
- Child tools = child skills ∩ parent skills. Auto-hire uses the same cap (`backend/agent_factory.py`).
- `BudgetGuard` enforces per-session and global USD caps before LLM calls.

## Known limitations

Do not write "everything is gated." These items are open on `main`:

| ID | Meaning |
|---|---|
| **R1-2** | Closed. `execute_code` is in `HIGH_RISK_TOOLS` and calls `gate_tool` before the sandbox POST. The approval is tied to the exact tool call and arguments (`{"code": ...}`), and is usable once. Auto-correction does not run on PENDING/REJECTED; a corrected script is a new payload. Nested orchestrators skip the code/analyst step when `python_sandbox` is not in the effective skill set. `CODE_AGENTS_ENABLED` (default false) is a fail-closed kill switch. |
| **R2-4** | Raw tool args remain in `approval_requests.payload` for matching. Evidence and HTTP responses are masked. |
| **R2-2** | A `REJECTED` call stays rejected for that session with no cooldown. |
| **R2-6** | OTP sessions persist in `auth_sessions` (hash + TTL + revoke). |
| **R3-1** | `COMPLEXITY_ROUTING` from the environment can leak into `backend/tests/test_agent.py` (test isolation, not a runtime bypass). |
| Hash coverage | `bundle_hash` does not cover `description` / `links` / excerpts. |
| Verifier | Zip + `--pin` is tamper-evident and carries no signatures. The JSON export carries signatures on checkpoints. Signed JSON + `python -m hermes_audit_verify` is a signature over checkpoints; the key is on-host (see [signed audit log](../security/signed-audit-log.md)). |
| PIIGuard | Known regexes only. |

Demo guidance: Sys Ops `execute_command` and Code Engineer `execute_code` both wait for Approve, then a retry of the identical payload.

## Compose defaults (pilot)

`docker compose up` requires `POSTGRES_PASSWORD`, `QDRANT_API_KEY`, and a 32+ character `JWT_SECRET`. The dashboard binds to `127.0.0.1:9119`. Postgres, Qdrant, and port 8000 are not published. Containers drop capabilities and run as non-root where practical. `/var/run/docker.sock` is not mounted; the opt-in overlay is host-root equivalent. Details: [Getting started — Pilot deployment](./getting-started.md#pilot-deployment).

Operator walkthrough: [Approvals](./approvals.md). Product roadmap: [ROADMAP.md](https://github.com/pauloberezini/hermes-synapse/blob/main/ROADMAP.md).
