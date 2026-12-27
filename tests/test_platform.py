# End-to-end platform test suite covering M1-M8 and G1-G3 features.
# Exercises auth/revocation, SSE streaming, tool calls, fallback/circuit breakers,
# INR budgets, semantic cache, PII/topic guardrails, prompt registry, evals,
# async traces, shadow traffic, refund agent rules, provider adapters, and admin UI APIs.

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from openai import OpenAI

from app.agents.refund_agent import RefundAgent, new_db
from app.core.errors import ProviderError
from app.gateway.guardrails import redact
from app.gateway.routing import Breaker
from app.providers.adapters import AnthropicProvider, GeminiProvider, OpenAIProvider
from app.workers import drain_traces, run_eval

PHONE = "+91 98765 43210"
TOOLS = [{"type": "function", "function": {"name": "get_order", "parameters": {"type": "object"}}}]


# Send a streaming chat completion request and return (response, non_empty_sse_lines).
def sse_lines(env, auth, **body):
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hello there"}], **body}
    with env.c.stream("POST", "/v1/chat/completions", json=body, headers=auth) as r:
        return r, [l for l in r.iter_lines() if l]


# ---- M1 gateway
# Verify eval hooks, auth rejection, field validation redaction, and max body size limits.
def test_hooks_contract_and_auth(env):
    key = env.c.post("/api/eval/team").json()["api_key"]
    assert env.c.post("/api/eval/team", json={"rpm": 5, "budget_inr": 50, "blocked_topics": ["x"]}).status_code == 200
    assert env.c.get("/api/eval/providers").json() == {"providers": ["anthropic", "gemini", "openai"]}
    auth = {"Authorization": f"Bearer {key}"}
    r = env.chat(auth, model="auto")
    assert r.status_code == 200 and r.json()["object"] == "chat.completion"
    assert env.chat({"Authorization": "Bearer nope"}).status_code == 401
    bad = env.chat(auth, secret_field=PHONE)
    assert bad.status_code == 400 and PHONE not in bad.text
    assert env.chat(auth, content="x" * 300_000).status_code == 413


# Verify revoked API keys are immediately rejected with 401.
def test_revocation(env):
    tid, auth, key = env.team("a")
    env.admin("post", f"/admin/teams/{tid}/keys/{key['id']}/revoke")
    assert env.chat(auth).status_code == 401


# Verify SSE streaming output chunks and that provider token usage matches the trace.
def test_streaming_sse_and_usage_matches_provider(env):
    _, auth, _ = env.team("a")
    r, lines = sse_lines(env, auth, stream_options={"include_usage": True})
    assert r.headers["content-type"].startswith("text/event-stream") and lines[-1] == "data: [DONE]"
    chunks = [json.loads(l[6:]) for l in lines[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])
    assert text.startswith("Mock reply") and chunks[-1]["usage"]["total_tokens"] > 0
    t = env.trace(r)
    assert (t["input_tokens"], t["output_tokens"]) == (chunks[-1]["usage"]["prompt_tokens"],
                                                       chunks[-1]["usage"]["completion_tokens"])


# Verify tool calls work in both non-streaming and streaming responses.
def test_tool_calls_stream_and_not(env):
    _, auth, _ = env.team("a")
    r = env.chat(auth, "refund ORD-1001", tools=TOOLS)
    call = r.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_order" and json.loads(call["function"]["arguments"]) == {"order_id": "ORD-1001"}
    assert r.json()["choices"][0]["finish_reason"] == "tool_calls"
    _, lines = sse_lines(env, auth, messages=[{"role": "user", "content": "refund ORD-1001"}], tools=TOOLS)
    deltas = [json.loads(l[6:])["choices"][0] for l in lines[:-1]]
    assert any(d["delta"].get("tool_calls") for d in deltas) and deltas[-1]["finish_reason"] == "tool_calls"


# ---- M2 routing and resilience
# Verify X-Tomato-Chaos forces failover to another healthy provider.
@pytest.mark.parametrize("name", ["openai", "anthropic", "gemini"])
def test_chaos_header_still_succeeds(env, name):
    _, auth, _ = env.team("a")
    r = env.chat(auth, f"q {name}", headers={"X-Tomato-Chaos": f"fail-provider={name}"}, stream=False)
    assert r.status_code == 200
    t = env.trace(r)
    assert t["provider"] != name and t["fallback"] in (True, False)


