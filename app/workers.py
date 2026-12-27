# Background worker processes for traces and evaluations.
# Run with `python -m app.workers traces` to persist Redis trace events into PostgreSQL,
# or `python -m app.workers evals` to execute queued evaluation runs through the gateway
# and compute per-prompt/model accuracy, latency, and cost summaries.
import asyncio
import json
import statistics
import sys
import time
import uuid

import httpx
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.errors import GatewayError
from app.core.logging import setup_logging
from app.db.models import EvalDataset, EvalRun
from app.gateway.cache import Embedder
from app.gateway.routing import Router, load_routes
from app.gateway.schemas import ChatRequest
from app.gateway.service import STREAM_KEY, Gateway, save_trace
from app.providers.adapters import build_providers

EVAL_QUEUE = "eval-jobs"


# Drain pending and new trace events from the Redis stream into PostgreSQL.
async def drain_traces(redis, sessions, consumer="worker", block=None) -> int:
    """At-least-once: unacknowledged messages are retried; the unique request_id stops duplicates."""
    try:
        await redis.xgroup_create(STREAM_KEY, "writers", id="0", mkstream=True)
    except Exception:
        pass  # group already exists
    count = 0
    for start in ("0", ">"):
        reply = await redis.xreadgroup("writers", consumer, {STREAM_KEY: start}, count=100,
                                       block=block if start == ">" else None)
        for _, messages in reply or []:
            for message_id, fields in messages:
                if fields:
                    try:
                        await save_trace(sessions, json.loads(fields[b"r"]))
                    except IntegrityError:
                        pass
                await redis.xack(STREAM_KEY, "writers", message_id)
                count += 1
    return count


# Score a model response against an example's expected exact match or substring list.
def score(example: dict, answer: str) -> bool:
    low = answer.lower()
    if "equals" in example:
        return " ".join(low.split()) == " ".join(str(example["equals"]).lower().split())
    return all(str(s).lower() in low for s in example.get("contains", []))


# Execute an evaluation run across every configured prompt, version, model, and dataset row.
async def run_eval(gateway: Gateway, run_id: int) -> None:
    async with gateway.sessions() as db:
        run = await db.get(EvalRun, run_id)
        dataset = await db.get(EvalDataset, run.config["dataset_id"])
        run.status = "running"
        await db.commit()
    results, summary = [], []
    targets = run.config.get("prompts") or [
        {"prompt_key": run.config["prompt_key"], "versions": run.config["versions"]}
    ]
    for target in targets:
        prompt_key = target["prompt_key"]
        for version in target["versions"]:
            for model in run.config["models"]:
                cell = []
                for ex in dataset.examples:
                    variables = {**ex.get("variables", {})}
                    req = ChatRequest(model=model, temperature=0, messages=[{"role": "user", "content": ex["input"]}],
                                      prompt={"key": prompt_key, "version": version,
                                              "variables": variables})
                    rid, started = str(uuid.uuid4()), time.monotonic()
                    row = {"example": ex["id"], "prompt_key": prompt_key, "version": version,
                           "model": model, "request_id": rid}
                    try:
                        _, events = await gateway.chat(run.team_id, req, rid, bypass=True, strict=True)
                        done, text = None, ""
                        async for e in events:
                            if e[0] == "text":
                                text += e[1]
                            elif e[0] == "done":
                                done = e
                        row.update(passed=score(ex, text), tokens=done[2] + done[3])
                    except GatewayError as e:
                        row.update(passed=False, error=e.code)
                    row["ms"] = round((time.monotonic() - started) * 1000)
                    cell.append(row)
                await asyncio.gather(*list(gateway.tasks), return_exceptions=True)
                costs = await request_costs(gateway, [r["request_id"] for r in cell])
                for r in cell:
                    r["cost_inr"] = round(costs.get(r["request_id"], 0) / 1e6 * gateway.s.usd_inr, 6)
                results += cell
                summary.append({"prompt_key": prompt_key, "version": version, "model": model, "examples": len(cell),
                                "accuracy": round(sum(r["passed"] for r in cell) / len(cell), 3),
                                "errors": sum("error" in r for r in cell),
                                "error_codes": sorted({r["error"] for r in cell if "error" in r}),
                                "p50_ms": statistics.median(r["ms"] for r in cell),
                                "cost_inr": round(sum(r["cost_inr"] for r in cell), 6)})
    async with gateway.sessions() as db:
        run = await db.get(EvalRun, run_id)
        run.status, run.results, run.summary = "done", results, summary
        await db.commit()


# Fetch recorded micro-USD costs for a batch of evaluation request IDs after flushing traces.
async def request_costs(gateway: Gateway, ids: list[str]) -> dict:
    from sqlalchemy import select
    from app.db.models import RequestRecord
    if gateway.s.trace_mode == "queue":
        await drain_traces(gateway.redis, gateway.sessions, "eval-reader")
    async with gateway.sessions() as db:
        rows = await db.execute(select(RequestRecord.request_id, RequestRecord.cost_micro_usd)
                                .where(RequestRecord.request_id.in_(ids)))
        return dict(rows.all())


# Main worker loop that continuously processes either trace stream writes or eval jobs.
async def main(kind: str) -> None:
    s = get_settings()
    log = setup_logging(s.log_level)
    sessions = async_sessionmaker(create_async_engine(s.database_url.get_secret_value()), expire_on_commit=False)
    redis = Redis.from_url(s.redis_url.get_secret_value(), socket_timeout=30)  # longer than the blocking waits below
    client = httpx.AsyncClient(timeout=s.provider_timeout)
    providers, models = build_providers(s, client)
    gateway = Gateway(s, sessions, redis, Router(s, providers, models, load_routes(s.routes_file)),
                      Embedder(s, client))
    while True:
        try:
            if kind == "traces":
                await drain_traces(redis, sessions, block=1000)
            else:
                job = await redis.blpop(EVAL_QUEUE, timeout=5)
                if job:
                    run_id = int(job[1])
                    try:
                        await run_eval(gateway, run_id)
                    except Exception as e:
                        async with sessions() as db:
                            failed = await db.get(EvalRun, run_id)
                            failed.status = "failed"
                            failed.results = [{"error": getattr(e, "code", type(e).__name__)}]
                            await db.commit()
                        raise
        except Exception as e:
            log.error("worker_error", extra={"safe": {"error_type": type(e).__name__}})
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
