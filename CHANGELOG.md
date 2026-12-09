# 📰 Changelog & Latest Release News

All notable changes to **Hermes (Jarvis)** will be documented in this file.

---

## 🚀 [Unreleased]

- **Upgrade note:** Developer earnings and billing usage now include ledger rows of type `purchase` as well as `payment`. Totals can rise for accounts that already have purchase rows. No schema change.
- **Upgrade note:** Reported developer net earnings are 90% of gross (`PLATFORM_FEE_BPS` default 1000). They were 85%. The fee is floored on each purchase, then summed. Set `PLATFORM_FEE_BPS` to an integer from 0 through 10000 to override. An invalid value stops the process at startup.
- **Upgrade note:** A single-operator install (OTP owner `local-admin`, `HERMES_OWNER_EMAIL` unset, `HERMES_SOLO_MODE` not `0`) moves ledger rows from `default_user` to `local-admin` once at startup. A second start moves nothing. If `local-admin` already has that skill and Stripe reference, the `default_user` copy is dropped so the purchase is not counted twice. Entitlement and billing usage still treat `local-admin` and `default_user` as the same owner, so Telegram, the scheduler, and a direct `respond()` keep seeing UI purchases. Other subjects do not. A multi-user install (`HERMES_SOLO_MODE=0` or a pinned `HERMES_OWNER_EMAIL`) does not move those rows. Reassign them by hand, only for the person who made the purchases: `UPDATE marketplace_ledger SET user_id = '<buyer_subject>' WHERE user_id = 'default_user' AND transaction_type IN ('purchase', 'payment');`
- **Upgrade note:** Connect onboarding adds `marketplace_developers.stripe_claim_token` and `stripe_claim_at`. A second onboarding request while a claim is under 120 seconds old returns 409. Reverse with `ALTER TABLE marketplace_developers DROP COLUMN stripe_claim_token` and `ALTER TABLE marketplace_developers DROP COLUMN stripe_claim_at`.

- **Upgrade note:** On first start after upgrading, unless `rbac_role_source_migrated` is set, a one-time migration sets the owner to admin and downgrades all other existing users to viewer, including anyone who was previously an implicit admin through OTP. Set `rbac_role_source_migrated` and check roles before deploying.

### 🛡️ Payout totals and checkout idempotency
- Developer earnings and billing usage sum `payment` and `purchase` ledger rows. Each row is counted once. Usage and free-grant rows stay out of those totals. Developer net uses `PLATFORM_FEE_BPS` (default 1000) in integer cents.
- Checkout uses the authenticated subject as the buyer. The idempotency key includes that subject, the skill, the price, the fee, the destination account, the return urls, the product name and description, and `request_nonce`. The same nonce reuses that key. Omitting the nonce starts a new purchase. The marketplace checkout sends one nonce per attempt and reuses it if that request is retried.
- Connect onboarding stores one account id per developer and does not replace a stored id. The claim row is committed before the Stripe call. A second request during a fresh claim returns 409. Account creation sends an idempotency key derived from the developer id and stores that id in Stripe account metadata.

### 🛡️ Role changes
- Demoting, deactivating, or deleting the last active admin is refused. The check is one conditional update or delete while a sentinel row is locked, so two concurrent removals of the last two admins cannot both succeed. The API returns 409. Denied role-change attempts are rate-limited per actor and per target (429 with Retry-After). The decision log stores one aggregate row per window with a count, not one row per attempt. If `HERMES_OWNER_EMAIL` matches no user and a viewer would be created, startup and login log a warning and the decision log records the masked address once. A session subject created as viewer after upgrade is recorded once.

### 🛡️ Stripe webhook idempotency
- `checkout.session.completed` writes one ledger purchase per Checkout Session id and installs the skill in that same transaction. A replay or a concurrent delivery is a no-op and still returns success. `account.updated` applies onboarding only when `event.created` is newer than the stored second; the same second cannot be ordered, and a missing `created` only moves onboarding from 0 to 1. A newer `account.updated` with `charges_enabled` false sets onboarding incomplete again, matching the account state Stripe sent. Startup adds `idx_marketplace_ledger_stripe_reference` when Stripe purchase references are not already duplicated, and adds `marketplace_developers.stripe_event_created`. Duplicate references skip the index with one count-only warning per process. Reverse with `DROP INDEX IF EXISTS idx_marketplace_ledger_stripe_reference` and `ALTER TABLE marketplace_developers DROP COLUMN stripe_event_created`.