# Verify streaming chaos fallback, real provider outage retries, and 502 when all fail.
def test_chaos_stream_and_real_outage_and_policy_routing(env):
    _, auth, _ = env.team("a")
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    with env.c.stream("POST", "/v1/chat/completions", json=body,
                      headers={**auth, "X-Tomato-Chaos": "fail-provider=anthropic"}) as r:
        assert r.status_code == 200 and r.headers["x-tomato-provider"] != "anthropic"
        assert list(r.iter_lines())[-2] != ""
    env.provider("anthropic").down = True
    r = env.chat(auth, "outage")
    assert r.status_code == 200 and env.trace(r)["fallback"] and env.provider("anthropic").calls == 2
    for n in ("openai", "gemini"):
        env.provider(n).down = True
    assert env.chat(auth, "total").json()["error"]["code"] == "all_providers_failed"


# Verify cheapest, quality, fastest, and explicit model alias routing strategies.
def test_route_strategies(env):
    tid, auth, _ = env.team("a")
    env.admin("post", "/admin/prices", json={"provider": "gemini", "model": "mock-gemini",
              "input_usd_per_mtok": 0.1, "output_usd_per_mtok": 0.1})
    env.policy(tid, strategy="cheapest")
    assert env.trace(env.chat(auth, "one"))["provider"] == "gemini"
    env.policy(tid, strategy="quality")
    assert env.trace(env.chat(auth, "two"))["provider"] == "anthropic"
    env.provider("openai").latency = 0
    env.app.state.router.latency.update(anthropic=2.0, openai=0.1, gemini=1.0)
    env.policy(tid, strategy="fastest")
    assert env.trace(env.chat(auth, "three"))["provider"] == "openai"
    assert env.trace(env.chat(auth, "four", model="tomato-gemini"))["provider"] == "gemini"


# Verify non-retryable 400 errors, request deadlines (504), and Breaker state transitions.
def test_permanent_error_not_retried_deadline_and_breaker(env):
    _, auth, _ = env.team("a")
    calls = []

    # Stub stream that immediately raises a non-retryable 400 provider error.
    async def reject(model, req):
        calls.append(1)
        raise ProviderError("bad_request", False)
        yield

    env.provider("anthropic").stream = reject
    assert env.chat(auth).status_code == 400 and len(calls) == 1

    # Stub stream that sleeps past the request deadline to trigger a 504 timeout.
    async def slow(model, req):
        await asyncio.sleep(5)
        yield

    for n in ("openai", "anthropic", "gemini"):
        env.provider(n).stream = slow
    env.app.state.router.s.request_deadline = 0.3
    assert env.chat(auth, "slow").status_code == 504
    t = [0.0]
    b = Breaker(2, 10, clock=lambda: t[0])
    b.record(False); b.record(False)
    assert b.state == "open" and not b.allow()
    t[0] = 11
    assert b.allow() and not b.allow()
    b.record(True)
    assert b.state == "closed"


# ---- M3 budgets and rate limits
# Verify per-key RPM rate limits return 429 with Retry-After headers.
def test_rpm_limit_with_retry_after(env):
    key = env.c.post("/api/eval/team", json={"rpm": 2}).json()["api_key"]
    auth = {"Authorization": f"Bearer {key}"}
    codes = [env.chat(auth, f"q{i}") for i in range(4)]
    assert [r.status_code for r in codes] == [200, 200, 429, 429]
    assert codes[2].json()["error"]["code"] == "rate_limit_exceeded" and int(codes[2].headers["retry-after"]) > 0


# Verify INR/token budget enforcement, reservation, and usage settlement accuracy.
def test_inr_budget_tokens_and_accounting(env):
    tid, auth, _ = env.team("a")
    env.policy(tid, monthly_inr=0.2)
    blocked = env.chat(auth)  # reserving a full default reply costs about Rs 0.26
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "budget_exceeded"
    env.policy(tid, monthly_inr=5, monthly_tokens=50_000)
    r = env.chat(auth, "count me", max_tokens=200)
    t = env.trace(r)
    usage = r.json()["usage"]
    budget = env.admin("get", f"/admin/teams/{tid}/budget")
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (t["input_tokens"], t["output_tokens"])
    assert budget["tokens_month"] == usage["total_tokens"] and 0 < budget["spent_month_inr"] < 0.01
    env.policy(tid, monthly_tokens=100)
    assert env.chat(auth, "more").status_code == 429


