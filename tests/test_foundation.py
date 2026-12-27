# Foundation smoke tests for health endpoints and secret-safe settings validation.
# Verifies /health/live, /health/ready under healthy and failing dependency states,
# and ensures database credentials are never exposed in configuration validation errors.

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from app.api import health
from app.core.config import Settings
from app.main import create_app

CFG = dict(database_url="postgresql+asyncpg://u:p@localhost:1/db", redis_url="redis://localhost:1", _env_file=None)


# Stub dependency check that always succeeds.
async def ok(request): pass
# Stub dependency check that fails with a sensitive message to test redaction.
async def fail(request): raise ConnectionError("secret-detail")


# Verify /health/live returns 200 and attaches a generated X-Request-ID header.
def test_live():
    with TestClient(create_app(Settings(**CFG))) as c:
        r = c.get("/health/live")
        assert r.status_code == 200 and r.headers["x-request-id"]


# Verify /health/ready returns 200 only when both DB and Redis checks pass, hiding exception details.
@pytest.mark.parametrize("db,cache,status", [(ok, ok, 200), (fail, ok, 503), (ok, fail, 503)])
def test_ready(monkeypatch, db, cache, status):
    monkeypatch.setattr(health, "check_db", db)
    monkeypatch.setattr(health, "check_redis", cache)
    with TestClient(create_app(Settings(**CFG))) as c:
        r = c.get("/health/ready")
        assert r.status_code == status and "secret-detail" not in r.text


# Verify /health/ready returns 503 when real Postgres/Redis services are unreachable.
def test_real_dependencies_down():
    with TestClient(create_app(Settings(**CFG))) as c:
        assert c.get("/health/ready").status_code == 503


# Verify invalid DATABASE_URL errors do not leak embedded passwords in the exception text.
def test_bad_config_hides_value():
    with pytest.raises(ValidationError) as e:
        Settings(**{**CFG, "database_url": "mysql://u:hunter2@h/db"})
    assert "hunter2" not in str(e.value)


# Verify standard postgres:// and postgresql:// URLs are normalized to postgresql+asyncpg://.
def test_postgres_url_normalized():
    for scheme in ("postgres://", "postgresql://"):
        s = Settings(**{**CFG, "database_url": f"{scheme}u:p@host:5432/db"})
        assert s.database_url.get_secret_value() == "postgresql+asyncpg://u:p@host:5432/db"
