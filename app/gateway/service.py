# Main gateway orchestration pipeline for handling chat completion requests.
# Coordinates prompt resolution, input/output PII & topic guardrails, semantic cache
# lookups, budget reservation/settlement, provider routing & JSON schema repair,
# optional shadow testing, Prometheus metrics, and async trace publishing.
import asyncio
import json
import logging
import random
import re
import time

import jsonschema
from sqlalchemy import select

from app.core.errors import GatewayError, ProviderError
from app.db.models import (BudgetEvent, ModelPrice, Prompt, PromptAlias, PromptVersion, RequestRecord,
                           ShadowResult, TeamPolicy, now)
from app.gateway import budgets, cache, telemetry as tm
from app.gateway.guardrails import blocked, redact
from app.gateway.schemas import ChatRequest, PromptRef

log = logging.getLogger("tomato")
HOLD = 48  # characters held back while streaming so PII split across chunks is still caught
STREAM_KEY = "traces"


# Look up a published prompt version for the team and fill {{variable}} placeholders.
async def resolve_prompt(db, team_id: int, ref: PromptRef) -> tuple[str, str]:
    prompt = await db.scalar(select(Prompt).where(Prompt.team_id == team_id, Prompt.key == ref.key))
    version = ref.version
    if prompt and version is None:
        pointer = await db.get(PromptAlias, (prompt.id, ref.alias))
        version = pointer.version if pointer else None
    row = None
    if prompt and version is not None:
        row = await db.scalar(select(PromptVersion).where(
            PromptVersion.prompt_id == prompt.id, PromptVersion.version == version, PromptVersion.published))
    if not row:
        raise GatewayError(404, "prompt_not_found", "No published prompt version found")

    # Substitute a single {{var}} placeholder or raise 400 if the variable is missing.
    def fill(match: re.Match) -> str:
        if match[1] not in ref.variables:
            raise GatewayError(400, "missing_variable", f"Missing prompt variable: {match[1]}")
        return ref.variables[match[1]]

    return (re.sub(r"\{\{\s*(\w+)\s*\}\}", fill, row.content),
            f"{ref.key}:v{version}:{'pinned' if ref.version else ref.alias}")


# Validate that text is valid JSON (and matches JSON Schema if provided), returning an error string or None.
def check_json(text: str, fmt: dict) -> str | None:
    """Returns a short error description, or None if valid."""
    try:
        value = json.loads(text)
        schema = (fmt.get("json_schema") or {}).get("schema")
        if schema:
            jsonschema.validate(value, schema)
        elif not isinstance(value, dict):
            return "not a JSON object"
    except ValueError:
        return "not valid JSON"
    except jsonschema.ValidationError as e:
        return f"failed rule '{e.validator}' at {list(e.absolute_path)}"
    return None


