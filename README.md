# 🍅 Tomato AI Platform

**One simple, safe front door for all your AI models.**

Instead of every app or team managing separate OpenAI, Anthropic, and Gemini API keys, spending limits, and prompt text in code, **Tomato AI Platform** puts everything behind one **OpenAI-compatible gateway** with a built-in **Admin Dashboard**.

> If your app already uses the official OpenAI SDK, you only change two lines (`base_url` and `api_key`), and you immediately get routing, failover, cost limits in ₹, caching, PII protection, prompt management, and live monitoring.

---

## ✨ What Can It Do?

- **One API for Multiple AI Providers**
  Works with **OpenAI**, **Anthropic**, and **Gemini** (plus a built-in **Mock mode** so you can test everything offline for free without any API keys).
- **Smart Routing & Automatic Fallback**
  Pick a strategy per request or per team:
  - `tomato-cheap` — picks the cheapest configured provider
  - `tomato-fast` — picks the fastest provider based on live response time
  - `tomato-quality` — picks the highest-quality provider order
  - `tomato-openai`, `tomato-anthropic`, `tomato-gemini` — pin to a specific provider
  - `auto` (or any custom name) — follows the team's saved policy
  If one provider times out or fails, a circuit breaker trips and the gateway automatically falls back to the next provider before streaming begins.
- **Team API Keys & Budgets (in ₹)**
  Create separate teams, issue `tmt_...` API keys with per-minute rate limits (`RPM`), and set daily/monthly spend limits in ₹ or monthly token caps. When a budget is hit, the gateway can either **block** requests (`429`) or **downgrade** traffic to a cheaper model.
- **Semantic Cache**
  Remembers recent answers for similar questions per team so repeated questions return instantly at zero LLM cost—while keeping exact numbers safe (so `"refund ORD-1001"` never reuses `"refund ORD-1002"`).
- **Safety Guardrails (PII & Blocked Topics)**
  Automatically masks emails, phone numbers, Indian PAN, and Aadhaar numbers before prompts leave your server (and across streamed output chunks), and blocks forbidden topics configured per team.
- **Prompt Registry (No Redeploy Needed)**
  Create, edit, version, publish (`development`, `staging`, `production`), roll back, or delete prompt templates with `{{variable}}` placeholders right from the UI.
- **Evaluations (Evals)**
  Build test datasets in the UI (`contains` or `equals` checks), edit or delete datasets, and test multiple prompts/versions across multiple models side-by-side for accuracy, speed, and cost.
- **Shadow Testing**
  Silently mirror a percentage of live traffic to a candidate model in the background to compare latency, cost, and answer similarity without affecting users.
- **Live Admin Dashboard & Request Traces**
  Monitor 24-hour KPIs, hourly traffic, team spend, provider health, and filter/paginate every request with step-by-step trace timings (without ever storing raw prompt or response text).
- **Reference Refund Agent**
  Includes a sample customer-support agent (`app/agents/refund_agent.py`) that uses tool calling against a mock orders database and enforces refund rules in code.

---

## 🧩 How It Works

```text
Your App / SDK  ──►  Gateway (:8000)  ──►  OpenAI / Anthropic / Gemini
                         │
                         ├──► Redis (rate limits, budgets, semantic cache, queues)
                         └──► Trace Worker ──► PostgreSQL (traces, teams, prompts, evals)
                                                   ▲
Your Browser    ──►  Admin Dashboard (:8001) ──────┘
```

### Services Included

| Service | What It Does | Port |
|---|---|---|
| `gateway` | Handles `/v1/chat/completions`, routing, limits, caching, guardrails | `8000` |
| `control` | Serves the Admin Dashboard UI & `/admin/*` management APIs | `8001` |
| `trace-worker` | Reads request events from Redis and saves safe metadata to PostgreSQL | — |
| `eval-worker` | Runs queued evaluation jobs in the background | — |
| `db` & `redis` | PostgreSQL 16 (config & traces) and Redis 7 (limits, cache, queues) | — |
| `refund-agent` | Optional demo support agent (`--profile agent`) | `8002` |

---

## 🚀 Quick Start (Docker)

### 1. Create your `.env` file
```bash
cp .env.example .env
```
Open `.env` and set:
- `POSTGRES_PASSWORD` (letters and numbers only)
- `ADMIN_TOKEN` (a strong random password for logging into the dashboard)
- Either:
  - **Free offline mode:** `MOCK_PROVIDERS=true` (no real API keys needed), **or**
  - **Live providers:** `MOCK_PROVIDERS=false` and fill in at least two `*_API_KEY` + `*_MODEL` pairs.

### 2. Start everything
```bash
docker compose up -d --build
```