### 🛡️ Atomic state transitions
- Budget checks hold an in-flight reservation in integer micro-USD until the call finishes or fails (`BUDGET_RESERVATION_TTL_SECONDS` = 15 minutes for stale holds). Task checkout, mesh award, and skill install each take effect only when an expected-state update matches one row. Skill claim and installation write share one transaction. Reverse the schema add with `DROP TABLE budget_reservations`, `DROP TABLE budget_reservation_totals`, and `DROP INDEX idx_marketplace_installations_skill_id`.

### 🛡️ WebSocket session after connect
- `/api/ws` re-checks the session on every write (`chat_message`) using the same path as HTTP. Close **1008** (empty reason) if the session is expired, revoked, or invalid; close **1013** if the database is down. Heartbeats skip the DB lookup but honour JWT exp / session `expires_at`. Idle sockets close at that deadline (poll ≤30s). Role changes take effect within the existing **5s** role cache. Close events log `ws_close code=<n> reason=policy|try_again`.
- A **1008** close or client disconnect cancels that socket's in-flight agent run and any pending title-generation task. The next `chat_message` on a still-open socket re-checks the session before starting another run.
- A second `chat_message` while a run is in progress is queued (FIFO, max 3 waiting). Overflow returns `{"type":"error","code":"busy"}`. Each queued message is re-checked (`authenticate_request` + `authorize`) when dequeued. Close **1008** / **1013** / disconnect clears the queue.

### 🛡️ Database unavailable
- If the database cannot be reached, authenticated HTTP routes return **503** `{"detail":"database unavailable"}` with `Retry-After`. WebSocket `/api/ws` closes with code **1013**. Gateway pre-tool returns **deny** (hook protocol). `GET /api/status` stays **200** with `db: down`. After the cooldown the process serves again without a restart. A one-off lookup error does not take later requests down.
- The process-wide breaker trips only on a confirmed outage (refused/reset, DNS, server closed the connection, connect timeout). Pool checkout timeouts, statement timeouts / QueryCanceled, lock timeouts, and serialization errors fail that request only. Connect-level failures trip immediately; other connectivity-shaped errors need a single-flight unpooled `SELECT 1` first. Probe errors are classified (QueryCanceled does not take traffic offline). `libpq` `connect_timeout` is passed as **2** (not `int(1.5)==1`); `tcp_user_timeout` is 2000ms on both psycopg2 and psycopg3. `mark_db_up` and `/api/status` pings ignore stale generations so recovery is not overwritten. A successful query always advances the breaker generation so an in-flight deadline probe cannot mark the database down after recovery. Successful `/api/status` pings while already up keep the TTL cache. Deadline probes run off the event loop.

### 📦 Backend image matches uv.lock
- Production `backend/Dockerfile` installs with `uv sync --frozen` (uv 0.13.13) plus the `postgres` group, not unpinned `pip install`. CI compares `uv pip freeze` in the image to `uv export --frozen` and fails on drift. The same job also runs `ZoneInfo("Asia/Jerusalem")` and `git --version` in the image. Bump a package with `cd backend && uv lock --upgrade-package <name>`. `constraints.txt` remains for `Dockerfile.dev` only. OpenTelemetry is pinned there for the dev image; it is not a backend runtime import and is not installed in the production image. The image includes `git` so `test_demo_flow` can run inside it. The image user is uid 10001; source is `COPY --chown` and `uv sync` runs as that user (no recursive `chown` of `/app`). Pillow 13 on Python 3.11 pulls fastembed 0.9.1 (was 0.8.0). The non-blocking `pip-audit` job evaluates lock markers the same way as the image so forked pins (pillow, filelock, soupsieve) are still audited.

### 🛡️ Roles now come from the user record
- Tokens without a roles claim are read-only (viewer). OTP sessions take their role from the users table instead of an implicit admin grant. The instance owner is admin; everyone else starts as viewer. Set `HERMES_OWNER_EMAIL` to pin the owner. Promote others with `python -m backend.auth set-role <user_id> <role>` or `PUT /api/users/{id}/role` (admin). Each role change is written to the hash-chained decision log. The first upgrade from main records demotion rows for former implicit admins. Actor identifiers and free text in that log are masked at write time (email-like values look like `o***@domain`). `authorize()` uses a replaceable provider (`HERMES_AUTHZ_PROVIDER` / `hermes.authz_providers`); the built-in hierarchy is the default.
- **Upgrade note:** On first start after upgrading, a one-time migration sets the owner to admin and downgrades all other existing users to viewer, including anyone who was previously an implicit admin through OTP. Demotion rows are recorded on that first migration from main. Later restarts do not grant admin to a session subject that has no users row; those subjects are created as viewer. Set `HERMES_OWNER_EMAIL` before upgrading. If it is unset, the earliest user becomes admin and a startup WARNING names them. After the upgrade, re-grant editor/operator/admin with `python -m backend.auth set-role` or `PUT /api/users/{id}/role`. Tokens carrying a roles claim no longer grant that role.