# Verify concurrent budget reservations do not overspend and downgrade routing works.
def test_budget_concurrency_and_downgrade(env):
    tid, auth, _ = env.team("a")
    env.policy(tid, monthly_inr=0.6)  # two full-size reservations fit
    for n in ("openai", "anthropic", "gemini"):
        env.provider(n).latency = 0.3
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda i: env.chat(auth, f"q{i}").status_code, range(6)))
    assert codes.count(200) == 2 and codes.count(429) == 4
    env.admin("post", "/admin/prices", json={"provider": "gemini", "model": "mock-gemini",
              "input_usd_per_mtok": 0, "output_usd_per_mtok": 0})
    tid, auth, _ = env.team("b")
    env.policy(tid, monthly_inr=0.0001, action="downgrade", cheaper_alias="tomato-gemini")
    r = env.chat(auth, "cheap please")
    assert r.status_code == 200 and env.trace(r)["provider"] == "gemini"


# ---- M4 semantic cache
# Verify semantic cache hits/misses, team isolation, number safety, TTL, and Redis fail-open.
def test_semantic_cache(env):
    a_id, a, _ = env.team("a")
    _, b, _ = env.team("b")
    cache = lambda r: r.headers["x-tomato-cache"]
    assert cache(env.chat(a, "Where is my refund?")) == "miss"
    assert cache(env.chat(a, "where is my REFUND")) == "hit"
    assert cache(env.chat(b, "Where is my refund?")) == "miss"  # isolated per team
    assert cache(env.chat(a, "refund order 1001")) == "miss"
    assert cache(env.chat(a, "refund order 1002")) == "miss"  # numbers must match
    assert cache(env.chat(a, "refund order 1001")) == "hit"
    assert cache(env.chat(a, "something else entirely")) == "miss"
    env.policy(a_id, cache_threshold=1.0, cache_ttl=1)
    env.chat(a, "ttl check")
    assert cache(env.chat(a, "ttl check")) == "hit"
    time.sleep(1.2)
    assert cache(env.chat(a, "ttl check")) == "miss"
    assert env.admin("get", "/admin/overview")["stats"]["cache_hit_rate"] > 0
    assert cache(env.chat(a, "where is my refund", headers={"X-Tomato-Cache-Bypass": "true"})) == "off"

    # Stub Redis lrange that fails with ConnectionError to verify fail-open caching.
    async def boom(*args, **kwargs):
        raise ConnectionError

    env.app.state.gateway.redis.lrange = boom
    assert env.chat(a, "redis is broken now").status_code == 200


# ---- M5 guardrails
# Verify PII (phone, email, Aadhaar, PAN) is masked before reaching providers, logs, or traces.
def test_pii_redaction_before_provider_and_in_logs(env):
    _, auth, _ = env.team("a")
    seen = []
    handler = logging.Handler()
    handler.emit = lambda rec: seen.append(rec.getMessage() + json.dumps(getattr(rec, "safe", {})))
    logging.getLogger("tomato").addHandler(handler)
    text = f"call {PHONE}, mail a@b.com, aadhaar 2345 6789 0123, PAN ABCDE1234F"
    r = env.chat(auth, text)
    sent = json.dumps(env.provider("anthropic").last)
    for secret in ("98765", "a@b.com", "6789 0123", "ABCDE1234F"):
        assert secret not in sent and secret not in json.dumps(env.trace(r)) + "".join(seen)
    assert all(tag in sent for tag in ("[PHONE]", "[EMAIL]", "[AADHAAR]", "[PAN]"))
    assert r.headers["x-tomato-cache"] == "off"
    assert redact("order 123456 on 2026-12-21, total 1500", r"(?<![\w])\d{10,}(?![\w])")[1] == 0


# Verify streamed output buffers split PII across chunks and masks it before delivery.
def test_output_pii_split_across_stream_chunks(env):
    _, auth, _ = env.team("a")
    env.provider("anthropic").replies = ["Reach us at 9876543210 or help@tomato.com anytime. " + "ok " * 30]
    _, lines = sse_lines(env, auth, messages=[{"role": "user", "content": "contact?"}])
    text = "".join(json.loads(l[6:])["choices"][0]["delta"].get("content") or ""
                   for l in lines[:-1] if json.loads(l[6:]).get("choices"))
    assert "98765" not in text and "tomato.com" not in text and "[PHONE]" in text