### 3. Open the Dashboard
1. Go to **`http://localhost:8001`** in your browser.
2. Sign in with your `ADMIN_TOKEN`.
3. Open **Teams and keys** to create a team and copy its `tmt_...` API key.
4. Try sending a message in the **Playground** tab or from Python below.

---

## 💻 Using the Gateway in Python

Use the standard `openai` Python library—just point `base_url` at your gateway:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="tmt_your_team_key_here",
)

response = client.chat.completions.create(
    model="auto",  # or tomato-cheap, tomato-fast, tomato-quality, tomato-openai, etc.
    messages=[{"role": "user", "content": "Hello!"}],
    stream=True,
)

for chunk in response:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

### Useful Options
- **Use a saved prompt template:**
  ```python
  extra_body={"prompt": {"key": "support-assistant", "alias": "production", "variables": {"customer": "Asha"}}}
  ```
- **Request headers:**
  - `X-Tomato-Cache-Bypass: true` — skip semantic cache for this request
  - `X-Strict-Model: true` — disable fallback to other providers
- **Response headers returned:**
  `X-Request-ID`, `X-Tomato-Provider`, `X-Tomato-Cache`, `X-Tomato-Overhead-Ms`, and `X-Tomato-Prompt` (when using a prompt key).

---

## 🗄️ Database Schema

PostgreSQL stores all configuration, teams, prompts, evaluations, and privacy-safe request traces (**never raw prompts or LLM answers**).

![Tomato AI Platform Database Schema](assets/database-schema.png)

| Table | What It Stores |
|---|---|
| `teams` | Product teams using the gateway |
| `api_keys` | SHA-256 hashed team keys, roles (`inference` / `admin`), revocation flag, RPM limit |
| `team_policies` | One policy per team: routing strategy, ₹/token limits, blocked topics, cache & shadow rules |
| `model_prices` | Input/output USD price per million tokens per provider & model |
| `budget_events` | Audit log of budget warnings (`warn_ratio`) and rejected requests |
| `prompts` | Named prompt templates owned by each team |
| `prompt_versions` | Versioned prompt text, author, notes, and published status |
| `prompt_aliases` | Points `development`, `staging`, or `production` to a specific prompt version |
| `prompt_audit_events` | History of prompt `create`, `edit`, `publish`, and `rollback` actions |
| `eval_datasets` | Test question lists (`contains` / `equals` expectations and prompt variables) |
| `eval_runs` | Evaluation run status, selected prompts/models, and accuracy/latency/cost results |
| `request_records` | Safe per-request trace metadata (status, latency, tokens, cost, spans) |
| `shadow_results` | Primary vs. candidate model speed, cost, and answer similarity comparisons |

---

## 📁 Project Structure

```text
tomato-ai-platform/
├── app/
│   ├── main.py                # FastAPI startup, middleware, and service routing
│   ├── workers.py             # Background trace writer & evaluation runner
│   ├── agents/refund_agent.py # Demo tool-calling refund agent
│   ├── api/                   # Gateway (/v1/chat/completions), Admin (/admin/*), Auth, Health
│   ├── core/                  # Settings (.env), custom errors, JSON logging
│   ├── db/models.py           # SQLAlchemy database tables
│   ├── gateway/               # Routing, budgets, semantic cache, guardrails, telemetry
│   ├── providers/adapters.py  # OpenAI, Anthropic, Gemini, and Mock adapters
│   └── static/                # Admin dashboard UI (index.html, app.css, app.js)
├── assets/                    # README images (database-schema.png)
├── migrations/                # Alembic database migrations
├── scripts/                   # Helper scripts (demo, load test, cleanup, ERD generator)
├── tests/                     # Automated test suite (pytest)
├── ARCHITECTURE.md            # Detailed technical architecture & data flows
├── docker-compose.yml         # Full multi-service Docker setup
└── Dockerfile                 # Python 3.12 container image
```

---

## 🛠️ Useful Commands

- **Run automated tests** (Python 3.12+ with dev dependencies):
  ```bash
  pip install -e ".[dev]" && python -m pytest -q
  ```
- **Run the end-to-end demo script** (with `MOCK_PROVIDERS=true` and `ENABLE_EVAL_HOOKS=true`):
  ```bash
  ADMIN_TOKEN=your_admin_token python scripts/demo.py
  ```
- **Run the streaming load test**:
  ```bash
  TOMATO_API_KEY=tmt_... python scripts/load_test.py 50 10
  ```
- **Start the optional Refund Agent** (set `REFUND_AGENT_KEY` in `.env` first):
  ```bash
  docker compose --profile agent up -d
  ```
- **Read the deep-dive technical design:** see [ARCHITECTURE.md](ARCHITECTURE.md).
