# Playwright e2e

Smoke and gateway approval tests for the Hermes Synapse dashboard and `/api/gateway/pre-tool` hook.

The default suite is 6 tests (3 smoke + 3 gateway). `tests/llm-chat.spec.ts` is skipped unless `HS_LLM=1`.

## Prerequisites

A running stack with the gateway live-check override (dashboard on `127.0.0.1:9119`, backend published on `127.0.0.1:8000`) and `ALLOW_LOCAL_AUTH_FALLBACK=1`.

```bash
docker compose -f docker-compose.yml -f docs/gateway/docker-compose.gateway-live.yml up -d --build --wait
# Set HERMES_GATEWAY_BIND to the compose network gateway, then recreate backend
# (see docs/gateway/live-check.md and the e2e-smoke job in .github/workflows/test.yml).
```

## Run

```bash
cd e2e
npm ci
npx playwright install --with-deps chromium

export HS_BASE_URL=http://127.0.0.1:9119
export HS_GATEWAY_URL=http://127.0.0.1:8000/api/gateway/pre-tool
export HS_STACK_ENV=/path/to/compose/.env   # or export HERMES_GATEWAY_TOKEN yourself
export HS_DOCKER=docker                     # use "sudo docker" if the user is not in the docker group

npm run typecheck
npm run test:smoke
```

Do not print `.env`, OTP, or token values.

## Scenarios

1. Login page loads, no console errors.
2. Wrong OTP shows an error and stays logged out.
3. `/api/governance/approvals` without a session returns 401; `/api/status` returns 200.
4. A Bash hook call is denied and queued; the UI shows evidence; Approve; other args / other session stay denied; the exact retry is allowed once; a replay is a new PENDING.
5. Reject in the UI; a retry is denied as rejected.
6. The live Approvals badge increments without a reload.

Optional nightly (needs a real LLM key): `HS_LLM=1 npm run test:llm`. The workflow `.github/workflows/e2e-llm-nightly.yml` runs this only when the `OPENROUTER_API_KEY` repository secret is set.

## CI

The `e2e-smoke` job in `.github/workflows/test.yml` starts compose with a throw-away `.env` (random `POSTGRES_PASSWORD`, `QDRANT_API_KEY`, `JWT_SECRET`, `HERMES_GATEWAY_TOKEN`; dummy LLM settings; no real secrets), checks that the backend image freeze matches `backend/uv.lock`, runs `test:smoke`, uploads Playwright traces and screenshots on failure, and always tears the stack down.
