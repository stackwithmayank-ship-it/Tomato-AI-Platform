# Tomato AI Platform Architecture

Tomato AI Platform is an OpenAI-compatible LLM gateway and control plane for product teams. It separates low-latency inference traffic (**data plane**) from administration, analytics, and evaluation workflows (**control plane** and **background workers**), backed by PostgreSQL and Redis.

---

## 1. System Topology

```mermaid
flowchart LR
    Client["Client Apps / SDKs"] -->|"POST /v1/chat/completions"| GW["Gateway Service (:8000)"]
    Agent["Refund Agent (:8002)"] -->|"OpenAI SDK"| GW

    GW <-->|"RPM, Budgets, Cache, Breakers"| Redis[("Redis 7")]
    GW -->|"HTTPS SSE"| OpenAI["OpenAI API"]
    GW -->|"HTTPS SSE"| Anthropic["Anthropic API"]
    GW -->|"HTTPS SSE"| Gemini["Gemini API"]
    GW -->|"XADD traces (async)"| Redis

    Redis -->|"XREADGROUP"| TraceW["Trace Worker"]
    TraceW -->|"INSERT RequestRecord"| PG[("PostgreSQL 16")]

    Admin["Admin User / Browser"] -->|"HTTP :8001"| Control["Control Service (:8001)"]
    Control <-->|"CRUD, Queries, Overview"| PG
    Control -->|"Playground proxy"| GW
    Control -->|"RPUSH eval-jobs"| Redis

    Redis -->|"BLPOP eval-jobs"| EvalW["Eval Worker"]
    EvalW -->|"Gateway.chat()"| GWPath["In-process Gateway"]
    EvalW -->|"Save results & summary"| PG
```

### Services ([docker-compose.yml](docker-compose.yml))

| Service | Entrypoint / Command | Port | Responsibility |
|---|---|---|---|
| `db` | `postgres:16` | `5432` (internal) | Source of truth for teams, keys, policies, prices, prompts, evals, shadow results, and request traces |
| `redis` | `redis:7` (AOF enabled) | `6379` (internal) | Atomic RPM/budget counters, semantic cache lists, breaker status hash, `traces` stream, `eval-jobs` list |
| `migrate` | `alembic upgrade head` | — | Applies SQLAlchemy/Alembic schema migrations before app services start |
| `gateway` | `uvicorn app.main:create_app` (`SERVICE=gateway`) | `8000` | Data plane: `/v1/chat/completions`, `/health/*`, and optional `/api/eval/*` hooks |
| `control` | `uvicorn app.main:create_app` (`SERVICE=control`) | `8001` | Control plane: `/admin/*` API, static dashboard UI (`/`), `/metrics`, `/health/*`, and Playground proxy |
| `trace-worker` | `python -m app.workers traces` | — | Consumes the Redis `traces` stream and inserts `RequestRecord` rows into PostgreSQL |
| `eval-worker` | `python -m app.workers evals` | — | Pops jobs from `eval-jobs`, runs prompts/models through `Gateway.chat()`, and writes summaries |
| `refund-agent` | `uvicorn app.agents.refund_agent:app` (`--profile agent`) | `8002` | Reference tool-calling support agent talking to LLMs exclusively via `gateway` |

---

## 2. Repository Structure