# Verify blocked topic phrases and one-shot JSON schema repair + 422 failure handling.
def test_blocked_topics_and_schema_repair(env):
    key = env.c.post("/api/eval/team", json={"blocked_topics": ["politics"]}).json()["api_key"]
    auth = {"Authorization": f"Bearer {key}"}
    r = env.chat(auth, "Let's discuss Politics today")
    assert r.status_code == 400 and r.json()["error"]["code"] == "content_blocked"
    assert env.chat(auth, "geopolitical risk of supply").status_code == 200  # whole words only
    fmt = {"type": "json_schema", "json_schema": {"name": "x", "schema": {
        "type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}}}
    env.provider("anthropic").replies = ["sorry, here you go: nope", '{"n": 3}']
    r = env.chat(auth, "give json", response_format=fmt)
    assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"n": 3}
    assert [s["valid"] for s in env.trace(r)["spans"] if s["name"] == "schema_check"] == [False, True]
    env.provider("anthropic").replies = ["bad", "still bad"]
    r = env.chat(auth, "give json again", response_format=fmt)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_validation_failed"


# ---- M6 prompt registry and evals
# Verify prompt variables, live promotion/rollback without redeploy, and team isolation.
def test_prompt_variables_promotion_and_isolation(env):
    a, auth_a, _ = env.team("a", role="admin")
    _, auth_b, _ = env.team("b", role="admin")
    pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "greet"})["id"]
    for text in ("v1 {{tone}}", "v2 {{tone}} always"):
        env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": text})
    env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 1})
    ref = lambda **kw: {"prompt": {"key": "greet", "variables": {"tone": "kind"}, **kw}}
    r = env.chat(auth_a, **ref())
    assert r.headers["x-tomato-prompt"] == "greet:v1:production"
    assert env.provider("anthropic").last[0]["content"] == "v1 kind"
    assert env.chat(auth_a, **{"prompt": {"key": "greet"}}).json()["error"]["code"] == "missing_variable"
    env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 2})  # promoted with no deploy
    assert env.chat(auth_a, "again", **ref()).headers["x-tomato-prompt"] == "greet:v2:production"
    env.admin("post", f"/admin/prompts/{pid}/rollback", json={"version": 1})
    assert ":v1:" in env.chat(auth_a, "third", **ref()).headers["x-tomato-prompt"]
    assert env.c.get(f"/admin/prompts/{pid}/history", headers=auth_b).status_code == 404
    assert env.chat(auth_b, **ref()).status_code == 404


# Verify evaluation runs compare prompt versions across models and compute summary stats.
def test_eval_run_compares_versions_and_models(env):
    a, auth, _ = env.team("a", role="admin")
    pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "judge"})["id"]
    for n, text in enumerate(("Be brief {{tone}}", "Be thorough {{tone}}"), 1):
        env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": text})
        env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": n})
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "d", "examples": [
        {"id": "1", "input": "hello", "variables": {"tone": "x"}, "contains": ["mock reply"]},
        {"id": "2", "input": "bye", "variables": {"tone": "x"}, "contains": ["never appears"]}]})
    run = env.admin("post", "/admin/evaluations/runs", json={
        "dataset_id": ds["id"], "prompt_key": "judge", "versions": [1, 2], "models": ["tomato-openai", "tomato-gemini"]})
    assert run["status"] == "queued"
    assert env.app.state.redis is not None
    env.c.portal.call(run_eval, env.app.state.gateway, run["run_id"])
    done = env.admin("get", f"/admin/evaluations/runs/{run['run_id']}")
    assert done["status"] == "done" and len(done["summary"]) == 4
    assert all(c["accuracy"] == 0.5 and c["p50_ms"] >= 0 and c["cost_inr"] > 0 for c in done["summary"])
    assert {c["model"] for c in done["summary"]} == {"tomato-openai", "tomato-gemini"}


# ---- M7 observability
# Verify queued trace pipeline persists traces asynchronously and fails open if Redis drops.
def test_trace_pipeline_is_async_and_never_blocks(env):
    _, auth, _ = env.team("a")
    gw = env.app.state.gateway
    gw.s.trace_mode = "queue"
    r = env.chat(auth, "queued")
    env.c.portal.call(asyncio.sleep, 0.1)
    assert env.c.get(f"/admin/requests/{r.headers['x-request-id']}/trace", headers={"Authorization": "Bearer test-admin"}).status_code == 404
    assert env.c.portal.call(drain_traces, gw.redis, gw.sessions) == 1
    t = env.trace(r)
    assert {"provider", "input_tokens", "cost_micro_usd", "duration_ms", "cache", "fallback"} <= set(t)

    # Stub Redis xadd that fails with ConnectionError to verify trace errors never fail requests.
    async def broken(*a, **k):
        raise ConnectionError

    gw.redis.xadd = broken
    assert env.chat(auth, "sink is down").status_code == 200


