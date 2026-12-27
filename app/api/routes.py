# Data-plane inference routes, Prometheus metrics, eval test hooks, and playground proxy.
# Implements the OpenAI-compatible POST /v1/chat/completions endpoint for streaming and
# non-streaming requests, per-key rate limiting, and SSE formatting.

import json
import logging
import secrets
import time

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from app.api.deps import Principal, new_key, platform, team_principal
from app.core.errors import GatewayError
from app.db.models import ApiKey, Team, TeamPolicy
from app.gateway.budgets import rate_limit
from app.gateway.schemas import ChatRequest

router = APIRouter()
hooks = APIRouter(prefix="/api/eval")  # test hooks, mounted only with ENABLE_EVAL_HOOKS=true


# Combine normalized stream events into a single non-streaming OpenAI completion payload.
def assemble(events: list) -> tuple[dict, str, dict]:
    text, calls, finish, usage = "", {}, "stop", {}
    for e in events:
        if e[0] == "text":
            text += e[1]
        elif e[0] == "tool":
            _, i, call_id, name, args = e
            call = calls.setdefault(i, {"id": call_id, "type": "function", "function": {"name": name, "arguments": ""}})
            call["function"]["arguments"] += args
        else:
            finish = e[1]
            usage = {"prompt_tokens": e[2], "completion_tokens": e[3], "total_tokens": e[2] + e[3]}
    message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return message, finish, usage


# Convert normalized gateway events into OpenAI-compatible Server-Sent Events (SSE) lines.
async def sse(events, base: dict, include_usage: bool):
    # Format a single OpenAI chat.completion.chunk JSON frame as an SSE data line.
    def chunk(delta=None, finish=None, **extra):
        choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
        return f"data: {json.dumps({**base, 'choices': choices, **extra})}\n\n"

    try:
        yield chunk({"role": "assistant", "content": ""})
        async for e in events:
            if e[0] == "text":
                yield chunk({"content": e[1]})
            elif e[0] == "tool":
                _, i, call_id, name, args = e
                tool = {"index": i, "function": {"arguments": args}}
                if call_id:
                    tool.update(id=call_id, type="function")
                    tool["function"]["name"] = name
                yield chunk({"tool_calls": [tool]})
            else:
                yield chunk({}, e[1])
                if include_usage:
                    yield chunk(usage={"prompt_tokens": e[2], "completion_tokens": e[3], "total_tokens": e[2] + e[3]})
    except GatewayError as err:
        yield f"data: {json.dumps({'error': {'message': err.message, 'code': err.code, 'type': 'server_error'}})}\n\n"
    except Exception as err:
        logging.getLogger("tomato").error("stream_error", extra={"safe": {"error_type": type(err).__name__}})
        yield 'data: {"error": {"message": "Internal error", "type": "server_error"}}\n\n'
    finally:
        await events.aclose()
    yield "data: [DONE]\n\n"


# Handle OpenAI-compatible chat completion requests (streaming SSE or single JSON response).
@router.post("/v1/chat/completions")
async def chat(body: ChatRequest, request: Request, p: Principal = Depends(team_principal)):
    state = request.app.state
    if p.rpm is not None:
        try:
            wait = await rate_limit(state.redis, p.key_id, p.rpm)
        except Exception:
            wait = 0  # Redis down: fail open on rate limits
        if wait:
            raise GatewayError(429, "rate_limit_exceeded", "Requests per minute exceeded", {"Retry-After": str(wait)})
    chaos = None
    if state.settings.enable_eval_hooks:
        value = request.headers.get("x-tomato-chaos", "")
        chaos = value.removeprefix("fail-provider=") if value.startswith("fail-provider=") else None
    flag = lambda name: request.headers.get(name, "").lower() == "true"
    headers, events = await state.gateway.chat(
        p.team_id, body, request.state.request_id, bypass=flag("x-tomato-cache-bypass"),
        strict=flag("x-strict-model"), chaos=chaos)
    base = {"id": f"chatcmpl-{request.state.request_id}", "object": "chat.completion.chunk",
            "created": int(time.time()), "model": body.model}
    if body.stream:
        include = bool((body.stream_options or {}).get("include_usage"))
        return StreamingResponse(sse(events, base, include), media_type="text/event-stream",
                                 headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    message, finish, usage = assemble([e async for e in events])
    return JSONResponse({**base, "object": "chat.completion", "usage": usage,
                         "choices": [{"index": 0, "message": message, "finish_reason": finish}]}, headers=headers)


# Expose Prometheus metrics for scraping by platform administrators.
@router.get("/metrics", dependencies=[Depends(platform)])
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


class HookTeam(BaseModel):
    rpm: int | None = Field(None, ge=0)
    budget_inr: float | None = Field(None, ge=0)
    blocked_topics: list[str] = Field(default_factory=list)


# Create a temporary test team, policy, and API key when ENABLE_EVAL_HOOKS=true.
@hooks.post("/team")
async def make_team(request: Request, body: HookTeam | None = None):
    body = body or HookTeam()
    s = request.app.state.settings
    budget = None if body.budget_inr is None else int(body.budget_inr / s.usd_inr * 1e6)
    raw, digest = new_key()
    async with request.app.state.sessions() as db:
        team = Team(name=f"eval-{secrets.token_hex(6)}")
        db.add(team)
        await db.flush()
        db.add_all([ApiKey(team_id=team.id, key_hash=digest, rpm=body.rpm),
                    TeamPolicy(team_id=team.id, monthly_micro_usd=budget, blocked_topics=body.blocked_topics)])
        await db.commit()
    return {"api_key": raw}


# List currently configured provider names for automated test suites.
@hooks.get("/providers")
async def providers(request: Request):
    return {"providers": sorted(request.app.state.router.providers)}


proxy = APIRouter()  # control service only: the dashboard playground calls the gateway service


# Forward Playground chat completion requests from the control service to the gateway service.
@proxy.post("/v1/chat/completions")
async def forward(request: Request):
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(request.app.state.settings.gateway_url + "/v1/chat/completions",
                              content=await request.body(), headers={
                                  "authorization": request.headers.get("authorization", ""),
                                  "content-type": "application/json"})
    keep = {k: v for k, v in r.headers.items() if k.lower().startswith("x-")}
    return Response(r.content, r.status_code, keep, r.headers.get("content-type"))