### 🛡️ Role-aware websocket messages; GET routes made side-effect free
- WebSocket `/api/ws` checks roles per client message type. `chat_message` (agent run, history, file context) requires operator or higher. Viewers keep a read-only socket (init, events, status). Denied messages return a structured `error` / `forbidden` event and do not run the agent or write history.
- `GET /api/governance/audit/key` no longer creates the signing key. Missing key returns 404. Key creation stays on startup or `POST /api/governance/audit/key` (admin).
- `GET /api/uploads` returns an empty list when the directory is missing and does not create it.
- `GET /api/models` already uses a 1-hour in-process cache; left unchanged.

### 🛠️ Fixed
- Owner sign-in by code keeps the admin role when HERMES_OWNER_EMAIL is set.

### 🔐 Sign-in
- Fixed: an incorrect sign-in code no longer triggers repeated verification attempts.

### 🛡️ Approvals
- Approvals are now strictly single-use.

### 🛡️ Targeted role checks on remaining write endpoints
- Remaining state-changing HTTP routes call the existing role check before any write. Admin covers config, settings, mesh, marketplace, subagents/presets, and activity-log purge. Editor covers timers/reminders, tasks, RSS, budget, skill distill, market alerts, history writes, and PDF parse. Auth login/logout, the gateway hook token, and the Stripe webhook stay on their own auth.

### ⏰ Timers
- Pause/resume keeps cron and interval triggers (next fire from the trigger). One-shot and alarm jobs still shift by remaining time: pausing an alarm delays it by the pause duration.

### 🛡️ Gateway classifier default-deny
- PreToolUse / `classify.py` never auto-allows unknown tools or letter-case variants. Empty names and control characters deny. `mcp__*` and unknowns go to approval (deny if the queue cannot take the call).
- Explicit allowlist `Read`, `Grep`, `Glob`, `LS` (override with `HERMES_GATEWAY_SAFE_TOOLS`). Risky builtins including `WebFetch`, `WebSearch`, and `Task` stay gated. Approval binding (exact name + args, single use) is unchanged.

### 🧪 CI
- Playwright e2e smoke job in Hermes CI (`e2e-smoke`, after backend and frontend tests): compose stack with the gateway live-check override, throw-away `.env` (no real secrets), Chromium suite for login/authz and the gateway approval flow. Traces and screenshots upload on failure. Optional nightly LLM chat workflow (`.github/workflows/e2e-llm-nightly.yml`) stays skipped unless the `OPENROUTER_API_KEY` repository secret is set.

### 🛡️ Fail-closed audit signing
- Opt-in `HERMES_REQUIRE_SIGNING` (default **false**). Unset keeps generate-on-first-use and warn-and-continue.
- When `true`, the process refuses to start without a signing key (`FATAL:` on stderr, exit 1). If the key later disappears, `export.signed.json` and `/api/governance/audit/key` return 503. The zip export is unchanged. Periodic checkpoints stay best-effort: a signing failure at runtime does not stop the server.
- Do not enable on first boot: generate and pin the fingerprint with the flag off, then set `true`. An empty volume with the flag on crash-loops (`restart: unless-stopped`).

### 🎬 7-minute demo stand
- `make demo` / `make demo-reset` run a scripted agent against real `gate_tool`, approve/reject tied to the exact tool call and arguments and usable once, and offline decision-log verify (no LLM keys; risky tool bodies mocked).
- Talk track: `docs/demo/DEMO.md`. Headless coverage: `backend/tests/test_demo_flow.py`.
- The stand pins `CODE_AGENTS_ENABLED=true` on approval/`execute_code` steps and `=false` on the kill-switch beat, so a fail-safe process default cannot change the story.
- Reject path is a customer-CSV export (`execute_command`), not `rm -rf`. Approvals modal subtitle matches the queue. Terminal GIF is rendered from the cast at a fixed cols/rows size.
- `make evidence` packs an anonymized sample under `docs/demo/evidence/` from the demo export (hash-chain zip, verifier OK/FAIL, hashed approve/reject list, gate policy). The pack is a demonstration of the zip export, which carries no signatures. The JSON export carries signatures on checkpoints; this sample pack does not include those.