# Verify overview dashboard stats, UI static assets, role access, and Prometheus metrics.
def test_dashboard_stats_and_ui(env):
    t1, a, _ = env.team("a")
    _, b, _ = env.team("b")
    for i in range(10):
        env.chat(a, f"q{i}")
    env.chat(b, "one")
    env.chat({"Authorization": "Bearer bad"}, "unauth")
    stats = env.admin("get", "/admin/overview")["stats"]
    assert stats["requests"] == 11 and stats["p95_ms"] >= stats["p50_ms"] >= 0 and stats["error_rate"] == 0
    assert len(stats["spend_inr"]) == 2
    assert "Tomato AI" in env.c.get("/").text and env.c.get("/static/app.js").status_code == 200
    assert env.c.get("/admin/overview", headers=a).status_code == 403
    assert env.c.get("/metrics", headers={"Authorization": "Bearer test-admin"}).status_code == 200


# ---- G3 shadow
# Verify background shadow traffic executes and populates the shadow comparison report.
def test_shadow_traffic_report(env):
    tid, auth, _ = env.team("a")
    env.policy(tid, shadow_alias="tomato-openai", shadow_percent=100)
    for i in range(3):
        assert env.chat(auth, f"shadow {i}").status_code == 200
    env.c.portal.call(asyncio.sleep, 0.3)
    report = env.admin("get", f"/admin/shadow/report?team_id={tid}")
    assert report["samples"] == 3 and report["candidate"]["model"] == "mock-openai"
    assert 0 <= report["avg_answer_similarity"] <= 1


# ---- M8 reference agent
# Create a RefundAgent wired to the test FastAPI gateway and a fresh mock orders DB.
@pytest.fixture
def agent(env):
    tid, auth, key = env.team("tomato")
    client = OpenAI(api_key=key["api_key"], base_url="http://testserver/v1", http_client=env.c, max_retries=0)
    db = new_db()
    return RefundAgent(client, db), db, env


# Read whether an order ID is marked refunded in the agent's SQLite database.
def refunded(db, order):
    return db.execute("select refunded from orders where id=?", (order,)).fetchone()[0]


# Verify the refund agent grants eligible refunds and enforces window/status/limit/owner rules.
def test_agent_refunds_and_enforces_rules(agent):
    bot, db, env = agent
    out = bot.handle("C1", "Please refund ORD-1001, it arrived cold")
    assert "refund of ₹499" in out["answer"] and refunded(db, "ORD-1001") and len(out["request_ids"]) == 3
    for order, why in [("ORD-1002", "within 7 days"), ("ORD-1003", "out for delivery"), ("ORD-1004", "already")]:
        assert why in bot.handle("C1", f"refund {order}")["answer"] and not (order != "ORD-1004" and refunded(db, order))
    assert "can't find" in bot.handle("C1", "refund ORD-2001")["answer"] and not refunded(db, "ORD-2001")
    assert "human agent" in bot.handle("C1", "refund ORD-1005")["answer"] and not refunded(db, "ORD-1005")
    t = env.admin("get", f"/admin/requests/{out['request_ids'][0]}/trace")
    assert t["team_id"] and t["spans"]  # visible in the dashboard's request list


# Verify the refund agent completes a refund even when the primary provider is down.
def test_agent_survives_provider_outage(agent):
    bot, db, env = agent
    env.provider("anthropic").down = True
    assert "refund of" in bot.handle("C1", "refund ORD-1001")["answer"]


# ---- provider adapters (request conversion and stream parsing)
# Format mock SSE event dicts into raw "data: ..." lines for adapter transport tests.
def sse(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


# Run a provider adapter against a mocked HTTP SSE payload and return yielded events.
async def collect(cls, payload, status=200):
    transport = httpx.MockTransport(lambda req: httpx.Response(status, text=payload))
    async with httpx.AsyncClient(transport=transport) as client:
        provider = cls("k", client)
        req = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                            {"role": "assistant", "content": "", "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
                            {"role": "tool", "tool_call_id": "c1", "content": "42"}],
               "max_tokens": 10, "temperature": 0.2, "tools": TOOLS}
        return [e async for e in provider.stream("m", req)]


