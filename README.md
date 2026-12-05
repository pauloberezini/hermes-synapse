<div align="center">

# Hermes Synapse

## Runtime governance and human approvals for AI agents

Your agent works in the demo. Security will not sign off on production, because nobody can show who approved what it did. Hermes Synapse holds risky tool calls until a person approves that exact call, and writes every step to a hash-chained log you can check offline.

Built for SecOps, SRE and AI platform teams that have an agent they like and a security review they cannot pass yet.

</div>

1. An approval covers one call. Approving only records your decision. The agent then sends the same call again and it runs once. Change an argument and you get a new request.
2. Security can check the zip export without us. Requests, approvals, rejections and uses are chained with SHA-256. Export a zip, run one Python script from the standard library, and it fails if a row was changed or dropped. The signature check adds one package (cryptography).
3. Agents only get narrower. A child agent gets the tools that appear in both its own list and its parent's. BudgetGuard stops LLM calls once a session or global spend cap is reached.

It runs on your own machines with Docker Compose, under the MIT license. Any OpenAI-compatible model works, including a local one. MCP tools that are not marked read-only wait for a human by default.

[Run the approvals demo](https://pauloberezini.github.io/hermes-synapse/guide/approvals.html) · [Read the security model](https://pauloberezini.github.io/hermes-synapse/guide/security.html) · [Regulated fintech use case](https://pauloberezini.github.io/hermes-synapse/use-cases/regulated-fintech.html) · [Talk about a pilot](https://www.linkedin.com/in/pauloberezini/)

Known limits today: Approvals cover agents running in Hermes, including their calls to external MCP tools; there is no gateway in front of Claude Code, Cursor or other MCP clients. The approve endpoint does not check roles yet. The zip export is tamper-evident when you pin its head hash, and it carries no signatures. The JSON export carries signatures on checkpoints. The signature check adds one package (cryptography). The private key lives on the same host as the log. One maintainer.

<div align="center">

[Docs](https://pauloberezini.github.io/hermes-synapse/) · [Comparison](https://pauloberezini.github.io/hermes-synapse/guide/comparison.html) · [Security](https://pauloberezini.github.io/hermes-synapse/guide/security.html) · [Integrations](https://pauloberezini.github.io/hermes-synapse/guide/integrations.html) · [Approvals guide](https://pauloberezini.github.io/hermes-synapse/guide/approvals.html)

[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)
[![Python: 3.11+](https://img.shields.io/badge/Python-3.11+-3b82f6.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Supported-2563eb.svg)](https://www.docker.com/)
[![CI](https://github.com/pauloberezini/hermes-synapse/actions/workflows/test.yml/badge.svg)](https://github.com/pauloberezini/hermes-synapse/actions/workflows/test.yml)
[![Docs](https://github.com/pauloberezini/hermes-synapse/actions/workflows/deploy-docs.yml/badge.svg)](https://github.com/pauloberezini/hermes-synapse/actions/workflows/deploy-docs.yml)
[![GitHub Stars](https://img.shields.io/github/stars/pauloberezini/hermes-synapse?style=social)](https://github.com/pauloberezini/hermes-synapse/stargazers)

```bash
git clone https://github.com/pauloberezini/hermes-synapse && cd hermes-synapse
cp .env.example .env   # LLM key + POSTGRES_PASSWORD, QDRANT_API_KEY, JWT_SECRET
docker compose up -d --build
# Open http://127.0.0.1:9119
```

</div>

---

## Why

- A visual DAG of orchestrators and specialists. No cycles. Children cannot gain tools the parent does not have.
- Dynamic LLM planning instead of a hardcoded pipeline.
- A gate on risky tools. The operator reads the claim, the source and the exact arguments, approves that tool call, and then the agent has to send the same call again before anything runs. A replay is a new `PENDING` request.
- An append-only, hash-chained decision log you can export and check with a stdlib Python script. No Hermes install, no network.

Self-hosted. MIT. Docker Compose. Built by [Pavel Bereznichenko](https://github.com/pauloberezini) at [SupplyAlpha.ai](https://supplyalpha.ai).

How it compares to Microsoft Agent Governance Toolkit, LangGraph human-in-the-loop and a Slack button: [comparison](https://pauloberezini.github.io/hermes-synapse/guide/comparison.html). For teams under financial regulation: [regulated fintech](https://pauloberezini.github.io/hermes-synapse/use-cases/regulated-fintech.html).

---

## Feature highlights

Rehearsal shots from 29 Oct 2026 on `main` (`f4f92d5`). The command is `df -h /`. No real secrets in these frames.

**1. A Sys Ops shell call stops at PENDING, and the Approvals badge goes live**

![Communication Link chat: Sys Ops execute_command waiting for approval, live Approvals badge showing one pending request](docs/assets/screenshots/chat-sysops-pending-live-badge.png)

**2. The pending queue**

![Governance Approvals pending queue listing a Sys Ops execute_command request](docs/assets/screenshots/approvals-pending-queue.png)

**3. Claim, source, args, and hash - before anything runs**

![Governance Approvals modal with CLAIM, SOURCE, pretty-printed args, and truncated bundle hash](docs/assets/screenshots/approvals-claim-source-hash.png)

**4. Approve with a resolver note. Nothing executes yet.**

![Approval card with resolver note 'Read-only disk check, OK once' and Approve / Reject buttons](docs/assets/screenshots/approvals-approve-with-note.png)

**5. Re-send the same chat request. The approved command runs exactly once.**

![Chat after resend: Sys Ops ran the approved command once, tool returned exit_code 0](docs/assets/screenshots/chat-resend-runs-once.png)

**6. The same prompt again is not a free replay - a new PENDING item appears**

![Chat replay of the same df -h / request creating a new PENDING_APPROVAL instead of auto-running](docs/assets/screenshots/chat-replay-new-pending.png)

**7. Different args are a different hash. Two pending items can sit in the queue.**

![Pending queue with two execute_command requests, one for df -h /tmp and one for df -h /](docs/assets/screenshots/approvals-two-pending-different-args.png)

**8. The All tab keeps APPROVED, PENDING, and CONSUMED in one audit view**

![Approvals All tab showing APPROVED, PENDING, and CONSUMED statuses on the same request history](docs/assets/screenshots/approvals-all-tab-statuses.png)

**9. Export the log, pin the head, and watch tampering fail offline**

![Terminal: /decisions/verify ok, offline verify_decision_log.py --pin succeeds, then three tamper cases fail](docs/assets/screenshots/export-offline-verify-ok-tamper-fail.png)

Also in this README: [secret redaction in evidence](#secret-redaction), [append-only DB triggers](#append-only-hash-chain), and the [decision-log API](#verify-and-export).

---

## How it works

```mermaid
flowchart TD
    User[Operator / Telegram / API] --> Dash[Web dashboard]
    Dash --> Root[Root orchestrator Jarvis]
    Root --> Plan[DAG planner]
    Plan --> Child[Sub-orchestrator or specialist]
    Child --> Gate{gate_tool}
    Gate -->|safe tool| Run[Execute]
    Gate -->|high-risk / MCP write| Pend[PENDING + evidence bundle]
    Pend --> Human[Governance Approvals]
    Human -->|Approve| Approved[APPROVED]
    Human -->|Reject| Rejected[REJECTED - sticky in this session]
    Approved --> Resend[Operator re-sends the same call]
    Resend --> Consume[CONSUMED - runs once]
    Consume --> Log[Append-only decision log]
    Pend --> Log
    Approved --> Log
    Rejected --> Log
    Log --> Verify["/decisions/verify + export.zip"]
    Verify --> Offline["scripts/verify_decision_log.py --pin"]
```

**Planning.** The root orchestrator (`jarvis`) builds a DAG of steps and delegates to specialists. Nested orchestrators re-plan among their own children. Cycle detection keeps the graph acyclic.

**Permission intersection.** A child's effective tools are `child.skills ∩ parent.skills`. Auto-hired specialists are capped the same way. An empty parent cap is an empty set, not "unrestricted".

**The gate.** `execute_tool` calls `gate_tool` before the tool body. High-risk built-ins and MCP tools that are not marked read-only wait for a human. Approve does **not** run the tool. The model must call again with identical arguments; the gate consumes the `APPROVED` row and runs once.

**Evidence.** Each new request captures a redacted bundle (plan step, inputs, upstream excerpts, flags) and hashes a canonical view of it (`bundle_hash`). The hash binds what the reviewer can actually see.

**Audit.** Every `REQUESTED` / `APPROVED` / `REJECTED` / `CONSUMED` event is appended to a hash chain. Database triggers reject in-place edits. You can verify in-process or from a zip with no Hermes install.

---

## Integrations

Only connectors the tree actually implements are listed. Optional keys degrade cleanly: the agent tells you what is missing instead of crashing.

### LLM providers

Any **OpenAI-compatible** chat API:

| Provider | How |
|---|---|
| [OpenRouter](https://openrouter.ai) (default) | `LLM_API_BASE=https://openrouter.ai/api/v1` + `OPENROUTER_API_KEY` |
| [Ollama](https://ollama.com) (local) | `LLM_API_BASE=http://host.docker.internal:11434/v1`, `LLM_MODEL=llama3`, placeholder key |
| vLLM / LM Studio / LocalAI | Same pattern: point `LLM_API_BASE` at the `/v1` endpoint |

Per-agent overrides: `AGENT_MODEL_CODE`, `AGENT_MODEL_RESEARCH`, `AGENT_MODEL_ANALYST`, `AGENT_MODEL_PLANNER`, `AGENT_MODEL_SPECIALIST`.

### Agent frameworks and extension points

| Surface | What it is |
|---|---|
| **MCP client** | Connect MCP servers from `mcp_config.json` / the MCP tab. Tools are registered into `TOOLS_SCHEMA` at connect time. Write-shaped MCP tools wait for approval unless `readOnlyHint: true` or `destructiveHint: false`. |
| **`hermes_sdk`** | Decorator API (`@skill` / `@tool`) for community skills and marketplace packages. |
| **Plugin boundary** | Drop `backend/<name>/plugin.py`. Core calls hooks (`init_plugin`, `get_extra_agents`, `high_risk_tools`, `market_data_provider`, `handle_fast_command`, …) and never imports a plugin by name. |
| **Skills marketplace** | `/api/marketplace/*` registry for discovering and registering skill packages. Default billing is a no-op free adapter; a Stripe adapter is used only when `STRIPE_SECRET_KEY` is set. |
| **P2P agent mesh** | `AgentMeshRouter` for capability matching, peer discovery, and task delegation between agent nodes. |

### Tools and data connectors

| Integration | Env / notes |
|---|---|
| Telegram bot | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ADMIN_ID` - OTP delivery and chat UI |
| [SearXNG](https://github.com/searxng/searxng) | `SEARXNG_URL` - self-hosted metasearch, no paid search key |
| OpenWeatherMap | `OPENWEATHERMAP_API_KEY` |
| Todoist | `TODOIST_API_TOKEN` - list / add / delete (delete is high-risk) |
| Google Calendar | OAuth2 desktop credentials via `GOOGLE_CLIENT_SECRET_PATH` |
| Obsidian Local REST API | `OBSIDIAN_API_KEY`, host/port/vault - search, read, write, vault sync (note create is high-risk) |
| Market data | Default `MARKET_DATA_PROVIDER=http`: CoinGecko (crypto) + Yahoo Finance (stocks). Other names resolve through a plugin hook. |
| RSS nodes | Built-in RSS skill + dashboard tab |
| Qdrant | Vector memory / RAG (Compose service) |
| GraphRAG | Optional knowledge-graph indexing (`backend/graphrag.py`) |
| PostgreSQL 16 | Required datastore in Compose (`DATABASE_URL`) |
| Hugging Face FastEmbed | `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN` for local embeddings |
| Voice | Browser `SpeechRecognition` for STT and `speechSynthesis` for TTS in the dashboard (not a local Whisper stack) |
| Auto-hire | `AUTO_HIRE=ask` (default) / `on` / `off` - planner can create a capped specialist when nobody covers the request |
| Docker / Swarm / Kubernetes | Pilot: `docker-compose.yml` (loopback dashboard, required secrets). Dev-only: `docker-compose.dev.yml`. Swarm/k8s manifests are examples, not a hardened pilot. |

A GitHub skill in `hermes_sdk/examples/` is a template, not a seeded connector. Do not confuse it with a built-in GitHub integration.

---

## Security

Hermes is a **runtime governance layer**, not a claim that every code path is gated. The mechanisms below are the ones in the tree today.

### What is gated

`execute_tool` → `gate_tool` (`backend/tools.py`, `backend/governance.py`).

Built-in high-risk names (`HIGH_RISK_TOOLS`):

`execute_command`, `execute_code`, `create_obsidian_note`, `delete_todoist_task`, `create_subagent`, `update_subagent`, `delete_subagent`, `change_agent_skills`, `assign_role`, `clear_history`, `clear_decision_logs`, `set_log_level`, `export_or_purge_audit`

Plugins can add names via `high_risk_tools()`. MCP tools go through `mcp_tool_needs_approval`: omitted annotations follow MCP defaults (`readOnlyHint` false, `destructiveHint` true) and wait; a tool opts out with `readOnlyHint: true` or `destructiveHint: false`.

The match key is **session id + action + payload**, not a global "this agent is trusted" flag. An approval granted in chat A cannot be spent in chat B.

### Approvals tied to the exact tool call and arguments, usable once

1. First call of a high-risk tool → `PENDING`, evidence row, `REQUESTED` log event. The tool reply is `PENDING_APPROVAL` plus a hint to call again with identical arguments after approval.
2. Operator reviews CLAIM (tool, agent display name, session, args, `bundle_hash`) and SOURCE (plan step or `direct_route` user instruction, upstream excerpts).
3. **Approve does not run the tool.** It writes `APPROVED` with the operator `Principal` (`local-admin` for OTP, JWT `sub` otherwise).
4. The next identical call in that session `consume`s the row: `APPROVED` → `CONSUMED`, then the tool body runs **once**. `CONSUMED` is written by `system`.
5. Sending the same prompt again opens a **new** `PENDING` request. Consumed approvals are not reused.
6. Different args (for example `df -h /` vs `df -h /tmp`) are a different payload key and a different hash.
7. `REJECTED` stays blocking in that session (no cooldown unless you add one later). A new session can open a new request.

### Evidence hash (`bundle_hash`)

Pipeline inside `gate_tool` for a new request: **build → redact → cap → hash → insert**. Redaction runs before hashing, so the digest binds what the reviewer sees.

Hashed (`hash_view` in `backend/evidence.py`): `schema_ver`, `agent_id`, `action_name`, `inputs`, `plan`, upstream `{kind,name,sha256,truncated,reason}`, `flags`.

**Not hashed:** `description`, `excerpt` text, `links`, `step_context` (the step body is hashed as an upstream item instead). Editing only the human-readable description does not fail the verifier; editing `inputs`, plan, upstream hashes, or flags does.

Canonical JSON is RFC 8785-style (`backend/canonical.py`: sorted keys, no extra whitespace). `payload_hash` on each decision row is `sha256(canonical_json(payload))`.

### Secret redaction

`PIIGuard` masks known formats in evidence, list/detail API payloads, and resolver notes: OpenAI-style `sk-…` keys, GitHub `gh*_` tokens, bearer tokens, generic `api_key=` assignments, emails, phones, card numbers, US SSNs. The Approvals UI shows tokens such as `[API_KEY_OPENAI_REDACTED]`.

![Approvals evidence with Authorization Bearer token replaced by API_KEY_OPENAI_REDACTED](docs/assets/screenshots/evidence-api-key-redacted.png)

Limits, stated plainly:

- The matcher only catches **known formats**. A novel secret shape can slip through. Do not paste live keys into demo prompts.
- `approval_requests.payload` is still stored as the raw JSON match key so retries can be compared. List/detail HTTP responses mask it. Hash-and-mask of that column is tracked as follow-up work (internal R2-4).
- Tool arguments may also appear in server logs.

### Append-only hash chain

`approval_decisions` is a per-tenant hash chain. Each row's `entry_hash` covers tenant, request, event, actor, roles, auth method, action, `payload_hash`, `bundle_hash`, reason, timestamp, and `prev_hash`. Genesis `prev_hash` is 64 zeros.

SQLite and Postgres triggers abort `UPDATE`/`DELETE` on `approval_decisions` and `UPDATE` on `approval_evidence`. `DELETE` on evidence is allowed so a request can cascade - and **the verifier must catch a missing evidence row**.

![sqlite rejecting UPDATE/DELETE on approval_decisions; /decisions/verify returns evidence missing after an evidence DELETE](docs/assets/screenshots/db-append-only-evidence-missing.png)

![GET /api/governance/decisions showing seq, event, actor, entry_hash, prev_hash](docs/assets/screenshots/decision-log-hash-chain-api.png)

The zip export is **tamper-evident** when you pin the head hash, and it carries no signatures. Someone who rewrites the whole chain *and* the copy of the head hash you kept can still pass an unpinned zip check. Pin the head. The JSON export carries signatures on checkpoints. The signature check adds one package (cryptography). The private key lives on the same host as the log. This is not an encrypted ledger.

### Verify and export

| Endpoint | Role |
|---|---|
| `GET /api/governance/decisions/verify` | Walk the chain in the database, recompute each `entry_hash` / `prev_hash`, and re-hash stored evidence. |
| `GET /api/governance/decisions` | Paginated log (`before_seq`, `limit`). |
| `GET /api/governance/decisions/export` and `/export.zip` | Zip of `decisions.jsonl`, `evidence/<id>.json`, `manifest.json`, `VERIFY.md`. |
| `GET /api/governance/approvals` | Summaries; `payload` is masked. `?pending_only=true`. |
| `POST /api/governance/approvals/{id}/resolve` | `APPROVED` or `REJECTED`. A client-supplied `bundle_hash` in the body is ignored; the server uses the stored hash. |

Offline (Python 3.11+ stdlib only - the checker is **not** inside the zip):

```bash
curl -f -H "Authorization: Bearer <TOKEN>" \
  "http://127.0.0.1:9119/api/governance/decisions/export.zip" -o decisions.zip

python3 scripts/verify_decision_log.py decisions.zip --pin <head_hash>
# ok checked=N head=H   → exit 0
# FAIL seq=N <reason>   → exit 1
```

`--pin` fails if that `entry_hash` is missing, including a truncated tail whose `manifest.json` was rewritten to match.

### Login and identity

- Dashboard login is a **6-digit OTP** (5 minute TTL, single use, hashed in the database, 5 failed attempts lock the code out). It is sent on Telegram and, in development, written to `backend/data/.current_otp` (mode `0600`). The plaintext code is not written to logs.
- Local OTP sessions are stored as SHA-256 token hashes in `auth_sessions` (12h sliding TTL, logout sets `revoked_at`) so they survive restarts and work across replicas.
- Optional `JWT_SECRET` enables HS256 JWT sessions (`alg=none` is rejected). RBAC roles: admin > editor > operator > viewer. Sign-in by code takes its role from the user record; when `HERMES_OWNER_EMAIL` is set, that session is the owner.
- Decision events record a `Principal` (`subject`, `roles`, `tenant_id`, `auth_method`).

### Permission intersection and budgets

- Child tools = child skills ∩ parent skills (`backend/agent.py`, `backend/orchestrator.py`, `backend/agent_factory.py` `cap_skills`).
- `BudgetGuard` enforces per-session and global USD caps from `app_settings` / `session_metadata` before LLM calls.
- `MemoryGuard` scans documents for common prompt-injection markers before RAG indexing.

### Known limitations (do not skip)

| ID | What it means |
|---|---|
| **R1-2** | Closed. `execute_code` is in `HIGH_RISK_TOOLS` and calls `gate_tool` before the sandbox POST. The approval is tied to the exact tool call and arguments (`{"code": ...}`), and is usable once. A PENDING/REJECTED result does not enter the auto-correct loop; each new script is a new payload. Nested orchestrators skip code/analyst when `python_sandbox` is missing from the skill intersection. `CODE_AGENTS_ENABLED` defaults to false (fail closed on unset and unrecognised values). |
| **R2-4** | Raw tool args remain in `approval_requests.payload` for matching. Evidence and HTTP responses are masked. |
| **R2-2** | A `REJECTED` call stays rejected for that session with no cooldown. |
| **R2-6** | OTP sessions persist in `auth_sessions` (hash + TTL + revoke). |
| **R3-1** | `COMPLEXITY_ROUTING` from the environment can leak into `backend/tests/test_agent.py` (test isolation, not a runtime bypass). |
| Hash coverage | `bundle_hash` does not cover `description` / `links` / excerpts. |
| Verifier | The zip export is tamper-evident with `--pin` and carries no signatures. The JSON export carries signatures on checkpoints. The signature check adds one package (cryptography). The private key lives on the same host as the log. Not encrypted. |
| PIIGuard | Known regexes only. |

Roadmap for signed manifests: [ROADMAP.md](ROADMAP.md) and `docs/specs/approvals-demo-hardening-phase2.md`.

---

## Quick start

> **Requirements:** Docker and Docker Compose.

```bash
git clone https://github.com/pauloberezini/hermes-synapse
cd hermes-synapse
cp .env.example .env
# Set OPENROUTER_API_KEY (or point LLM_API_BASE at Ollama and use a placeholder key)
# Set POSTGRES_PASSWORD, QDRANT_API_KEY, JWT_SECRET (openssl rand -hex 32)

docker compose up -d --build
```

- Dashboard: [http://127.0.0.1:9119](http://127.0.0.1:9119) (API via `/api`)

Compose fails fast if those secrets are missing or are known defaults. Postgres, Qdrant, and the backend port stay on the internal network. Full pilot notes: [Getting started](https://pauloberezini.github.io/hermes-synapse/guide/getting-started.html).

Login: a 6-digit OTP is sent to Telegram when configured. In development it is also written to `backend/data/.current_otp` (not printed in logs).

**Local model (Ollama)** in `.env`:

```bash
LLM_API_BASE=http://host.docker.internal:11434/v1
LLM_MODEL=llama3
OPENROUTER_API_KEY=local
```

Hot-reload development:

```bash
docker compose -f docker-compose.dev.yml up
# UI http://127.0.0.1:5173  ·  API http://127.0.0.1:8000  (dev-only)
```

`AUTO_HIRE=ask` (default) creates a specialist and waits for `POST /api/subagents/{id}/confirm`. `on` hires and runs in the same turn. `off` reports the gap and creates nothing. Hired agents never receive skills the parent does not already have.

---

## Demo walkthrough

No LLM key, no Docker: **`make demo`**. Scripted agent, real `gate_tool`, mocked tool bodies. Talk track: [docs/demo/DEMO.md](docs/demo/DEMO.md). `make demo-reset` wipes the isolated demo DB.

A live dashboard run still uses Sys Ops (`shell_execution` → `execute_command`) or Code Engineer (`python_sandbox` → `execute_code`). Both wait for Approve, then a retry of the identical payload. Never put a real key in the prompt.

1. New chat, for example "Disk check". Send: `Ask Sys Ops to run \`df -h /\` on the server.`
2. Execution stops. The Approvals badge counts up. Open **Governance Approvals**.
3. Expand evidence. Check CLAIM args (`{"command": "df -h /"}`) and the hash. Check SOURCE (planner step, or `direct_route` on a direct chat).
4. Write a resolver note. Click **Approve** (or press `A` when the row is focused). Status becomes `APPROVED`. The command has **not** run.
5. Send the same request again in that chat. The gate consumes the approval, Sys Ops runs once, status becomes `CONSUMED`. Output is in the trace.
6. Send it a third time. A **new** `PENDING` item appears. The previous approval is spent.
7. Ask for `df -h /tmp`. That is a different payload and a different hash.
8. Open the **All** tab: `APPROVED` / `PENDING` / `CONSUMED` stay on the timeline.
9. Export and verify:

```bash
curl -f -H "Authorization: Bearer <TOKEN>" \
  http://127.0.0.1:9119/api/governance/decisions/verify
curl -f -H "Authorization: Bearer <TOKEN>" \
  http://127.0.0.1:9119/api/governance/decisions/export.zip -o decisions.zip
python3 scripts/verify_decision_log.py decisions.zip --pin <head_hash>
```

Full operator guide: [docs/guide/approvals.md](docs/guide/approvals.md).

Video (canvas, Telegram, DAG planning): [YouTube](https://youtu.be/3GFh-1Gglno).

---

## Architecture

```
User ──→ Web dashboard (React, port 9119)
           │
           ▼
     Root orchestrator (jarvis)          ← DAG entry
          / \
   Sub-orch   Specialist                 ← Hierarchical delegation
        |         |
   Specialists  Skills                   ← web_search, shell_execution, …
                                          MCP tools, plugin tools

AllowedTools = ChildTools ∩ ParentTools
RiskyTools   → gate_tool → human → consume once
```

Seeded on first launch (keys optional; missing keys return a clear error):

| Agent | Skills |
|---|---|
| **Jarvis (Main)** - root orchestrator | - |
| **Search Agent** | `web_search` (SearXNG, weather, RSS) |
| **Code Engineer** | `python_sandbox` (`execute_code` is HITL-gated) |
| **Data Analyst** | `python_sandbox` (reuses Code Engineer) |
| **Scheduler** | `timers_alarms` |
| **Market Monitor** | `market_monitor` |
| **Daily Planner** | `google_calendar`, `todoist_sync` |
| **Sys Ops** | `shell_execution` |
| **Football Analyst** | `web_search` |

One-click OSS presets: **Engineering Shop** and **OSINT Bureau** (`backend/presets.py`). Plugins may add more.

Other dashboard surfaces: visual DAG canvas, 2.5D pixel office, Kanban task board with checkout locks, heartbeat pulse execution, MCP tab, Obsidian tab, RSS, marketplace, metrics, scheduler.

---

## Roadmap

Shipped on current `main` includes DAG orchestration, PostgreSQL, Qdrant / GraphRAG, Telegram, MCP client, plugin boundary, `hermes_sdk`, marketplace registry, voice in the browser, OTP + optional JWT RBAC, Paperclip-style BudgetGuard, HITL approvals with evidence bundles, and the immutable decision log.

Still ahead: production multi-cluster mesh, WebRTC voice / local multimodal, marketplace monetization beyond the no-op adapter, and a signed export manifest.

See [ROADMAP.md](ROADMAP.md) for the full specification.

---

## Python dependencies

The backend image and `uv run pytest` install from `backend/uv.lock`. CI (`e2e-smoke`) fails if the image freeze does not match that lock. To bump one package:

```bash
cd backend
uv lock --upgrade-package fastapi   # then commit uv.lock
```

`backend/constraints.txt` is only for `backend/Dockerfile.dev` (OTel pins). OpenTelemetry is not imported by backend runtime code and is not installed in the production image. Do not `pip install` unpinned specs into the production image.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/pauloberezini/hermes-synapse
cd hermes-synapse
docker compose -f docker-compose.dev.yml up
```

---

## License

MIT - see [LICENSE](LICENSE). Copyright (c) 2026 Paul Berezini (Pavel Bereznichenko).

---

## Contact

Hermes Synapse is built by **Pavel Bereznichenko** at **[SupplyAlpha.ai](https://supplyalpha.ai)**.

[Star the repo](https://github.com/pauloberezini/hermes-synapse) · [Open an issue](https://github.com/pauloberezini/hermes-synapse/issues) · [Read the docs](https://pauloberezini.github.io/hermes-synapse/)
