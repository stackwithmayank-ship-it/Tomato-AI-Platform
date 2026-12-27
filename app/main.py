# FastAPI application factory and HTTP server entry point.
# Initializes database, Redis, provider routers, and gateway services on startup,
# attaches request-size/logging/error middleware, and mounts gateway or control routes
# plus the static admin dashboard depending on the SERVICE setting.

import asyncio
import time
import uuid
from pathlib import Path

import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from fastapi.exceptions import RequestValidationError
from app.api import admin, health, routes
from app.core.errors import GatewayError
from app.gateway.cache import Embedder
from app.gateway.routing import Router, load_routes
from app.gateway.service import Gateway
from app.providers.adapters import build_providers
from app.core.config import Settings, get_settings
from app.core.logging import setup_logging


# Build a uniform OpenAI-style JSON error response for HTTP error handlers.
def error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    kind = "server_error" if status >= 500 else "invalid_request_error"
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status, headers)


# Create and configure the FastAPI application instance for gateway, control, or both.
def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    log = setup_logging(settings.log_level)

    # Manage startup creation and graceful shutdown of DB, Redis, HTTP client, and background tasks.
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
        app.state.sessions = async_sessionmaker(app.state.engine, expire_on_commit=False)
        app.state.redis = Redis.from_url(settings.redis_url.get_secret_value(),
                                         socket_timeout=1, socket_connect_timeout=1)
        client = httpx.AsyncClient(timeout=settings.provider_timeout)
        providers, models = build_providers(settings, client)
        app.state.router = Router(settings, providers, models, load_routes(settings.routes_file))
        app.state.gateway = Gateway(settings, app.state.sessions, app.state.redis, app.state.router,
                                    Embedder(settings, client))
        yield
        await asyncio.gather(*list(app.state.gateway.tasks), return_exceptions=True)
        await client.aclose()
        await app.state.redis.aclose()
        await app.state.engine.dispose()

    app = FastAPI(title="Tomato AI Platform", lifespan=lifespan)
    app.state.settings = settings

    # Assign a request ID, enforce max body size, catch unhandled errors, and log safe request timing.
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = str(uuid.uuid4())  # server-generated, so client data never reaches logs
        start = time.perf_counter()
        request.state.request_id = rid
        try:
            size, chunks = 0, []
            async for chunk in request.stream():
                size += len(chunk)
                if size > settings.max_body_bytes:
                    break
                chunks.append(chunk)
            if size > settings.max_body_bytes:
                response = error(413, "request_too_large", "Request body too large")
            else:
                request._body = b"".join(chunks)  # replayed to the route by Starlette
                response = await call_next(request)
        except Exception as exc:
            log.error("unhandled_error", extra={"safe": {"request_id": rid, "error_type": type(exc).__name__}})
            response = error(500, "internal_error", "Internal error")
        response.headers["X-Request-ID"] = rid
        route = request.scope.get("route")
        log.info("request", extra={"safe": {
            "request_id": rid, "method": request.method,
            "route": getattr(route, "path", "unmatched"), "status": response.status_code,
            "duration_ms": round((time.perf_counter() - start) * 1000, 2)}})
        return response

    # Convert raised GatewayError exceptions into structured JSON error responses.
    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, exc: GatewayError):
        return error(exc.status, exc.code, exc.message, exc.headers)

    # Convert Pydantic validation errors into safe 400 responses listing only field names.
    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        # field names only: never echo submitted values
        fields = sorted({str(e["loc"][1]) for e in exc.errors()
                         if len(e["loc"]) > 1 and e["type"] != "extra_forbidden"})
        return error(400, "invalid_request", f"Invalid or unsupported fields: {', '.join(fields) or 'body'}")

    app.include_router(health.router)
    if settings.service in ("all", "gateway"):
        app.include_router(routes.router)
        if settings.enable_eval_hooks:
            app.include_router(routes.hooks)
    if settings.service in ("all", "control"):
        app.include_router(admin.router)
        if settings.service == "control":
            app.include_router(routes.proxy)
        static = Path(__file__).parent / "static"
        app.mount("/static", StaticFiles(directory=static), name="static")

        # Serve the single-page admin dashboard HTML with a strict Content-Security-Policy header.
        @app.get("/", include_in_schema=False)
        async def dashboard():
            return FileResponse(static / "index.html", headers={
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'"})
    return app