```text
tomato-ai-platform/
├── app/
│   ├── main.py                 # FastAPI factory, lifespan wiring, request-size & safe logging middleware
│   ├── workers.py              # Async trace-writer and eval-runner background loops
│   ├── agents/
│   │   └── refund_agent.py     # Reference refund-resolution agent + mock SQLite orders DB
│   ├── api/
│   │   ├── admin.py            # /admin/* endpoints (teams, keys, policies, prompts, evals, requests, overview)
│   │   ├── deps.py             # API key generation/hashing, Bearer auth, Principal role checks
│   │   ├── health.py           # /health/live and /health/ready dependency probes
│   │   └── routes.py           # /v1/chat/completions, SSE formatter, /metrics, /api/eval/*, Playground proxy
│   ├── core/
│   │   ├── config.py           # Pydantic BaseSettings (.env validation & SecretStr handling)
│   │   ├── errors.py           # GatewayError (HTTP) and ProviderError (upstream retryability)
│   │   └── logging.py          # JSON structured logger (only logs explicit `safe` metadata)
│   ├── db/
│   │   └── models.py           # SQLAlchemy ORM models
│   ├── gateway/
│   │   ├── budgets.py          # Redis fixed-window RPM limiter & micro-USD/token reserve-settle logic
│   │   ├── cache.py            # Semantic cache (OpenAI/Gemini/local word-hash embedder + Redis lists)
│   │   ├── guardrails.py       # Regex PII masking (email, PAN, Aadhaar, phone) & blocked-phrase matching
│   │   ├── routing.py          # Alias resolution, strategies, retries, backoff, and per-process Circuit Breaker
│   │   ├── schemas.py          # OpenAI-compatible ChatRequest, Message, ToolCall, and PromptRef schemas
│   │   ├── service.py          # Gateway orchestration pipeline (auth cache -> guardrails -> cache -> provider -> trace)
│   │   └── telemetry.py        # Prometheus counters/histograms/gauges and OpenTelemetry tracer handle
│   ├── providers/
│   │   └── adapters.py         # OpenAI, Anthropic, Gemini, and MockProvider stream adapters
│   └── static/
│       ├── index.html          # Single-page dashboard shell
│       ├── app.css             # Light/dark theme, layout, charts, tables, and responsive styles
│       └── app.js              # XSS-safe DOM client for Overview, Requests, Teams, Policies, Prompts, Evals, Playground
├── migrations/                 # Alembic environment and SQL migrations (0001_teams, 0002_platform_tables)
├── scripts/                    # demo.py, load_test.py, purge.py
└── tests/                      # Pytest suite (test_foundation.py, test_platform.py, conftest.py)
```

---

## 3. Data-Plane Request Lifecycle

Every request to `POST /v1/chat/completions` ([app/api/routes.py](app/api/routes.py) and [app/gateway/service.py](app/gateway/service.py)) passes through the following pipeline:

```mermaid
flowchart TD
    A["Incoming POST /v1/chat/completions"] --> B["Middleware: UUID request_id & max_body_bytes check"]
    B --> C["Bearer Auth (5s in-process key cache)"]
    C --> D["Per-key RPM check in Redis (fail-open if Redis down)"]
    D --> E["Normalize messages & resolve PromptRef ({{vars}})"]
    E --> F["Input Guardrails: blocked phrases & PII mask/block"]
    F --> G{"Semantic Cache eligible?"}
    G -->|"Hit"| H["Replay cached text SSE/JSON (cost=0)"]
    G -->|"Miss / Off"| I{"Team has budget limits?"}
    I -->|"Yes"| J["Redis atomic reserve (downgrade or 429 on exceed)"]
    I -->|"No"| K["Router.chain() by alias / policy strategy"]
    J --> K
    K --> L["Router.open(): Circuit Breakers + retries + fallback"]
    L --> M["Stream events + 48-char holdback output PII & topic checks"]
    M --> N{"response_format JSON?"}
    N -->|"Invalid JSON/Schema"| O["1 automatic repair retry (422 if still invalid)"]
    N -->|"Valid or text"| P["Store cache (if eligible) & spawn shadow call (%)"]
    P --> Q["Settle actual cost/tokens in Redis & enqueue trace to Redis stream"]
```

### Key Behaviors
- **Fallback boundary**: Fallback across providers (`Router.open` in [app/gateway/routing.py](app/gateway/routing.py)) happens *before* the first stream event is sent to the caller. Once streaming starts, a mid-stream failure terminates the response with a `stream_failed` error and charges for tokens already produced.
- **Routing aliases** ([app/gateway/routing.py](app/gateway/routing.py)):
  - `tomato-cheap` (lowest combined input+output price), `tomato-fast` (lowest moving-average time-to-first-event), `tomato-quality` (`anthropic -> openai -> gemini`).
  - Provider-pinned aliases: `tomato-openai`, `tomato-anthropic`, `tomato-gemini`.
  - Any other model name (e.g., `auto`) delegates to the team's `TeamPolicy.strategy`.
  - `X-Strict-Model: true` restricts the chain to the single top candidate; `X-Tomato-Cache-Bypass: true` skips semantic cache lookup.
- **Streaming PII protection**: `Gateway._generate` holds back `HOLD = 48` characters while streaming so phone numbers, emails, PANs, or Aadhaar numbers split across chunk boundaries are still masked before reaching the client.
- **JSON repair**: For non-OpenAI providers, `schema_note()` injects a JSON instruction; `Gateway._generate` validates the assembled output against JSON / JSON Schema (`check_json`) and performs up to one repair turn on invalid output before returning `422 schema_validation_failed`.
- **Budgets & pricing** ([app/gateway/budgets.py](app/gateway/budgets.py)):
  - Stored internally as integer micro-USD (`1e-6 USD`) and converted to INR at the `USD_INR` rate at API/UI boundaries.
  - Before calling a provider, worst-case cost (`max_tokens`) and tokens are atomically reserved in Redis; once finished, `Budget.settle` adjusts the difference to actual usage.
  - If a Redis budget key is evicted or lost, `Budget._seed` rebuilds it from `request_records` under a per-key `asyncio.Lock`.
  - Budgeted teams fail closed (`503 budget_unavailable`) if Redis cannot be reached; teams without budget limits continue unaffected.
