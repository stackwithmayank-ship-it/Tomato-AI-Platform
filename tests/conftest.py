# Pytest fixtures and test helpers for the Tomato AI Platform test suite.
# Spins up the FastAPI app backed by SQLite (or TEST_DATABASE_URL PostgreSQL),
# fake Redis, and simulated mock LLM providers so tests run fast and offline.

import json
import os

import fakeredis
import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from sqlalchemy import create_engine, text

from app.core.config import Settings
from app.db.models import Base
from app.main import create_app

ADMIN = {"Authorization": "Bearer test-admin"}
PG = os.getenv("TEST_DATABASE_URL", "")  # opt in to real PostgreSQL; this database gets wiped


class Env:
    # Wrap a FastAPI TestClient and app instance with convenience test helpers.
    def __init__(self, client, app):
        self.c, self.app = client, app

    # Call a platform-admin API endpoint using the test admin bearer token.
    def admin(self, method, url, **kw):
        r = self.c.request(method, url, headers=ADMIN, **kw)
        assert r.status_code < 300, r.text
        return r.json()

    # Create a test team and API key, returning (team_id, auth_headers, key_dict).
    def team(self, name, role="inference"):
        tid = self.admin("post", "/admin/teams", json={"name": name})["id"]
        key = self.admin("post", f"/admin/teams/{tid}/keys", json={"role": role})
        return tid, {"Authorization": f"Bearer {key['api_key']}"}, key

    # Send a chat completion request through the gateway for a team.
    def chat(self, auth, content="hello", headers=None, **body):
        body = {"model": "auto", "messages": [{"role": "user", "content": content}], **body}
        return self.c.post("/v1/chat/completions", json=body, headers={**auth, **(headers or {})})

    # Return the live mock provider instance for configuring outages, latency, or replies.
    def provider(self, name):
        return self.app.state.router.providers[name]

    # Fetch the stored request trace for an HTTP response via X-Request-ID.
    def trace(self, response):
        return self.admin("get", f"/admin/requests/{response.headers['x-request-id']}/trace")

    # Save or overwrite a team's routing, budget, or safety policy.
    def policy(self, tid, **fields):
        self.admin("put", f"/admin/teams/{tid}/policy", json=fields)

    # Set uniform input/output mock pricing across all three providers.
    def price_all(self, usd=1.0):
        for p in ("openai", "anthropic", "gemini"):
            self.admin("post", "/admin/prices", json={"provider": p, "model": f"mock-{p}",
                       "input_usd_per_mtok": usd, "output_usd_per_mtok": usd})


# Provide an isolated application, database, and fake Redis environment per test function.
@pytest.fixture
def env(tmp_path, monkeypatch):
    url = PG or f"postgresql+asyncpg://unused/{tmp_path}"
    settings = Settings(_env_file=None, database_url=url, redis_url="redis://unused", admin_token="test-admin",
                        mock_providers=True, max_attempts=2, breaker_threshold=3,
                        enable_eval_hooks=True, trace_mode="inline", auth_cache_ttl=0)
    import app.main as main
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool
    sqlite = f"{tmp_path}/t.db"
    target = PG or f"sqlite+aiosqlite:///{sqlite}"
    monkeypatch.setattr(main, "create_async_engine", lambda *a, **k: create_async_engine(target, poolclass=NullPool))
    fake = fakeredis.FakeAsyncRedis()
    monkeypatch.setattr(Redis, "from_url", classmethod(lambda cls, *a, **k: fake))
    if PG:
        import asyncio
        # Drop and recreate all tables when running tests against a real PostgreSQL DB.
        async def reset():
            engine = create_async_engine(PG)
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.run_sync(Base.metadata.create_all)
            await engine.dispose()
        asyncio.run(reset())
    else:
        sync = create_engine(f"sqlite:///{sqlite}")
        Base.metadata.create_all(sync)
        sync.dispose()
    application = create_app(settings)
    with TestClient(application) as client:
        yield Env(client, application)
