Source: docs/pilot-runbook.md @ a35d18a3aa02096d1d65f989681cfad9570a91ef

## Time to first approval

Approve does **not** run the tool. The next identical payload in that session is consumed once.

### UI (needs an LLM)

1. Open Communication Link. New chat.
2. Send: `Ask Sys Ops to run \`df -h /\` on the server.`
3. Governance Approvals → read CLAIM + SOURCE → Approve with a note.
4. Send the **same** prompt again. Status becomes `CONSUMED`.

Full walkthrough: [Approvals](./guide/approvals).

This validator had **no LLM key**, so the chat path was not timed. The API path below was.

### API (verified, no LLM)

```bash
TOKEN=...   # from verify-code

docker compose exec -T -e PYTHONPATH=/app backend python3 - <<'PY'
from backend.governance import gate_tool
print(gate_tool("pilot-session", "execute_command", {"command": "df -h /"}))
PY
# → {"status":"PENDING_APPROVAL","request_id":1,...}

curl -sS -H "Authorization: Bearer $TOKEN" \
  'http://127.0.0.1:9119/api/governance/approvals?pending_only=true'

curl -sS -X POST -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"decision":"APPROVED","resolver_note":"Read-only df -h /"}' \
  http://127.0.0.1:9119/api/governance/approvals/1/resolve
```

Measured: PENDING → APPROVED in under a second. Identical `gate_tool` call then returned `None` (consume); `execute_command("df -h /")` ran with `exit_code: 0`. `GET /api/governance/decisions/verify` → `ok checked=3`.

## Enabling code agents (explicit)

Pilot compose and `.env.example` default **`CODE_AGENTS_ENABLED=false`**. Unset and unrecognised values fail closed: no sandbox POST, no approval row, no LLM self-correction. Sys Ops `execute_command` is unrelated and still HITL-gated.

**Risk.** `true` lets the Code Engineer / Data Analyst run operator-approved Python inside `jarvis-sandbox` (1 CPU, 2 GiB, isolated `sandbox-net`, non-root uid 10002). Approve still does not run the tool; the next identical payload is consumed once. Do not enable on a shared host unless that is acceptable.

To turn it on:

```bash
# .env — then recreate backend so the running process sees it
CODE_AGENTS_ENABLED=true
docker compose up -d --force-recreate --no-deps backend
```

To turn it off, set `false` (or anything other than `true`/`1`/`yes`/`on`) and recreate.

| Value | `code_agents_enabled()` | `execute_code` |
|---|---|---|
| unset / `false` / `0` / `off` | false | `status=DISABLED`, no approval row |
| `true` / `1` / `yes` / `on` | true | HITL gate, then sandbox |
| `maybe` (or anything else) | false | same fail-closed |

`docker-compose.dev.yml` (DEV ONLY) hardcodes `CODE_AGENTS_ENABLED=true` so local hot-reload can hit the sandbox. Pilot `docker-compose.yml` defaults to false.

Existing installs that relied on the old default-on behavior must set `CODE_AGENTS_ENABLED=true`.

## Offline verification of the hash-chained log

Two checkers exist. Use the zip one offline.

| Tool | Needs | Use |
|---|---|---|
| `scripts/verify_decision_log.py` | Python 3.11+ **stdlib only**, an `export.zip` | Air-gapped verify. **This is the pilot path.** |
| `scripts/verify_audit_chain.py` | a running backend + `DATABASE_URL` (imports `backend.decision_log.verify`) | Live DB. Not offline. |
| `GET /api/governance/decisions/verify` | logged-in API | Live DB via HTTP |

No extra CLI was added. The zip checker is already the offline verifier.

```bash
curl -fsS -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:9119/api/governance/decisions/export.zip -o decisions.zip

python3 scripts/verify_decision_log.py decisions.zip
# ok checked=N head=H     ← copy H exactly (64 hex chars, not the "head=" prefix)

python3 scripts/verify_decision_log.py decisions.zip --pin H
```

Zip layout: `decisions.jsonl`, `evidence/<id>.json`, `manifest.json`, `VERIFY.md`. Exit 0 = chain + evidence hashes match. `--pin` fails if that `entry_hash` is missing (truncated tail). The zip export is tamper-evident when you pin the head hash and carries no signatures. The JSON export carries signatures on checkpoints. The signature check adds one package (cryptography). The private key lives on the same host as the log.

Verified here: `ok checked=3` then `--pin` on the 64-char head.