- **Semantic cache** ([app/gateway/cache.py](app/gateway/cache.py)):
  - Scoped by `team_id`, conversation context (`messages[:-1]`, model, temperature, max_tokens, topics, route chain), and extracted digit sequences (`re.findall(r"\d+", text)`) so `"refund ORD-1001"` never hits `"refund ORD-1002"`.
  - Never caches requests with tools, `response_format`, PII redactions, chaos flags, or non-`stop` finishes. Fails open if Redis errors.
- **Shadow traffic**: When `TeamPolicy.shadow_alias` and `shadow_percent` are set (and tools are not used), `Gateway._shadow` runs the candidate model asynchronously in the background, computes embedding cosine similarity against the primary answer, and writes metrics to `shadow_results` without blocking the caller.

---

## 4. Database & Redis Data Model

### PostgreSQL Tables ([app/db/models.py](app/db/models.py))

| Table | Purpose | Key Constraints / Notes |
|---|---|---|
| `teams` | Product teams | Unique `name`, `active` flag |
| `api_keys` | Team API keys | Unique 64-char SHA-256 `key_hash`, `role` (`inference` \| `admin`), `revoked`, `rpm` |
| `team_policies` | Per-team routing, limits, safety, cache & shadow config | `team_id` is `PRIMARY KEY` (enforces strictly one policy per team) |
| `model_prices` | Versioned per-million-token USD prices | Resolved by `(provider, model)` with latest `effective_from <= now()` |
| `budget_events` | Budget warning/rejection audit log | Records `warning` (`warn_ratio`) and `rejected` events |
| `prompts` | Named prompt templates per team | Unique `(team_id, key)`, optional `description` |
| `prompt_versions` | Prompt template text & notes | Unique `(prompt_id, version)`, `published` boolean |
| `prompt_aliases` | Live pointer per prompt (`development`, `staging`, `production`) | Composite PK `(prompt_id, alias)` pointing to `version` |
| `prompt_audit_events` | Prompt lifecycle audit trail | Records `create`, `edit`, `publish`, `rollback`, `actor`, timestamp |
| `eval_datasets` | Evaluation question suites | Stores JSON `examples` (`id`, `input`, `variables`, `contains`/`equals`) |
| `eval_runs` | Evaluation jobs & results | `status` (`queued` \| `running` \| `done` \| `failed`), `config`, `summary`, `results` |
| `request_records` | Safe request traces & telemetry | Unique `request_id`; stores status, tokens, micro-USD cost, spans, **never prompt/response text** |
| `shadow_results` | Shadow comparison metrics | Stores primary/candidate latency, cost, and similarity JSON; never text |

### Redis Keys & Streams

| Key Pattern | Type | Purpose |
|---|---|---|
| `rpm:{key_id}:{minute}` | String (TTL 90s) | Fixed 1-minute per-key request counter |
| `bud:{team_id}:{YYYY-MM-DD}` / `{YYYY-MM}` | String (TTL 40d) | Daily and monthly team spend in micro-USD |
| `tok:{team_id}:{YYYY-MM}` | String (TTL 40d) | Monthly team token counter |
| `sem:{team_id}:{sha256}` | List (max 100, policy TTL) | Semantic cache entries (`v` embedding + response payload) |
| `breakers` | Hash | Shared per-provider breaker states (`closed`/`open`/`half_open`) for dashboard chips |
| `traces` | Stream (`maxlen ~100k`) | At-least-once trace queue consumed by consumer group `writers` |
| `eval-jobs` | List | FIFO queue of `EvalRun.id` values consumed by `eval-worker` |

---

## 5. Control Plane API & Dashboard UI

### Authentication & Isolation ([app/api/deps.py](app/api/deps.py))
- **Platform Admin**: Authenticates with `ADMIN_TOKEN` via constant-time `hmac.compare_digest` (`Principal(team_id=None, role="platform")`). Required for teams, keys, policies, prices, `/admin/overview`, and `/metrics`.
- **Team Admin**: Authenticates with a team key where `role="admin"`. Enforced via `Principal.require(team_id)` and `owned()` so team admins can only read/manage their own prompts, eval datasets/runs, budgets, usage, shadow reports, and request traces.
- **Inference Key**: Authenticates `/v1/chat/completions` only; rejected (`403`) on `/admin/*`.