# Verify OpenAI, Anthropic, and Gemini adapters parse streamed text, tools, and usage counts.
def test_adapters_parse_text_tools_and_usage():
    openai = sse({"choices": [{"delta": {"content": "hi"}}]},
                 {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t", "function": {"name": "f", "arguments": "{}"}}]}}]},
                 {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                 {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4}}) + "data: [DONE]\n\n"
    anthropic = sse({"type": "message_start", "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 2}}},
                    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
                    {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "t", "name": "f"}},
                    {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{}"}},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 4}},
                    {"type": "message_stop"})
    gemini = sse({"candidates": [{"content": {"parts": [{"text": "hi"}, {"functionCall": {"name": "f", "args": {}},
                  "thoughtSignature": "sig"}]}, "finishReason": "STOP"}],
                  "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4}})
    for cls, payload, tokens_in in [(OpenAIProvider, openai, 3), (AnthropicProvider, anthropic, 5), (GeminiProvider, gemini, 3)]:
        events = asyncio.run(collect(cls, payload))
        assert events[0] == ("text", "hi") and events[1][0] == "tool" and events[1][3] == "f"
        assert events[-1][0] == "done" and events[-1][1] == "tool_calls" and events[-1][2:] == (tokens_in, 4)
    assert "sig" in GeminiProvider.signatures.values()


# Verify adapter request payload conversion, HTTP retryability mapping, and cut-off stream errors.
def test_adapter_request_conversion_and_errors():
    p = AnthropicProvider("k", None)
    body = p.body("m", {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                                     {"role": "assistant", "content": "", "tool_calls": [
                                         {"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"a":1}'}}]},
                                     {"role": "tool", "tool_call_id": "c1", "content": "42"}],
                        "max_tokens": 5, "tools": TOOLS, "tool_choice": "required"})
    assert body["system"] == "s" and body["tool_choice"] == {"type": "any"}
    assert body["messages"][1]["content"][0] == {"type": "tool_use", "id": "c1", "name": "f", "input": {"a": 1}}
    assert body["messages"][2]["content"][0]["type"] == "tool_result"
    g = GeminiProvider("k", None).body({"messages": [{"role": "user", "content": "u"}, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "unknown", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "unknown", "content": "42"}], "max_tokens": 5, "tools": TOOLS})
    assert g["contents"][1]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"
    assert g["contents"][2]["parts"][0]["functionResponse"]["name"] == "f"
    for status, retryable in [(429, True), (503, True), (400, False), (401, False)]:
        with pytest.raises(ProviderError) as e:
            asyncio.run(collect(OpenAIProvider, "{}", status))
        assert e.value.retryable is retryable
    with pytest.raises(ProviderError):  # cut-off stream must not look complete
        asyncio.run(collect(OpenAIProvider, sse({"choices": [{"delta": {"content": "hi"}}]})))


# Verify eval runs reject cross-team prompts and unpublished draft prompt versions.
def test_eval_run_rejects_mismatched_prompt_and_unpublished_version(env):
    a, _, _ = env.team("a", role="admin")
    b, _, _ = env.team("b", role="admin")
    pid = env.admin("post", "/admin/prompts", json={"team_id": b, "key": "theirs"})["id"]
    env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": "x"})
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "d", "examples": [
        {"id": "1", "input": "hi", "contains": ["mock"]}]})
    run = {"dataset_id": ds["id"], "prompt_key": "theirs", "versions": [1], "models": ["tomato-openai"]}
    r = env.c.post("/admin/evaluations/runs", json=run, headers={"Authorization": "Bearer test-admin"})
    assert r.status_code == 400 and "dataset's team" in r.json()["error"]["message"]
    own = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "mine"})["id"]
    env.admin("post", f"/admin/prompts/{own}/versions", json={"content": "x"})  # a draft only
    r = env.c.post("/admin/evaluations/runs", json={**run, "prompt_key": "mine"}, headers={"Authorization": "Bearer test-admin"})
    assert r.status_code == 400 and "not published" in r.json()["error"]["message"]


# Verify a single eval run can test multiple different prompts against one dataset.
def test_eval_run_supports_multiple_prompts_for_one_dataset(env):
    a, _, _ = env.team("a", role="admin")
    for key, text in (("brief", "Be brief"), ("detailed", "Be detailed")):
        pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": key})["id"]
        env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": text})
        env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 1})
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "multi", "examples": [
        {"id": "1", "input": "hello", "contains": ["mock reply"]}]})
    run = env.admin("post", "/admin/evaluations/runs", json={
        "dataset_id": ds["id"],
        "prompts": [{"prompt_key": "brief", "versions": [1]}, {"prompt_key": "detailed", "versions": [1]}],
        "models": ["tomato-openai", "tomato-gemini"]})
    env.c.portal.call(run_eval, env.app.state.gateway, run["run_id"])
    done = env.admin("get", f"/admin/evaluations/runs/{run['run_id']}")
    assert done["status"] == "done" and len(done["summary"]) == 4
    assert {c["prompt_key"] for c in done["summary"]} == {"brief", "detailed"}
    assert all(c["accuracy"] == 1.0 for c in done["summary"])


