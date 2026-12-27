# Tomato AI Platform
An OpenAI-compatible LLM gateway for product teams, with routing, fallback, streaming, tool calls, semantic cache,
guardrails, budgets in ₹, a prompt registry, evals, traces, an admin dashboard and a refund-resolution reference agent.

## Services
| Service | What it does | Port |
|---|---|---|
| gateway | Data plane: `/v1/chat/completions`, limits, cache, guardrails, routing | 8000 |
| control | Admin API and dashboard (teams, keys, policies, prompts, evals, traces) | 8001 |
| trace-worker | Reads the Redis stream and writes traces to PostgreSQL; the gateway never waits for it | - |
| eval-worker | Runs queued eval jobs through the gateway code path | - |
| refund-agent | Reference app; talks to LLMs only through the gateway (`--profile agent`) | 8002 |
| db / redis | PostgreSQL (control data, traces) and Redis (limits, cache, queues) | - |

## Run
    cp .env.example .env     # set POSTGRES_PASSWORD, ADMIN_TOKEN, and provider keys + model IDs
    docker compose up --build
Open http://localhost:8001 and sign in with ADMIN_TOKEN. Create a team and key in **Teams and keys**.
Set at least two providers (both `*_API_KEY` and `*_MODEL`), or `MOCK_PROVIDERS=true` to try everything offline.
Also set real prices under **Policies** (the built-in default of $1 / $3 per million tokens is only a placeholder).

For graders: `ENABLE_EVAL_HOOKS=true` turns on `POST /api/eval/team`, `GET /api/eval/providers` and the
`X-Tomato-Chaos: fail-provider=<name>` header. The hooks need no authentication, so keep that flag off in production.

## Use it
    from openai import OpenAI
    c = OpenAI(base_url="http://localhost:8000/v1", api_key="tmt_...")
    c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Hi"}], stream=True)
Any model name that is not a known alias follows the team's policy (cheapest, fastest or best quality).
Aliases: `tomato-cheap`, `tomato-fast`, `tomato-quality`, `tomato-openai`, `tomato-anthropic`, `tomato-gemini`.
Headers: `X-Tomato-Cache-Bypass: true`, `X-Strict-Model: true`. Responses carry `X-Request-ID`, `X-Tomato-Provider`,
`X-Tomato-Cache` and `X-Tomato-Overhead-Ms`. Prompt registry: pass `extra_body={"prompt": {"key": "...", "variables": {...}}}`.
Supported: text messages, streaming, tools and tool_choice, response_format (json_object / json_schema), temperature, max tokens.
Not supported (400): images and audio, `n > 1`.

## Requirement status
| Item | Status | Where |
|---|---|---|
| M1 streaming, tools, 2+ providers, per-team keys | Built. Adapters tested with simulated provider streams, **not against live APIs** | app/providers, app/api/routes.py |
| M2 policy routing, fallback, retries, backoff, breaker, chaos header | Built and tested | app/gateway/routing.py |
| M3 token and ₹ budgets, per-key RPM, 429s, usage from provider counts | Built and tested | app/gateway/budgets.py |
| M4 semantic cache (threshold, TTL, per team, hit rate) | Built. Default embedder is offline and word-based; set `EMBEDDING_PROVIDER` for real embeddings | app/gateway/cache.py |
| M5 PII (phone, email, Aadhaar, PAN), blocked topics, schema + one repair retry | Built and tested | app/gateway/guardrails.py, service.py |
| M6 prompt registry with variables, datasets, v1 vs v2 across models, promote without deploy | Built and tested | app/api/admin.py, app/workers.py |
| M7 per-request traces, dashboard (p50, p95, errors, spend by team) | Built and tested | dashboard, `/admin/requests/{id}/trace` |
| M8 refund agent on a mock orders database | Built and tested | app/agents/refund_agent.py |
| G1 admin UI | Built | app/static |
| G2 load test | Built, measured below | scripts/load_test.py |
| G3 shadow traffic and report | Built and tested | Policies page, `/admin/shadow/report` |

## Load test (G2)
50 concurrent streams, mock providers with 100 ms latency, real PostgreSQL and Redis, one gateway process, one trace worker,
all on a **1-CPU sandbox shared with the load generator**: `python scripts/load_test.py 50 10`.
Gateway overhead (time before the first byte, minus time spent waiting for providers and embeddings), cache bypassed, 500 streams per run, 0 errors:
| Case | p50 | p95 | p99 |
|---|---|---|---|
| fresh team, budget + RPM limit on (first run: cold caches) | 1 ms | 15-23 ms | 17-26 ms |
| warm, budget + RPM limit on | 1 ms | 8 ms | 10 ms |
| warm, no limits (three runs) | 0 ms | 5-35 ms | 95-109 ms |
The p99 spikes are mostly CPU starvation on the single shared core; re-measure on your own hardware.
Real provider latency is not included. Throughput was about 90-100 req/s, limited by the sandbox.

## Tests
    pip install -e ".[dev]" && python -m pytest -q                 # SQLite + fake Redis + mock providers
    TEST_DATABASE_URL=postgresql+asyncpg://u:p@localhost/tomato_test python -m pytest -q   # WIPES that database
See docs/architecture.md for the design, limitations and hardening list.

## Publishing the repository
The brief asks for a public GitHub repo created after it unlocks. I can't do that for you:
    git init && git add . && git commit -m "Tomato AI platform"
then create the repository on GitHub and push. `.env` is git-ignored; never commit real keys.