### Admin Dashboard Tabs ([app/static/app.js](app/static/app.js) & [app/api/admin.py](app/api/admin.py))
- **Overview**: 24-hour KPI cards (Requests, Spend, Latency p50/p95, Error rate, Cache hit rate, Tokens/Fallbacks), 24-hour hourly OK/Error traffic chart, Spend by team bars, Provider breakdown table, Request outcome bars, Platform inventory summary, Quick actions, and Latest requests preview.
- **Requests**: Server-paginated (`GET /admin/requests`) explorer with filters (`q`, `team_id`, `status`, `provider`, `cache`, `fallback`, `model`, `since`, `until`), dynamic filter options, and step-by-step span trace viewer (`GET /admin/requests/{id}/trace`).
- **Teams and keys**: Create teams, generate one-time-visible `tmt_...` API keys with optional RPM limits, and revoke keys.
- **Policies**: View existing policies, enforce one policy per team, edit or delete policies (`GET`/`PUT`/`DELETE /admin/teams/{id}/policy`), configure model pricing, and view budget/usage/shadow reports.
- **Prompts**: Create, edit description, edit versions inline, add versions, publish/rollback aliases, or delete prompts (blocked with `409` while referenced by an active eval run).
- **Evals**: Visual question-by-question dataset builder (`contains` or `equals`), edit/delete datasets (`GET`/`PUT`/`DELETE /admin/evaluations/datasets/{id}`), multi-prompt & multi-version eval runner (`prompts: [{prompt_key, versions}]`), and per-prompt/version/model summary table.
- **Playground**: Sends test chat requests through `control`'s `/v1/chat/completions` proxy to `gateway`.

---

## 6. Security & Observability Guarantees

- **Secret & PII hygiene**:
  - `Settings` (`app/core/config.py`) wraps DB/Redis URLs, `ADMIN_TOKEN`, and provider keys in `SecretStr` with `hide_input_in_errors=True`.
  - API keys are stored only as SHA-256 hashes; raw keys are returned once at creation.
  - Structured JSON logs (`app/core/logging.py`) and `request_records` never record prompts, model outputs, or PII.
  - Request middleware generates server-side UUID `X-Request-ID` headers, enforces `max_body_bytes` (`413`), and strips submitted values from `400` validation errors.
  - The dashboard HTML is served with `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'`, and the UI inserts all dynamic values using `textContent` / DOM properties rather than `innerHTML`.
  - Containers run as non-root `USER app` ([Dockerfile](Dockerfile)).
- **Metrics & tracing**: `app/gateway/telemetry.py` exports Prometheus counters, histograms, and gauges at `GET /metrics` (`tomato_requests_total`, `tomato_request_seconds`, `tomato_provider_failures_total`, `tomato_fallbacks_total`, `tomato_budget_rejections_total`, `tomato_tokens_total`, `tomato_cost_micro_usd_total`, `tomato_circuit_open`) and emits OpenTelemetry span events when an SDK/exporter is configured.

---

## 7. Known Operational Notes & Limitations

- **Per-process state**: Circuit breakers, provider latency averages, and the 5-second auth/policy/price cache live in-process per gateway instance (updates to policies or revocations take up to `AUTH_CACHE_TTL` seconds to propagate).
- **In-memory control proxy**: On `control`, the Playground proxy (`app/api/routes.py`) sets `X-Request-ID` in `request_context` middleware, so Playground-displayed IDs reflect the `control` request rather than the forwarded `gateway` trace ID.
- **Rate limiting window**: Fixed 1-minute Redis window (`rpm:{key_id}:{minute}`), so bursts across a minute boundary can temporarily reach up to 2x the RPM setting.
- **Guardrails & scoring**: PII and topic checks use regex/phrase matching rather than an LLM classifier; eval scoring uses `contains` / `equals` string matching.
- **Eval hooks**: `ENABLE_EVAL_HOOKS=true` mounts unauthenticated `/api/eval/team`, `/api/eval/providers`, and `X-Tomato-Chaos` testing hooks — keep `false` outside test/grading environments.
- **Refund agent DB**: [app/agents/refund_agent.py](app/agents/refund_agent.py) uses a mock in-memory SQLite database intended for demos and tests.