# Verify datasets and prompt descriptions/versions can be edited with audit logging and isolation.
def test_edit_dataset_and_prompt(env):
    a, auth_a, _ = env.team("a", role="admin")
    _, auth_b, _ = env.team("b", role="admin")

    # Dataset edit + team isolation
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "old-ds", "examples": [
        {"id": "1", "input": "hi", "contains": ["mock"]}]})
    assert env.c.get(f"/admin/evaluations/datasets/{ds['id']}", headers=auth_b).status_code == 404
    assert env.c.put(f"/admin/evaluations/datasets/{ds['id']}", json={"name": "hack", "examples": [
        {"id": "1", "input": "hi", "contains": ["mock"]}]}, headers=auth_b).status_code == 404
    updated = env.admin("put", f"/admin/evaluations/datasets/{ds['id']}", json={"name": "new-ds", "examples": [
        {"id": "1", "input": "hello", "equals": "Mock reply to: hello"}]})
    assert updated["name"] == "new-ds" and updated["examples"][0]["equals"] == "Mock reply to: hello"
    fetched = env.admin("get", f"/admin/evaluations/datasets/{ds['id']}")
    assert fetched["name"] == "new-ds" and len(fetched["examples"]) == 1

    # Prompt description & version edit + audit log + team isolation
    pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "editable", "description": "v1 desc"})["id"]
    env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": "Original text", "note": "init"})
    env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 1})
    assert env.c.put(f"/admin/prompts/{pid}", json={"description": "hack"}, headers=auth_b).status_code == 404
    assert env.c.put(f"/admin/prompts/{pid}/versions/1", json={"content": "hack"}, headers=auth_b).status_code == 404
    env.admin("put", f"/admin/prompts/{pid}", json={"description": "Updated desc"})
    env.admin("put", f"/admin/prompts/{pid}/versions/1", json={"content": "Edited text {{name}}", "note": "revised"})
    hist = env.admin("get", f"/admin/prompts/{pid}/history")
    assert hist["description"] == "Updated desc"
    assert hist["versions"][0]["content"] == "Edited text {{name}}" and hist["versions"][0]["note"] == "revised"
    assert hist["versions"][0]["published"] is True
    assert any(e["action"] == "edit" and e["version"] == 1 for e in hist["events"])
    r = env.chat(auth_a, "hi", prompt={"key": "editable", "variables": {"name": "Asha"}})
    assert r.status_code == 200 and env.provider("anthropic").last[0]["content"] == "Edited text Asha"


# Verify dataset deletion enforces team isolation and blocks deletion during active eval runs.
def test_delete_dataset(env):
    a, _, _ = env.team("a", role="admin")
    _, auth_b, _ = env.team("b", role="admin")
    pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "p1"})["id"]
    env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": "hi"})
    env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 1})
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "temp", "examples": [
        {"id": "1", "input": "hello", "contains": ["mock"]}]})

    # Another team cannot delete it
    assert env.c.delete(f"/admin/evaluations/datasets/{ds['id']}", headers=auth_b).status_code == 404

    # Cannot delete while a run is queued
    run = env.admin("post", "/admin/evaluations/runs", json={
        "dataset_id": ds["id"], "prompts": [{"prompt_key": "p1", "versions": [1]}], "models": ["tomato-gemini"]})
    assert env.c.delete(f"/admin/evaluations/datasets/{ds['id']}", headers={"Authorization": "Bearer test-admin"}).status_code == 409

    # Once the run completes, deletion succeeds
    env.c.portal.call(run_eval, env.app.state.gateway, run["run_id"])
    assert env.admin("delete", f"/admin/evaluations/datasets/{ds['id']}")["deleted"] is True
    assert env.c.get(f"/admin/evaluations/datasets/{ds['id']}", headers={"Authorization": "Bearer test-admin"}).status_code == 404


# Verify prompt deletion enforces team isolation, blocks during active eval runs, and cleans up versions.
def test_delete_prompt(env):
    a, _, _ = env.team("a", role="admin")
    _, auth_b, _ = env.team("b", role="admin")
    pid = env.admin("post", "/admin/prompts", json={"team_id": a, "key": "bye", "description": "to remove"})["id"]
    env.admin("post", f"/admin/prompts/{pid}/versions", json={"content": "hello"})
    env.admin("post", f"/admin/prompts/{pid}/publish", json={"version": 1})
    ds = env.admin("post", "/admin/evaluations/datasets", json={"team_id": a, "name": "d", "examples": [
        {"id": "1", "input": "hi", "contains": ["mock"]}]})

    # Another team cannot delete it
    assert env.c.delete(f"/admin/prompts/{pid}", headers=auth_b).status_code == 404

    # Cannot delete while a run referencing this prompt is queued
    run = env.admin("post", "/admin/evaluations/runs", json={
        "dataset_id": ds["id"], "prompts": [{"prompt_key": "bye", "versions": [1]}], "models": ["tomato-gemini"]})
    assert env.c.delete(f"/admin/prompts/{pid}", headers={"Authorization": "Bearer test-admin"}).status_code == 409

    # Once the run completes, prompt and its versions/aliases/audit events are deleted
    env.c.portal.call(run_eval, env.app.state.gateway, run["run_id"])
    assert env.admin("delete", f"/admin/prompts/{pid}")["deleted"] is True
    assert env.c.get(f"/admin/prompts/{pid}/history", headers={"Authorization": "Bearer test-admin"}).status_code == 404


