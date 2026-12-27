# Authentication and authorization helpers for gateway and admin API routes.
# Generates and hashes team API keys (SHA-256), validates Bearer tokens,
# caches active key lookups briefly, and enforces team-admin vs platform-admin access.

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy import select

from app.core.errors import GatewayError
from app.db.models import ApiKey, Team


# Generate a new random "tmt_..." API key and its SHA-256 hex digest for storage.
def new_key() -> tuple[str, str]:
    raw = "tmt_" + secrets.token_urlsafe(32)
    return raw, hash_key(raw)


# Compute the SHA-256 hex digest of a raw API key for database lookup.
def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()  # fine for 256-bit random keys, not for passwords


@dataclass
class Principal:
    team_id: int | None  # None = platform admin
    role: str
    key_id: int = 0
    rpm: int | None = None

    # Ensure a team-scoped caller only accesses their own team and holds the admin role.
    def require(self, team_id: int) -> None:
        if self.team_id is not None and (self.team_id != team_id or self.role != "admin"):
            raise GatewayError(403, "forbidden", "Not allowed")


# Extract the Bearer token from the Authorization header or raise 401 if missing.
def bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise GatewayError(401, "invalid_api_key", "Missing API key")
    return token


# Authenticate an incoming team API key against active, non-revoked keys in the DB (cached).
async def team_principal(request: Request, token: str | None = None) -> Principal:
    digest = hash_key(token or bearer(request))

    # Query the database for an active team and non-revoked API key matching this hash.
    async def load():
        async with request.app.state.sessions() as db:
            q = select(ApiKey).join(Team).where(ApiKey.key_hash == digest, ~ApiKey.revoked, Team.active)
            key = await db.scalar(q)
        return key and Principal(key.team_id, key.role, key.id, key.rpm)

    principal = await request.app.state.gateway.cached(("key", digest), load)
    if not principal:
        raise GatewayError(401, "invalid_api_key", "Invalid API key")
    return principal


# Authenticate either the global platform admin token or a team-level admin API key.
async def manager(request: Request) -> Principal:
    token = bearer(request)
    admin = request.app.state.settings.admin_token.get_secret_value()
    if admin and hmac.compare_digest(token.encode(), admin.encode()):
        return Principal(None, "platform")
    principal = await team_principal(request, token)
    if principal.role != "admin":
        raise GatewayError(403, "forbidden", "Admin role required")
    return principal


# Require the caller to be the global platform administrator (not just a team admin).
async def platform(request: Request) -> Principal:
    principal = await manager(request)
    if principal.team_id is not None:
        raise GatewayError(403, "forbidden", "Platform admin required")
    return principal