### 🛡️ R1-2: gate `execute_code`
- Code Engineer / Data Analyst sandbox calls go through `gate_tool` (permission intersection, one-shot HITL tied to the exact tool call and arguments, decision log).
- Nested orchestrators skip the code/analyst step when `python_sandbox` is not in the effective skill set.
- Kill switch `CODE_AGENTS_ENABLED` (**default false**); unrecognised and unset values fail closed.
- **Migration:** installs that relied on the previous default-on behavior must set `CODE_AGENTS_ENABLED=true` in `.env` and recreate the backend.

### 🛡️ Pilot compose hardening
- OpenAPI-to-MCP proxy (`backend/mcp_openapi_proxy.py`) has no default host; unset `OPENAPI_URL` exits instead of calling a third-party URL.
- Default `docker-compose.yml` requires `POSTGRES_PASSWORD`, `QDRANT_API_KEY`, and `JWT_SECRET`; refuses known defaults at backend startup when `ENV=production`.
- Postgres, Qdrant, and the backend API are no longer published. Dashboard binds to `127.0.0.1:9119`.
- `/var/run/docker.sock` removed; opt-in overlay `docker-compose.docker-sock.yml` with a warning sidecar.
- Non-root users, `cap_drop: ALL`, `no-new-privileges`, and read-only rootfs where practical. Qdrant API key wired into the backend client.
- `docker-compose.dev.yml` stays a clearly marked dev-only hot-reload path.
- `ALLOW_LOCAL_AUTH_FALLBACK` is interpolable from `.env` (default `0`). Set `1` on a VM without Telegram so OTP is written to `backend/data/.current_otp`.
- Pilot runbook: `docs/pilot-runbook.md` (clean-VM install, measured resources, backup/restore, upgrade/rollback, offline `verify_decision_log.py`).
- `POST /api/auth/request-code` returns 400/503/500 on failure (body still `{"status":"error","message":"..."}`).
- Production secret check prints one `FATAL:` line naming the variables and `openssl rand -hex 32`, then exits without a uvicorn traceback.

### 🧹 Hygiene
- **Private BCM plugin is not in this product.** `backend/bcm/` was already isolated from the tree; leftover schema (`trade_traces`, `self_learning_metrics`), Docker FIX/charting/FRED packages, `GRAPHRAG_API_URL`, gitignore plugin paths, and test fixtures that named the desk are gone. The generic plugin loader stays so other optional `backend/<name>/plugin.py` modules can still register.

## 🚀 [v1.5.0] - 2026-11-01

### 🏛️ Hierarchical Governance & Approval System
- **Immutable Decision Log:** Hash-chained, append-only decision audit log (`approval_decisions` & `approval_evidence`) with SHA-256 integrity verification.
- **Approval Workflow Context:** Full Phase 1 & Phase 2 context preservation for queued approvals, including payload masking, policy evaluation, and audit traceability.
- **Realtime UI Notifications:** WebSocket-driven live updates for approvals badge counter and interactive Approval modal.

### 🛡️ Runtime Hardening & Broker Resilience
- **Database Test Isolation:** Guardrail in `conftest.py` strictly forbidding test suite execution against production databases (`_assert_test_db_isolation`).

### 🎨 Visual & Architecture Specs
- **Daylight Jira-Style Light Theme:** Specification and Graphviz architectural blueprint for Daylight UI theme.

## 🚀 [v1.4.3] - 2026-10-11

### 🧩 Auto-hire
- The planner can declare a missing specialist in `hire`. The core creates it under the orchestrator that owns the chat, caps its skills to that parent, and runs it in the same turn.
- A planner outage checks for a coverage gap before any plugin fallback pipeline. If nobody covers the request and nobody can be hired, the reply says so.
- The default is now `AUTO_HIRE=ask`: a fresh install creates the specialist and waits for `POST /api/subagents/{id}/confirm` before it runs. Set `AUTO_HIRE=on` for the previous hands-free behaviour.
- Gap vocabulary and specialist names come from plugins. Whether a hire can run is `hire_status`, and hiring tools follow `agent_type`.

## 🚀 [v1.4.1] - 2026-10-09