# Verify GET /admin/teams/{id}/policy, overview policies list, single-policy updates, and deletion.
def test_list_and_get_policy(env):
    a, auth_a, _ = env.team("a", role="admin")
    _, auth_b, _ = env.team("b", role="admin")
    assert env.c.get(f"/admin/teams/{a}/policy", headers=auth_a).status_code == 404
    env.policy(a, strategy="cheapest", daily_inr=25, monthly_inr=500, blocked_topics=["politics"],
               action="downgrade", cheaper_alias="tomato-gemini", shadow_alias="tomato-openai", shadow_percent=40)
    pol = env.c.get(f"/admin/teams/{a}/policy", headers=auth_a).json()
    assert pol["strategy"] == "cheapest" and pol["blocked_topics"] == ["politics"]
    assert pol["daily_inr"] == pytest.approx(25, abs=0.01) and pol["shadow_percent"] == 40
    assert env.c.get(f"/admin/teams/{a}/policy", headers=auth_b).status_code == 403
    ov = env.admin("get", "/admin/overview")
    assert any(p["team_id"] == a and p["strategy"] == "cheapest" for p in ov["policies"])

    # Updating keeps a single policy per team
    env.policy(a, strategy="fastest", daily_inr=10)
    ov = env.admin("get", "/admin/overview")
    assert len([p for p in ov["policies"] if p["team_id"] == a]) == 1

    # Only platform admin can delete a policy
    assert env.c.delete(f"/admin/teams/{a}/policy", headers=auth_a).status_code == 403
    assert env.admin("delete", f"/admin/teams/{a}/policy")["deleted"] is True
    assert env.c.get(f"/admin/teams/{a}/policy", headers=auth_a).status_code == 404
    assert env.c.delete(f"/admin/teams/{a}/policy", headers={"Authorization": "Bearer test-admin"}).status_code == 404


# Verify GET /admin/requests pagination, filters, dynamic filter options, and team isolation.
def test_requests_pagination_and_filtering(env):
    a, auth_a, _ = env.team("a", role="admin")
    b, auth_b, _ = env.team("b", role="admin")
    env.policy(a, blocked_topics=["politics"])
    r1 = env.chat(auth_a, "first")
    r2 = env.chat(auth_a, "first")  # cache hit
    r3 = env.chat(auth_a, "let us discuss politics")  # content_blocked (provider=None)
    env.chat(auth_b, "other", model="tomato-gemini")
    assert r1.status_code == 200 and r2.headers["x-tomato-cache"] == "hit" and r3.status_code == 400

    # Pagination
    p1 = env.admin("get", "/admin/requests?page=1&page_size=2")
    p2 = env.admin("get", "/admin/requests?page=2&page_size=2")
    assert p1["total"] == 4 and p1["pages"] == 2 and len(p1["items"]) == 2 and len(p2["items"]) == 2
    assert {x["request_id"] for x in p1["items"]}.isdisjoint({x["request_id"] for x in p2["items"]})

    # Filters
    hits = env.admin("get", "/admin/requests?cache=hit")
    assert hits["total"] == 1 and hits["items"][0]["request_id"] == r2.headers["x-request-id"]
    blocked = env.admin("get", "/admin/requests?status=content_blocked&provider=none")
    assert blocked["total"] == 1 and blocked["items"][0]["request_id"] == r3.headers["x-request-id"]
    by_model = env.admin("get", "/admin/requests?model=tomato-gemini")
    assert by_model["total"] == 1 and by_model["items"][0]["team_id"] == b
    by_q = env.admin("get", f"/admin/requests?q={r1.headers['x-request-id'][:8]}")
    assert any(x["request_id"] == r1.headers["x-request-id"] for x in by_q["items"])
    assert "content_blocked" in p1["filters"]["statuses"]

    # Team isolation
    own = env.c.get("/admin/requests", headers=auth_a).json()
    assert own["total"] == 3 and all(x["team_id"] == a for x in own["items"])
    assert env.c.get(f"/admin/requests?team_id={b}", headers=auth_a).status_code == 403
