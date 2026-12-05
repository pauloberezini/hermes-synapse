# 🤝 Contributing to Hermes

Thank you for your interest in contributing! Hermes is built on **OSS-first principles** — self-hosted, zero vendor lock-in, and local-model friendly.

---

## 🚀 Getting Started in 5 Minutes

### Prerequisites

- Docker + Docker Compose (required)
- Python 3.11+ (for backend dev without Docker)
- Node.js 18+ (for frontend dev without Docker)

### 1. Fork & Clone

```bash
git clone https://github.com/YOUR_USERNAME/hermes-synapse
cd hermes-synapse
```

### 2. Configure Environment

```bash
cp .env.example .env
# Minimum required: set OPENROUTER_API_KEY (or use Ollama for fully local dev)
```

### 3. Launch in Development Mode (Hot-Reload)

```bash
docker compose -f docker-compose.dev.yml up
```

This starts the **dev-only** stack (do not use for a pilot):
- **Backend** on `http://127.0.0.1:8000` with file-watching (uvicorn `--reload`)
- **Frontend** on `http://127.0.0.1:5173` with Vite HMR
- **Qdrant** on `http://127.0.0.1:6333` (no API key)

Pilot / shared host: `docker compose up` (requires `POSTGRES_PASSWORD`, `QDRANT_API_KEY`, `JWT_SECRET`). See `docs/guide/getting-started.md`.

Backend Python deps come from `backend/uv.lock` (`uv sync --frozen` in the production image; `uv sync --dev --group postgres` for local pytest). CI compares the image freeze to the lock. Bump with `cd backend && uv lock --upgrade-package <name>` and commit `uv.lock`. `backend/constraints.txt` is only for `Dockerfile.dev`. OpenTelemetry is not part of the production image.

### 4. Verify Everything Works

```bash
curl http://127.0.0.1:8000/api/status     # → {"status": "online", ...}
open http://127.0.0.1:5173                # → Hermes Dashboard (dev compose)
```

Against a running pilot stack (`127.0.0.1:9119` and, with the gateway override, `:8000`):

```bash
cd e2e
npm ci && npx playwright install chromium
export HS_STACK_ENV=../.env   # or export HERMES_GATEWAY_TOKEN
npm run typecheck
npm run test:smoke
```

---

## 🧩 Adding a New Skill

Skills are the primary extension point. A skill is a set of Python functions exposed as LLM tools.

### Skill structure in `backend/tools.py`

```python
# 1. Define the implementation function
def my_new_tool(param: str) -> str:
    """Tool implementation logic here."""
    return f"Result for {param}"

# 2. Register it in the SKILLS_REGISTRY dict (in tools.py)
SKILLS_REGISTRY = {
    ...
    "my_skill": {
        "display_name": "My Skill",
        "tools": ["my_new_tool"],
        "description": "Does something useful",
    },
}

# 3. Add the tool schema to TOOL_SCHEMAS list (in tools.py)
{
    "name": "my_new_tool",
    "description": "Does something useful",
    "parameters": {
        "type": "object",
        "properties": {
            "param": {"type": "string", "description": "Input parameter"}
        },
        "required": ["param"]
    }
}
```

### Skill Guidelines (OSS Checklist ✅)

- ✅ **No hardcoded API keys** — read from `os.getenv()`
- ✅ **Graceful degradation** — return a helpful message if key is missing, not an exception
- ✅ **Local-first** — prefer open APIs / self-hosted alternatives
- ✅ **No proprietary lock-in** — if using a commercial API, check if there's an OSS equivalent

---

## 🏗️ Project Layout

```
backend/
├── main.py           # FastAPI routes (REST + WebSocket)
├── agent.py          # Core LLM loop (tool calling, streaming)
├── orchestrator.py   # DAG planner (multi-agent coordination)
├── database.py       # DB connection (PostgreSQL)
├── rag.py            # Vector memory (Qdrant + fastembed)
├── tools.py          # All skill implementations + schemas
├── subagents.py      # Specialized agent runners
└── scheduler.py      # Timer and alarm management

frontend/
├── src/
│   ├── components/   # React components
│   ├── tabs/         # Dashboard tab panels
│   └── App.jsx       # Main app + routing

e2e/                  # Playwright smoke + gateway approval tests (see e2e/README.md)
```

---

## 🐛 Reporting Bugs

Use the [Bug Report template](.github/ISSUE_TEMPLATE/bug_report.yml).

**Before opening a bug:**
1. Check [existing issues](https://github.com/pauloberezini/hermes-synapse/issues)
2. Try on the latest `main` branch
3. Include your Docker version and OS in the report

---

## 💡 Proposing Features

Use the [Feature Request template](.github/ISSUE_TEMPLATE/feature_request.yml).

**Feature acceptance criteria:**
- Does not introduce proprietary vendor dependencies without OSS alternative
- Can be run locally without cloud accounts
- Follows existing skill/module patterns

---

## 🏷️ Good First Issues

Look for issues tagged [`good first issue`](https://github.com/pauloberezini/hermes-synapse/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).

Ideas for new contributors:
- Add a new RSS feed source in `subagents.py`
- Write a unit test for an existing skill
- Improve a system prompt for one of the default agents
- Translate an agent prompt to a new language

---

## ✅ Pull Request Checklist

Before opening a PR, verify:

- [ ] Code runs with `docker compose up -d --build`
- [ ] No new hardcoded credentials or API keys
- [ ] New skills gracefully degrade when keys are missing
- [ ] No breaking changes to existing API routes without discussion
- [ ] PR description explains *what* changed and *why*
- [ ] If you changed the dashboard, auth, or the gateway approval flow, run `cd e2e && npm run test:smoke` against a running stack

---

## 🛡️ OSS Architecture Principles

Hermes enforces these principles to stay community-friendly:

1. **No vendor lock-in** — any OpenAI-compatible LLM works (Ollama, vLLM, OpenRouter)
2. **Zero-friction local dev** — `docker compose -f docker-compose.dev.yml up` with no cloud accounts required. The default `docker-compose.yml` is the secret-gated pilot stack.
3. **Modular skills** — add/remove capabilities without touching core orchestration

PRs that violate these principles will be kindly redirected to an OSS-compatible approach.

---

## 📦 Release Checklist (Maintainers)

Before publishing a release tag (per `vX.Y.Z`):

1. `CHANGELOG.md` has a header for the new version.
2. New env vars appear in `.env.example` and `docs/guide/getting-started.md`.
3. `grep -rniE "serper|\bSir\b" docs README.md` returns nothing.
4. `bash scripts/export_oss.sh` dry run: no leaks, `Coupling smell: 0`.
5. After `--push`: `gh run list --repo pauloberezini/hermes-synapse --limit 3` shows Release, Hermes CI and Deploy Docs green.
6. Open the live Pages URL and check the changed section.

---

## 📜 License

By contributing, you agree your code will be licensed under [MIT](LICENSE).