### 🛡️ Resilience
- **Non-blocking tool execution:** synchronous tools run in a worker thread (`asyncio.to_thread`), so long tools no longer starve the event loop or the health endpoints.
- **Telegram polling:** exponential backoff (15s → 300s) on polling conflicts instead of a fixed cooldown.
- **Idempotent client shutdown:** repeated or concurrent `close()` calls no longer raise "cannot reuse already awaited coroutine".

### 🧹 Hygiene & Docs
- Search docs and `.env.example` describe self-hosted SearXNG (`SEARXNG_URL`).
- Removed stray root artifacts; added `test_public_hygiene.py` to keep the public surface clean.
- `export_oss.sh`: fixed `set -e` abort when the leak gate and coupling check find nothing.

### 🧪 Tests
- New core tests: DAG cycle detection, governance wiring, OpenRouter/Ollama model selection.

---

## 🚀 [v1.4.0] - 2026-09-26

### 🔌 Plugin Boundary (Open-Core Hygiene)
- **Zero core imports of private plugins:** `backend/market_data.py` resolves non-`http` providers through the `market_data_provider(name)` hook; `backend/bot.py` routes Telegram fast commands through `handle_fast_command`. Core never imports `backend.<plugin>` by name.
- **Private tests live with their plugin:** every test that imports or reproduces plugin behaviour moved out of `backend/tests/`, so `uv run pytest` in the OSS tree collects only core tests. Core `conftest.py` no longer references plugin modules.
- **Publish script (`scripts/export_oss.sh`):** syncs the git-tracked core into a clone of the public repo, strips private env keys, aborts on any leaked private import/key/broker name, reports remaining tool-name coupling, and optionally pushes a release tag (`TAG=vX.Y.Z scripts/export_oss.sh --push`).
- **Docs:** README/ROADMAP describe the plugin contract instead of a bundled trading engine; `.env.example` lists only core keys.

### 🧠 Memory & Learning
- Closed-trade outcomes are recorded with realised PnL/exit price and a deterministic post-mortem line (entry thesis + result) instead of zeros, so daily-loss limits and vector-memory paradigms reflect real results.

### 🛠️ Stability
- Scheduler, orchestrator planner JSON validation, session titles, MCP client resilience, WebSocket manager and Obsidian tab fixes accumulated from production log reviews (see commit history).

---

## 🚀 [v1.3.0] - 2026-08-03

### 🐘 Infrastructure & Storage (PostgreSQL 16 Transition)
- **PostgreSQL Database Backend (`jarvis-db`):** Upgraded persistence layer to PostgreSQL 16 Alpine container with healthchecks and automatic schema management (`PostgresBackend` in `backend/database.py`).
- **SQLite Auto-Migration:** Implemented `_auto_migrate_sqlite_to_postgres()` to seamlessly migrate legacy SQLite data (`hermes.db`), sanitize text encoding (strip `\x00` NUL bytes), typecast numeric fields, and sync PostgreSQL sequence counters.

### ⏰ Scheduler & Real-Time Synchronization
- **Real-time Schedule Editing:** Editing scheduled task titles now immediately updates `session_metadata.title` in PostgreSQL and updates the active chat sidebar without requiring page reloads.
- **Robust Task Execution Fallbacks:** Enhanced `trigger_timer_now`, `pause_timer`, and `resume_timer` with multi-tier fallback lookup (Memory -> `session_metadata` DB -> `messages` history) so manual task execution (`RUN NOW`) works reliably even after container restarts or missing memory state.
- **Status Sync:** Synchronized task state (`paused`, `running`, `completed`) across backend scheduler and database records.

### 🌐 WebSockets & UI Enhancements
- **Safe JSON Serialization (`json_serial`):** Resolved WebSocket crashes caused by non-serializable `datetime` objects in `ConnectionManager.broadcast` and `/api/ws` init payload.
- **Human-Readable Task Titles:** Updated session label resolution in frontend (`App.tsx` and `ChatTab.tsx`) so scheduled tasks render human titles (e.g. `Daily Digest`) instead of raw technical UUIDs (`task_...`).
- **Empty Response Protection:** Added fallback handling in `save_message`, `_respond_as_subagent`, and `_trigger_agent_task` to ensure assistant message bubbles are never blank.

### 🛡️ Open-Source Architecture Alignment
- **Zero Vendor Lock-In:** Verified 100% compliance with Open-Source Architecture principles (`/opensource-checker`). All components run locally via Docker Compose with zero dependency on closed proprietary SaaS.
