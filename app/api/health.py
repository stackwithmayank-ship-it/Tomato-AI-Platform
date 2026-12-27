# Liveness and readiness health check endpoints for Kubernetes and Docker health probes.
# /health/live checks that the process is responsive; /health/ready verifies both
# PostgreSQL and Redis respond within the configured readiness timeout.

import asyncio
from collections.abc import Awaitable
from fastapi import APIRouter, Request, Response
from sqlalchemy import text

router = APIRouter(prefix="/health")


# Execute a lightweight SELECT 1 query to verify PostgreSQL connectivity.
async def check_db(request: Request) -> None:
    async with request.app.state.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


# Ping Redis to confirm the cache/rate-limit store is reachable.
async def check_redis(request: Request) -> None:
    await request.app.state.redis.ping()


# Run a dependency check with a strict timeout and return "ok" or "unavailable".
async def probe(check: Awaitable[None], limit: float) -> str:
    try:
        await asyncio.wait_for(check, limit)
        return "ok"
    except Exception:  # details are withheld: they can contain connection strings
        return "unavailable"


# Return 200 immediately to indicate the web server process is alive.
@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "alive"}


# Check database and Redis health in parallel and return 200 if ready or 503 otherwise.
@router.get("/ready")
async def ready(request: Request, response: Response) -> dict:
    limit = request.app.state.settings.readiness_timeout
    db, cache = await asyncio.gather(probe(check_db(request), limit), probe(check_redis(request), limit))
    ok = db == cache == "ok"
    response.status_code = 200 if ok else 503
    return {"status": "ready" if ok else "not_ready", "checks": {"database": db, "redis": cache}}
