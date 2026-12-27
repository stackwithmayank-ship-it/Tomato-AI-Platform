# Rate limiting and team budget tracking backed by Redis atomic counters.
# Enforces per-key requests-per-minute limits and team daily/monthly spend (micro-USD)
# plus monthly token caps, rebuilding missing Redis counters from PostgreSQL records.
import asyncio
import time

from sqlalchemy import func, select

from app.db.models import RequestRecord, now


# Increment the per-minute counter for an API key and return wait seconds if RPM is exceeded.
async def rate_limit(redis, key_id: int, rpm: int) -> int:
    """Fixed one-minute window. Returns seconds to wait, or 0 if allowed."""
    window = int(time.time() // 60)
    name = f"rpm:{key_id}:{window}"
    count = await redis.incr(name)
    if count == 1:
        await redis.expire(name, 90)
    return 0 if count <= rpm else 60 - int(time.time() % 60)


class Budget:
    # Initialize budget manager with Redis client, DB session factory, and per-key rebuild locks.
    def __init__(self, redis, sessions):
        self.redis, self.sessions = redis, sessions
        self.locks: dict[str, asyncio.Lock] = {}

    # Rebuild a missing Redis spend/token counter from PostgreSQL RequestRecord history.
    async def _seed(self, key: str, team_id: int, column, since) -> None:
        if await self.redis.exists(key):
            return
        async with self.locks.setdefault(key, asyncio.Lock()):  # one rebuild, not one per waiting request
            if await self.redis.exists(key):
                return
            async with self.sessions() as db:
                used = await db.scalar(select(func.coalesce(func.sum(column), 0)).where(
                    RequestRecord.team_id == team_id, RequestRecord.created_at >= since))
            await self.redis.set(key, int(used), nx=True, ex=40 * 86400)

    # Atomically reserve worst-case cost/tokens before calling a provider, rolling back if any limit is hit.
    async def reserve(self, team_id: int, policy, cost: int, tokens: int):
        """Returns (charges, warned) or (None, False) when any limit would be exceeded."""
        day = now().replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        r = RequestRecord
        limits = [(f"bud:{team_id}:{day:%Y-%m-%d}", policy.daily_micro_usd, cost, r.cost_micro_usd, day, "cost"),
                  (f"bud:{team_id}:{month:%Y-%m}", policy.monthly_micro_usd, cost, r.cost_micro_usd, month, "cost"),
                  (f"tok:{team_id}:{month:%Y-%m}", policy.monthly_tokens, tokens,
                   r.input_tokens + r.output_tokens, month, "tokens")]
        charges, warned = [], False
        for key, limit, amount, column, since, kind in limits:
            if limit is None:
                continue
            await self._seed(key, team_id, column, since)
            total = await self.redis.incrby(key, amount)
            charges.append((key, amount, kind))
            if total > limit:
                for k, a, _ in charges:
                    await self.redis.decrby(k, a)
                return None, False
            warned = warned or total >= limit * policy.warn_ratio
        return charges, warned

    # Adjust reserved Redis counters to match actual cost and token counts after the response finishes.
    async def settle(self, charges, cost: int, tokens: int) -> None:
        for key, amount, kind in charges:
            await self.redis.incrby(key, (cost if kind == "cost" else tokens) - amount)

    # Read a team's current daily spend, monthly spend, and monthly token counters from Redis.
    async def spent(self, team_id: int) -> tuple[int, int, int]:
        t = now()
        keys = [f"bud:{team_id}:{t:%Y-%m-%d}", f"bud:{team_id}:{t:%Y-%m}", f"tok:{team_id}:{t:%Y-%m}"]
        return tuple(int(v or 0) for v in await self.redis.mget(keys))