class Gateway:
    # Initialize the gateway with settings, DB sessions, Redis, router, embedder, and caches.
    def __init__(self, settings, sessions, redis, router, embedder):
        self.s, self.sessions, self.redis, self.router, self.embedder = settings, sessions, redis, router, embedder
        self.budget = budgets.Budget(redis, sessions)
        self.tasks: set[asyncio.Task] = set()
        self._cache: dict = {}
        self._inflight: dict = {}

    # Launch a background asyncio task and track it for graceful shutdown.
    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    # Return a short-lived cached value, coalescing concurrent cache misses into one loader call.
    async def cached(self, key, loader):
        """Short-lived cache; concurrent misses share one load instead of each hitting the database."""
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        if key not in self._inflight:
            # Run the loader once and store its result with a short TTL.
            async def load():
                try:
                    value = await loader()
                    self._cache[key] = (time.monotonic() + self.s.auth_cache_ttl, value)
                    return value
                finally:
                    self._inflight.pop(key, None)
            self._inflight[key] = asyncio.ensure_future(load())
        return await asyncio.shield(self._inflight[key])

    # Load and cache a team's routing, budget, safety, and shadow policy (or defaults).
    async def policy(self, team_id: int) -> TeamPolicy:
        # Query TeamPolicy from PostgreSQL when not cached.
        async def load():
            async with self.sessions() as db:
                return await db.get(TeamPolicy, team_id) or TeamPolicy(
                    team_id=team_id, strategy="quality", blocked_topics=[], action="block",
                    warn_ratio=0.8, shadow_percent=0)
        return await self.cached(("policy", team_id), load)

    # Load and cache the effective model pricing table from PostgreSQL.
    async def prices(self) -> dict:
        # Query active ModelPrice rows ordered by effective date.
        async def load():
            async with self.sessions() as db:
                rows = await db.scalars(select(ModelPrice).where(ModelPrice.effective_from <= now())
                                        .order_by(ModelPrice.effective_from, ModelPrice.id))
                return {(p.provider, p.model): (p.input_usd_per_mtok, p.output_usd_per_mtok) for p in rows}
        return await self.cached("prices", load)

    # ---- traces: queued, so a slow database never delays a request
    # Write a request trace either to the Redis stream (async) or directly to PostgreSQL (inline).
    async def publish(self, rec: dict) -> None:
        try:
            if self.s.trace_mode == "queue":
                await self.redis.xadd(STREAM_KEY, {"r": json.dumps(rec)}, maxlen=100_000, approximate=True)
            else:
                await save_trace(self.sessions, rec)
        except Exception as e:
            log.error("trace_failed", extra={"safe": {"request_id": rec["request_id"], "error_type": type(e).__name__}})

    # Settle budget counters, record telemetry metrics, and queue/save the request trace.
    async def finish(self, rec: dict, started: float, charges, tokens: int) -> None:
        if charges:
            try:
                await self.budget.settle(charges, rec["cost_micro_usd"], tokens)
            except Exception:
                log.error("settle_failed", extra={"safe": {"request_id": rec["request_id"]}})
        rec["duration_ms"] = int((time.monotonic() - started) * 1000)
        for span in rec["spans"]:
            tm.trace.get_current_span().add_event(span["name"], {k: v for k, v in span.items() if k != "name"})
            if span["name"] == "provider_call" and span["outcome"] != "ok":
                tm.FAILURES.labels(span["provider"], span["outcome"]).inc()
        tm.REQUESTS.labels(rec["status"], rec["cache"]).inc()
        tm.LATENCY.observe(rec["duration_ms"] / 1000)
        tm.TOKENS.labels("input").inc(rec["input_tokens"])
        tm.TOKENS.labels("output").inc(rec["output_tokens"])
        tm.COST.inc(rec["cost_micro_usd"])
        for name, breaker in self.router.breakers.items():
            tm.BREAKER_OPEN.labels(name).set(breaker.state != "closed")
        if self.s.trace_mode == "queue":
            self.spawn(self.publish(rec))
            self.spawn(self.share_breakers())
        else:
            await self.publish(rec)

    # Publish current circuit breaker states into Redis so the control dashboard can show provider health.
    async def share_breakers(self) -> None:
        try:  # lets the control service show provider health
            await self.redis.hset("breakers", mapping={n: b.state for n, b in self.router.breakers.items()})
        except Exception:
            pass

    # ---- request lifecycle
    # Execute a chat request end-to-end and return (response_headers, event_stream).
    async def chat(self, team_id: int, req: ChatRequest, request_id: str, *, bypass=False, strict=False, chaos=None):
        """Returns (headers, events). Failures before the first event raise GatewayError."""
        started = time.monotonic()
        rec = dict(request_id=request_id, team_id=team_id, status="ok", alias=req.model, provider=None, model=None,
                   prompt_ref=None, cache="off", input_tokens=0, output_tokens=0, cost_micro_usd=0,
                   estimated=False, overhead_ms=0, fallback=False, spans=[{"name": "auth", "outcome": "ok"}])
        state = {"charges": None, "tokens": 0}
        try:
            events = await self._prepare(team_id, req, rec, state, bypass, strict, chaos)
            first = await anext(events)
        except BaseException as e:
            rec["status"] = e.code if isinstance(e, GatewayError) else "internal_error"
            await asyncio.shield(self.spawn(self.finish(rec, started, state["charges"], state["tokens"])))
            raise
        external = sum(s.get("ms", 0) for s in rec["spans"])
        rec["overhead_ms"] = max(0, round((time.monotonic() - started) * 1000 - external))
        headers = {"X-Tomato-Cache": rec["cache"], "X-Tomato-Provider": rec["provider"] or "",
                   "X-Tomato-Overhead-Ms": str(rec["overhead_ms"])}
        if rec["prompt_ref"]:
            headers["X-Tomato-Prompt"] = rec["prompt_ref"]

        # Wrap the prepared event iterator so we always record final status and publish traces on exit.
        async def stream():
            done = False
            try:
                yield first
                done = first[0] == "done"
                async for event in events:
                    done = done or event[0] == "done"
                    yield event
            except GatewayError as e:
                rec["status"] = e.code
                raise
            except BaseException:
                rec["status"] = "stream_interrupted"
                raise
            finally:
                if not done and rec["status"] == "ok":
                    rec["status"] = "client_disconnected"
                await events.aclose()
                await asyncio.shield(self.spawn(self.finish(rec, started, state["charges"], state["tokens"])))

        return headers, stream()

    # Run prompt lookup, input guardrails, cache check, and budget reservation before calling a provider.
    async def _prepare(self, team_id, req, rec, state, bypass, strict, chaos):
        policy = await self.policy(team_id)
        messages = []
        for m in req.messages:
            d = m.model_dump(exclude_none=True)
            if isinstance(d.get("content"), list):
                if any(p.get("type") != "text" for p in d["content"]):
                    raise GatewayError(400, "invalid_request", "Only text content is supported")
                d["content"] = "".join(p.get("text", "") for p in d["content"])
            d["content"] = d.get("content") or ""
            d["role"] = "system" if d["role"] == "developer" else d["role"]
            messages.append(d)
        if req.prompt:
            async with self.sessions() as db:
                content, rec["prompt_ref"] = await resolve_prompt(db, team_id, req.prompt)
            messages.insert(0, {"role": "system", "content": content})
            rec["spans"].append({"name": "prompt_resolution", "ref": rec["prompt_ref"]})

        topics = self.s.blocked_phrases + (policy.blocked_topics or [])
        hits = 0
        for m in messages:
            if m["role"] == "user" and blocked(m["content"], topics):
                raise GatewayError(400, "content_blocked", "This topic is blocked by your team's policy")
            m["content"], n = redact(m["content"], self.s.phone_pattern)
            hits += n
            for call in m.get("tool_calls") or []:
                call["function"]["arguments"], n = redact(call["function"]["arguments"], self.s.phone_pattern)
                hits += n
        rec["spans"].append({"name": "input_guardrails", "redactions": hits})
        if hits and self.s.pii_policy == "block":
            raise GatewayError(400, "pii_blocked", "Request contains personal data")

        prices = await self.prices()
        default = (self.s.default_input_usd_per_mtok, self.s.default_output_usd_per_mtok)
        price = lambda provider, model: prices.get((provider, model), default)
        chain = self.router.chain(req.model, policy.strategy, price)
        if strict:
            chain = chain[:1]
        call = {"messages": messages, "temperature": req.temperature, "tools": req.tools,
                "tool_choice": req.tool_choice, "response_format": req.response_format,
                "max_tokens": req.max_completion_tokens or req.max_tokens or self.s.default_max_tokens}

        # semantic cache
        key = vector = None
        ttl = self.s.cache_ttl if policy.cache_ttl is None else policy.cache_ttl
        plain = not (req.tools or req.response_format or any(m["role"] == "tool" for m in messages))
        if ttl > 0 and plain and not (hits or bypass or chaos) and messages[-1]["role"] == "user":
            try:
                start = time.monotonic()
                vector = await self.embedder.embed(messages[-1]["content"])
                rec["spans"].append({"name": "embedding", "ms": round((time.monotonic() - start) * 1000, 1)})
                context = [messages[:-1], req.model, call["temperature"], call["max_tokens"], topics, chain]
                key = cache.scope(team_id, context, messages[-1]["content"])
                threshold = self.s.cache_threshold if policy.cache_threshold is None else policy.cache_threshold
                entry = await cache.lookup(self.redis, key, vector, threshold)
                rec["cache"] = "hit" if entry else "miss"
                if entry:
                    rec.update(provider=entry["provider"], model=entry["model"])
                    return self._replay(entry["text"], [], entry["finish"], 0, 0)
            except Exception as e:  # cache problems never stop inference
                key = None
                rec["spans"].append({"name": "cache_error", "error": type(e).__name__})

        # budgets
        size = len(json.dumps([messages, req.tools])) // 3 + 10
        limited = any(v is not None for v in (policy.daily_micro_usd, policy.monthly_micro_usd, policy.monthly_tokens))
        charges = warned = None
        if limited:
            for attempt in (1, 2):
                top = max(price(*c)[0] * size + price(*c)[1] * call["max_tokens"] for c in chain)
                try:
                    charges, warned = await self.budget.reserve(team_id, policy, int(top) + 1,
                                                                size + call["max_tokens"])
                except Exception:
                    raise GatewayError(503, "budget_unavailable", "Budget check unavailable") from None
                if charges is not None or attempt == 2 or policy.action != "downgrade" or not policy.cheaper_alias:
                    break
                chain, key = self.router.chain(policy.cheaper_alias, policy.strategy, price), None
                rec["spans"].append({"name": "budget_downgrade", "alias": policy.cheaper_alias})
            if charges is None or warned:
                self.spawn(self._budget_event(team_id, rec["request_id"], "rejected" if charges is None else "warning"))
            if charges is None:
                tm.BUDGET_REJECTS.inc()
                raise GatewayError(429, "budget_exceeded", "Team budget exceeded")
            state["charges"] = charges
        return self._generate(team_id, policy, req, call, chain, price, rec, state, topics, size, chaos, key, vector, ttl)

    # Persist a budget warning or rejection audit record in PostgreSQL.
    async def _budget_event(self, team_id, request_id, kind):
        async with self.sessions() as db:
            db.add(BudgetEvent(team_id=team_id, request_id=request_id, kind=kind))
            await db.commit()

    # Replay a cached answer as stream events without contacting an upstream LLM provider.
    async def _replay(self, text, tool_events, finish, tokens_in, tokens_out):
        for i in range(0, len(text), 64):
            yield "text", text[i:i + 64]
        for event in tool_events:
            yield event
        yield "done", finish, tokens_in, tokens_out

    # Stream one provider call and accumulate token usage, cost, and fallback status onto the trace.
    async def _call(self, chain, call, price, rec, state, size, chaos):
        """One provider answer as events, with usage and cost added to the record."""
        name, model, event, rest = await self.router.open(chain, call, rec["spans"], chaos)
        rec.update(provider=name, model=model)
        if name != chain[0][0]:
            rec["fallback"] = True
            tm.FALLBACKS.inc()
        produced, usage = 0, None
        try:
            while True:
                if event[0] == "done":
                    usage = event
                    break
                produced += len(event[-1]) if event[0] == "text" else len(event[4])
                yield event
                try:
                    event = await asyncio.wait_for(anext(rest), self.s.provider_timeout)
                except (asyncio.TimeoutError, ProviderError, StopAsyncIteration):
                    raise GatewayError(502, "stream_failed", "The provider stopped mid-response") from None
        finally:  # charge for partial output too
            tokens_in = usage[2] if usage and usage[2] is not None else size
            tokens_out = usage[3] if usage and usage[3] is not None else produced // 4 + 1
            rec["estimated"] |= not usage or usage[2] is None or (name, model) not in await self.prices()
            rec["input_tokens"] += tokens_in
            rec["output_tokens"] += tokens_out
            rec["cost_micro_usd"] += int(price(name, model)[0] * tokens_in + price(name, model)[1] * tokens_out + 0.5)
            state["tokens"] = rec["input_tokens"] + rec["output_tokens"]
            await rest.aclose()
        yield "done", usage[1], rec["input_tokens"], rec["output_tokens"]

    # Stream provider output through PII/topic guardrails, repair invalid JSON once, cache, and trigger shadow traffic.
    async def _generate(self, team_id, policy, req, call, chain, price, rec, state, topics, size, chaos, key, vector, ttl):
        validate = req.response_format and req.response_format.get("type") != "text"
        began = time.monotonic()
        full, buffer, redactions, tools, done = "", "", 0, [], None

        # Redact PII and enforce blocked-topic rules on a piece of generated output text.
        def clean(text):
            nonlocal redactions
            out, n = redact(text, self.s.phone_pattern)
            redactions += n
            if blocked(out, topics):
                raise GatewayError(502, "output_blocked", "Response blocked by policy")
            return out

        for attempt in (1, 2):
            text, tools = "", []
            async for event in self._call(chain, call, price, rec, state, size, chaos):
                if event[0] == "text":
                    text += event[1]
                    if not validate:
                        buffer = clean(buffer + event[1])
                        if len(buffer) > HOLD:
                            out, buffer = buffer[:-HOLD], buffer[-HOLD:]
                            full += out
                            yield "text", out
                elif event[0] == "tool":
                    tools.append(event)
                    if not validate:
                        yield event
                else:
                    done = event
            if not validate or tools:
                break
            problem = check_json(text, req.response_format)
            rec["spans"].append({"name": "schema_check", "attempt": attempt, "valid": not problem})
            if not problem:
                buffer = clean(text)
                break
            if attempt == 2:
                raise GatewayError(422, "schema_validation_failed", "The model did not return valid JSON")
            safe, _ = redact(text, self.s.phone_pattern)
            call = {**call, "messages": call["messages"] + [
                {"role": "assistant", "content": safe},
                {"role": "user", "content": f"That reply was {problem}. Reply again with only corrected JSON."}]}
        if buffer:
            full += buffer
            yield "text", buffer
        if validate:
            for event in tools:
                yield event
        rec["spans"].append({"name": "output_guardrails", "redactions": redactions})
        if key and not redactions and not tools and done[1] == "stop":
            try:
                await cache.store(self.redis, key, vector, {"text": full, "finish": done[1],
                                  "provider": rec["provider"], "model": rec["model"]}, ttl)
            except Exception:
                rec["spans"].append({"name": "cache_error"})
        if (policy.shadow_alias and not req.tools and len(self.tasks) < 100
                and random.random() * 100 < policy.shadow_percent):
            primary = {"provider": rec["provider"], "model": rec["model"], "cost_micro_usd": rec["cost_micro_usd"],
                       "ms": round((time.monotonic() - began) * 1000)}
            self.spawn(self._shadow(team_id, rec["request_id"], policy.shadow_alias, call, price, primary, full))
        yield done

    # Run a background shadow request against a candidate model and store latency, cost, and similarity.
    async def _shadow(self, team_id, request_id, alias, call, price, primary, answer):
        """Candidate model on the same input. The caller never sees or waits for it."""
        started = time.monotonic()
        rec = {"spans": [], "input_tokens": 0, "output_tokens": 0, "cost_micro_usd": 0, "estimated": False,
               "fallback": False}
        text, error = "", None
        try:
            chain = self.router.chain(alias, "quality", price)[:1]
            async for event in self._call(chain, call, price, rec, {}, 0, None):
                if event[0] == "text":
                    text += event[1]
        except Exception as e:
            error = type(e).__name__
        data = {"primary": primary, "error": error,
                "candidate": {"provider": rec.get("provider"), "model": rec.get("model"),
                              "cost_micro_usd": rec["cost_micro_usd"],
                              "ms": round((time.monotonic() - started) * 1000)}}
        if not error:
            a, b = await self.embedder.embed(answer or "-"), await self.embedder.embed(text or "-")
            data["similarity"] = round(sum(x * y for x, y in zip(a, b)), 3)
        async with self.sessions() as db:
            db.add(ShadowResult(team_id=team_id, request_id=request_id, data=data))
            await db.commit()


# Persist one completed request trace dictionary into the request_records table.
async def save_trace(sessions, rec: dict) -> None:
    async with sessions() as db:
        db.add(RequestRecord(**rec))
        await db.commit()
