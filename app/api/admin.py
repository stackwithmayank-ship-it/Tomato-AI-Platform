# Control-plane admin API endpoints for managing the Tomato AI Platform.
# Handles teams, API keys, routing/budget policies, model prices, versioned prompts,
# evaluation datasets and runs, request trace search/pagination, shadow reports,
# and aggregated 24-hour overview statistics for the dashboard.

from datetime import datetime, timedelta
from typing import Literal

from math import ceil

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import Principal, manager, new_key, platform
from app.core.errors import GatewayError
from app.db.models import (ApiKey, EvalDataset, EvalRun, ModelPrice, Prompt, PromptAlias, PromptAuditEvent,
                           PromptVersion, RequestRecord, ShadowResult, Team, TeamPolicy, now)

router = APIRouter(prefix="/admin")
Alias = Literal["development", "staging", "production"]


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class KeyIn(BaseModel):
    role: Literal["inference", "admin"] = "inference"
    rpm: int | None = Field(None, ge=0)


class PolicyIn(BaseModel):
    strategy: Literal["cheapest", "fastest", "quality"] = "quality"
    daily_inr: float | None = Field(None, ge=0)
    monthly_inr: float | None = Field(None, ge=0)
    monthly_tokens: int | None = Field(None, ge=0)
    action: Literal["block", "downgrade"] = "block"
    cheaper_alias: str | None = None
    warn_ratio: float = Field(0.8, gt=0, le=1)
    blocked_topics: list[str] = Field(default_factory=list)
    cache_threshold: float | None = Field(None, ge=0, le=1)
    cache_ttl: int | None = Field(None, ge=0)
    shadow_alias: str | None = None
    shadow_percent: int = Field(0, ge=0, le=100)


class PriceIn(BaseModel):
    provider: str
    model: str
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)
    effective_from: datetime | None = None


class PromptIn(BaseModel):
    team_id: int
    key: str = Field(pattern=r"^[a-z0-9-]{1,80}$")
    description: str = Field("", max_length=300)


class PromptUpdateIn(BaseModel):
    description: str = Field("", max_length=300)


class VersionIn(BaseModel):
    content: str = Field(min_length=1, max_length=20_000)
    note: str = Field("", max_length=300)


class PointIn(BaseModel):
    version: int
    alias: Alias = "production"


# Persist one or more ORM rows and translate unique/foreign-key errors into 409 conflicts.
async def save(db, *rows):
    db.add_all(rows)
    try:
        await db.commit()
    except IntegrityError:
        raise GatewayError(409, "conflict", "Already exists or referenced row is missing") from None


# Format an audit actor label for platform admins or team-scoped admins.
def actor(p: Principal) -> str:
    return "platform" if p.team_id is None else f"team-{p.team_id}"


# Create a new product team (platform admin only).
@router.post("/teams", status_code=201, dependencies=[Depends(platform)])
async def create_team(body: TeamIn, request: Request):
    async with request.app.state.sessions() as db:
        team = Team(name=body.name)
        await save(db, team)
        return {"id": team.id, "name": team.name}


# Generate and store a new API key for a team, returning the raw secret once.
@router.post("/teams/{team_id}/keys", status_code=201, dependencies=[Depends(platform)])
async def create_key(team_id: int, body: KeyIn, request: Request):
    raw, digest = new_key()
    async with request.app.state.sessions() as db:
        if not await db.get(Team, team_id):
            raise GatewayError(404, "not_found", "Team not found")
        key = ApiKey(team_id=team_id, key_hash=digest, role=body.role, rpm=body.rpm)
        await save(db, key)
        return {"id": key.id, "api_key": raw, "note": "Shown once"}


# Mark an existing team API key as revoked so future requests using it are rejected.
@router.post("/teams/{team_id}/keys/{key_id}/revoke", dependencies=[Depends(platform)])
async def revoke(team_id: int, key_id: int, request: Request):
    async with request.app.state.sessions() as db:
        key = await db.get(ApiKey, key_id)
        if not key or key.team_id != team_id:
            raise GatewayError(404, "not_found", "Key not found")
        key.revoked = True
        await db.commit()
    return {"revoked": True}


# Convert a TeamPolicy ORM row into JSON-friendly fields with micro-USD converted to INR.
def serialize_policy(pol: TeamPolicy, rate: float) -> dict:
    inr = lambda micro: None if micro is None else round(micro / 1e6 * rate, 4)
    return {
        "team_id": pol.team_id,
        "strategy": pol.strategy,
        "daily_inr": inr(pol.daily_micro_usd),
        "monthly_inr": inr(pol.monthly_micro_usd),
        "monthly_tokens": pol.monthly_tokens,
        "action": pol.action,
        "cheaper_alias": pol.cheaper_alias,
        "warn_ratio": pol.warn_ratio,
        "blocked_topics": pol.blocked_topics or [],
        "cache_threshold": pol.cache_threshold,
        "cache_ttl": pol.cache_ttl,
        "shadow_alias": pol.shadow_alias,
        "shadow_percent": pol.shadow_percent,
    }


# Fetch a team's saved routing, budget, safety, and shadow policy.
@router.get("/teams/{team_id}/policy")
async def get_policy(team_id: int, request: Request, p: Principal = Depends(manager)):
    p.require(team_id)
    async with request.app.state.sessions() as db:
        pol = await db.get(TeamPolicy, team_id)
    if not pol:
        raise GatewayError(404, "not_found", "Policy not found")
    return serialize_policy(pol, request.app.state.settings.usd_inr)


# Create or update the single policy belonging to a team (converting INR budgets to micro-USD).
@router.put("/teams/{team_id}/policy", dependencies=[Depends(platform)])
async def set_policy(team_id: int, body: PolicyIn, request: Request):
    for alias in (body.cheaper_alias, body.shadow_alias):
        if alias and alias not in request.app.state.router.routes:
            raise GatewayError(400, "unknown_model", "Unknown route alias")
    rate = request.app.state.settings.usd_inr
    micro = lambda inr: None if inr is None else int(inr / rate * 1e6)
    async with request.app.state.sessions() as db:
        await db.merge(TeamPolicy(team_id=team_id, daily_micro_usd=micro(body.daily_inr),
                                  monthly_micro_usd=micro(body.monthly_inr),
                                  **body.model_dump(exclude={"daily_inr", "monthly_inr"})))
        await save(db)
    return {"saved": True}


# Delete a team's saved policy so the team reverts to default gateway settings.
@router.delete("/teams/{team_id}/policy", dependencies=[Depends(platform)])
async def delete_policy(team_id: int, request: Request):
    async with request.app.state.sessions() as db:
        pol = await db.get(TeamPolicy, team_id)
        if not pol:
            raise GatewayError(404, "not_found", "Policy not found")
        await db.delete(pol)
        await db.commit()
    return {"deleted": True, "team_id": team_id}


# Return a team's configured limits alongside current Redis daily/monthly spend and token usage.
@router.get("/teams/{team_id}/budget")
async def get_budget(team_id: int, request: Request, p: Principal = Depends(manager)):
    p.require(team_id)
    policy = await request.app.state.gateway.policy(team_id)
    day, month, tokens = await request.app.state.gateway.budget.spent(team_id)
    rate = request.app.state.settings.usd_inr
    inr = lambda micro: None if micro is None else round(micro / 1e6 * rate, 4)
    return {"daily_limit_inr": inr(policy.daily_micro_usd), "monthly_limit_inr": inr(policy.monthly_micro_usd),
            "monthly_token_limit": policy.monthly_tokens, "spent_today_inr": inr(day),
            "spent_month_inr": inr(month), "tokens_month": tokens,
            "note": "Spend counters run only for limits that are set"}


# Aggregate a team's request counts, tokens, and estimated INR cost grouped by provider and model.
@router.get("/teams/{team_id}/usage")
async def usage(team_id: int, request: Request, since: datetime | None = None, p: Principal = Depends(manager)):
    p.require(team_id)
    r = RequestRecord
    since = since or now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    q = (select(r.provider, r.model, func.count(), func.sum(r.input_tokens), func.sum(r.output_tokens),
                func.sum(r.cost_micro_usd)).where(r.team_id == team_id, r.created_at >= since)
         .group_by(r.provider, r.model))
    async with request.app.state.sessions() as db:
        rows = (await db.execute(q)).all()
    return {"team_id": team_id, "note": "Estimated costs, not provider invoices", "rows": [
        {"provider": a, "model": b, "requests": c, "input_tokens": int(d), "output_tokens": int(e),
         "estimated_cost_inr": round(int(f) / 1e6 * request.app.state.settings.usd_inr, 4)} for a, b, c, d, e, f in rows]}


# Record a model's input/output token pricing in USD per million tokens.
@router.post("/prices", status_code=201, dependencies=[Depends(platform)])
async def add_price(body: PriceIn, request: Request):
    async with request.app.state.sessions() as db:
        await save(db, ModelPrice(**body.model_dump(exclude={"effective_from"}),
                                  effective_from=body.effective_from or now()))
    return {"saved": True}


# Load a prompt by ID and verify the caller has access to that prompt's team.
async def owned(db, prompt_id: int, p: Principal) -> Prompt:
    prompt = await db.get(Prompt, prompt_id)
    if not prompt or (p.team_id is not None and prompt.team_id != p.team_id):
        raise GatewayError(404, "not_found", "Prompt not found")
    return prompt


# Create a new named prompt entry for a team.
@router.post("/prompts", status_code=201)
async def create_prompt(body: PromptIn, request: Request, p: Principal = Depends(manager)):
    p.require(body.team_id)
    async with request.app.state.sessions() as db:
        prompt = Prompt(**body.model_dump())
        await save(db, prompt)
        return {"id": prompt.id}


# Update a prompt's description metadata.
@router.put("/prompts/{prompt_id}")
async def update_prompt(prompt_id: int, body: PromptUpdateIn, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        prompt = await owned(db, prompt_id, p)
        prompt.description = body.description
        await save(db, prompt)
        return {"id": prompt.id, "key": prompt.key, "description": prompt.description}


# Delete a prompt and all its versions/aliases/audit events unless an active eval run uses it.
@router.delete("/prompts/{prompt_id}")
async def delete_prompt(prompt_id: int, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        prompt = await owned(db, prompt_id, p)
        active = await db.scalars(select(EvalRun).where(
            EvalRun.team_id == prompt.team_id, EvalRun.status.in_(("queued", "running"))))
        for r in active:
            keys = {r.config.get("prompt_key")} | {t.get("prompt_key") for t in r.config.get("prompts", [])}
            if prompt.key in keys:
                raise GatewayError(409, "conflict", "Cannot delete a prompt while an eval run is queued or running")
        await db.execute(delete(PromptAlias).where(PromptAlias.prompt_id == prompt_id))
        await db.execute(delete(PromptAuditEvent).where(PromptAuditEvent.prompt_id == prompt_id))
        await db.execute(delete(PromptVersion).where(PromptVersion.prompt_id == prompt_id))
        await db.delete(prompt)
        await db.commit()
    return {"deleted": True, "id": prompt_id}


# Append a new draft version to a prompt and log a creation audit event.
@router.post("/prompts/{prompt_id}/versions", status_code=201)
async def add_version(prompt_id: int, body: VersionIn, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        await owned(db, prompt_id, p)
        last = await db.scalar(select(func.max(PromptVersion.version)).where(PromptVersion.prompt_id == prompt_id))
        version = (last or 0) + 1  # unique constraint turns a race into 409
        await save(db, PromptVersion(prompt_id=prompt_id, version=version, author=actor(p), **body.model_dump()),
                   PromptAuditEvent(prompt_id=prompt_id, action="create", version=version, actor=actor(p)))
    return {"version": version, "status": "draft"}


# Edit an existing prompt version's text and note, recording an audit event.
@router.put("/prompts/{prompt_id}/versions/{version}")
async def update_version(prompt_id: int, version: int, body: VersionIn, request: Request,
                         p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        await owned(db, prompt_id, p)
        row = await db.scalar(select(PromptVersion).where(PromptVersion.prompt_id == prompt_id,
                                                          PromptVersion.version == version))
        if not row:
            raise GatewayError(404, "not_found", "Version not found")
        row.content = body.content
        row.note = body.note
        await save(db, PromptAuditEvent(prompt_id=prompt_id, action="edit", version=version, actor=actor(p)))
        return {"version": row.version, "published": row.published, "content": row.content, "note": row.note}


# Point a prompt alias (development/staging/production) to a version for publish or rollback.
async def point(request, prompt_id: int, body: PointIn, p: Principal, action: str):
    async with request.app.state.sessions() as db:
        await owned(db, prompt_id, p)
        row = await db.scalar(select(PromptVersion).where(PromptVersion.prompt_id == prompt_id,
                                                          PromptVersion.version == body.version))
        if not row:
            raise GatewayError(404, "not_found", "Version not found")
        current = await db.get(PromptAlias, (prompt_id, body.alias))
        if action == "rollback" and (not row.published or not current or body.version >= current.version):
            raise GatewayError(409, "conflict", "Rollback needs an earlier published version")
        row.published = True
        await db.merge(PromptAlias(prompt_id=prompt_id, alias=body.alias, version=body.version))
        await save(db, PromptAuditEvent(prompt_id=prompt_id, action=action, version=body.version,
                                        alias=body.alias, actor=actor(p)))
    return {"alias": body.alias, "version": body.version}


# Publish a prompt version to an alias so live gateway requests start using it.
@router.post("/prompts/{prompt_id}/publish")
async def publish(prompt_id: int, body: PointIn, request: Request, p: Principal = Depends(manager)):
    return await point(request, prompt_id, body, p, "publish")


# Roll back a prompt alias to an earlier published version.
@router.post("/prompts/{prompt_id}/rollback")
async def rollback(prompt_id: int, body: PointIn, request: Request, p: Principal = Depends(manager)):
    return await point(request, prompt_id, body, p, "rollback")


# Return all versions, active aliases, and audit events for a prompt.
@router.get("/prompts/{prompt_id}/history")
async def history(prompt_id: int, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        prompt = await owned(db, prompt_id, p)
        versions = await db.scalars(select(PromptVersion).where(PromptVersion.prompt_id == prompt_id).order_by(PromptVersion.version))
        aliases = await db.scalars(select(PromptAlias).where(PromptAlias.prompt_id == prompt_id))
        events = await db.scalars(select(PromptAuditEvent).where(PromptAuditEvent.prompt_id == prompt_id).order_by(PromptAuditEvent.id))
        return {"id": prompt.id, "key": prompt.key, "description": prompt.description,
                "versions": [{"version": v.version, "content": v.content, "published": v.published,
                              "author": v.author, "note": v.note, "created_at": v.created_at} for v in versions],
                "aliases": {a.alias: a.version for a in aliases},
                "events": [{"action": e.action, "version": e.version, "alias": e.alias, "actor": e.actor,
                            "at": e.created_at} for e in events]}


# List paginated request metadata with optional team, status, provider, cache, model, and search filters.
@router.get("/requests")
async def list_requests(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    team_id: int | None = None,
    status: str | None = None,
    provider: str | None = None,
    cache: str | None = None,
    fallback: bool | None = None,
    model: str | None = None,
    q: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    p: Principal = Depends(manager),
):
    if team_id is not None:
        p.require(team_id)
    r = RequestRecord
    base_scope = []
    if p.team_id is not None:
        base_scope.append(r.team_id == p.team_id)
    elif team_id is not None:
        base_scope.append(r.team_id == team_id)

    filters = list(base_scope)
    if status:
        filters.append(r.status == status)
    if provider == "none":
        filters.append(r.provider.is_(None))
    elif provider:
        filters.append(r.provider == provider)
    if cache:
        filters.append(r.cache == cache)
    if fallback is not None:
        filters.append(r.fallback.is_(fallback))
    if model:
        filters.append(r.alias == model)
    if q:
        needle = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if needle:
            filters.append(r.request_id.ilike(f"%{needle}%", escape="\\"))
    if since is not None:
        filters.append(r.created_at >= since)
    if until is not None:
        filters.append(r.created_at <= until)

    rate = request.app.state.settings.usd_inr / 1e6
    async with request.app.state.sessions() as db:
        total = int(await db.scalar(select(func.count()).select_from(r).where(*filters)) or 0)
        pages = max(1, ceil(total / page_size))
        page = min(page, pages)
        rows = await db.scalars(
            select(r).where(*filters).order_by(r.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        )
        items = [
            {
                "id": x.id,
                "request_id": x.request_id,
                "team_id": x.team_id,
                "status": x.status,
                "alias": x.alias,
                "provider": x.provider,
                "cache": x.cache,
                "fallback": x.fallback,
                "duration_ms": x.duration_ms,
                "cost_inr": round(x.cost_micro_usd * rate, 6),
                "created_at": x.created_at,
            }
            for x in rows
        ]
        statuses = sorted(v for v in await db.scalars(select(r.status).where(*base_scope).distinct()) if v)
        providers = sorted(v for v in await db.scalars(select(r.provider).where(*base_scope).distinct()) if v)
        models = sorted(v for v in await db.scalars(select(r.alias).where(*base_scope).distinct()) if v)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "filters": {"statuses": statuses, "providers": providers, "models": models},
    }


# Return the full span-by-span trace metadata for a single request ID.
@router.get("/requests/{request_id}/trace")
async def get_trace(request_id: str, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        rec = await db.scalar(select(RequestRecord).where(RequestRecord.request_id == request_id))
    if not rec or (p.team_id is not None and rec.team_id != p.team_id):
        raise GatewayError(404, "not_found", "Request not found")
    return {c.name: getattr(rec, c.name) for c in RequestRecord.__table__.columns if c.name != "id"}


class DatasetIn(BaseModel):
    team_id: int
    name: str = Field(min_length=1, max_length=80)
    examples: list[dict] = Field(min_length=1, max_length=200)


class DatasetUpdateIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    examples: list[dict] = Field(min_length=1, max_length=200)


class PromptTargetIn(BaseModel):
    prompt_key: str = Field(pattern=r"^[a-z0-9-]{1,80}$")
    versions: list[int] = Field(min_length=1, max_length=5)


class RunIn(BaseModel):
    dataset_id: int
    prompt_key: str | None = None
    versions: list[int] | None = Field(None, min_length=1, max_length=5)
    prompts: list[PromptTargetIn] | None = Field(None, min_length=1, max_length=10)
    models: list[str] = Field(min_length=1, max_length=4)


# Validate that every evaluation example includes id, input, and contains or equals criteria.
def validate_examples(examples: list[dict]) -> None:
    if any("id" not in e or "input" not in e or not ({"contains", "equals"} & set(e)) for e in examples):
        raise GatewayError(400, "invalid_request", "Each example needs id, input and contains or equals")


# Create a new evaluation dataset for a team.
@router.post("/evaluations/datasets", status_code=201)
async def add_dataset(body: DatasetIn, request: Request, p: Principal = Depends(manager)):
    p.require(body.team_id)
    validate_examples(body.examples)
    async with request.app.state.sessions() as db:
        row = EvalDataset(**body.model_dump())
        await save(db, row)
        return {"id": row.id}


# Fetch a single evaluation dataset and its examples.
@router.get("/evaluations/datasets/{dataset_id}")
async def get_dataset(dataset_id: int, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        dataset = await db.get(EvalDataset, dataset_id)
    if not dataset or (p.team_id is not None and dataset.team_id != p.team_id):
        raise GatewayError(404, "not_found", "Dataset not found")
    return {"id": dataset.id, "team_id": dataset.team_id, "name": dataset.name, "examples": dataset.examples}


# Update an evaluation dataset's name and question examples.
@router.put("/evaluations/datasets/{dataset_id}")
async def update_dataset(dataset_id: int, body: DatasetUpdateIn, request: Request, p: Principal = Depends(manager)):
    validate_examples(body.examples)
    async with request.app.state.sessions() as db:
        dataset = await db.get(EvalDataset, dataset_id)
        if not dataset or (p.team_id is not None and dataset.team_id != p.team_id):
            raise GatewayError(404, "not_found", "Dataset not found")
        dataset.name = body.name
        dataset.examples = body.examples
        await save(db, dataset)
        return {"id": dataset.id, "team_id": dataset.team_id, "name": dataset.name, "examples": dataset.examples}


# Delete an evaluation dataset unless an active eval run currently references it.
@router.delete("/evaluations/datasets/{dataset_id}")
async def delete_dataset(dataset_id: int, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        dataset = await db.get(EvalDataset, dataset_id)
        if not dataset or (p.team_id is not None and dataset.team_id != p.team_id):
            raise GatewayError(404, "not_found", "Dataset not found")
        active = await db.scalars(select(EvalRun).where(
            EvalRun.team_id == dataset.team_id, EvalRun.status.in_(("queued", "running"))))
        if any(r.config.get("dataset_id") == dataset_id for r in active):
            raise GatewayError(409, "conflict", "Cannot delete a dataset while an eval run is queued or running")
        await db.delete(dataset)
        await db.commit()
    return {"deleted": True, "id": dataset_id}


# Validate prompt targets and enqueue a new evaluation job onto the Redis worker queue.
@router.post("/evaluations/runs", status_code=202)
async def start_run(body: RunIn, request: Request, p: Principal = Depends(manager)):
    if body.prompts:
        targets = body.prompts
    elif body.prompt_key and body.versions:
        targets = [PromptTargetIn(prompt_key=body.prompt_key, versions=body.versions)]
    else:
        raise GatewayError(400, "invalid_request", "Provide prompts or prompt_key with versions")
    async with request.app.state.sessions() as db:
        dataset = await db.get(EvalDataset, body.dataset_id)
        if not dataset or (p.team_id is not None and dataset.team_id != p.team_id):
            raise GatewayError(404, "not_found", "Dataset not found")
        for target in targets:
            prompt = await db.scalar(select(Prompt).where(Prompt.team_id == dataset.team_id,
                                                          Prompt.key == target.prompt_key))
            if not prompt:
                raise GatewayError(400, "invalid_request",
                                   f"That prompt does not belong to the dataset's team: {target.prompt_key}")
            live = await db.scalars(select(PromptVersion.version).where(
                PromptVersion.prompt_id == prompt.id, PromptVersion.published,
                PromptVersion.version.in_(target.versions)))
            missing = sorted(set(target.versions) - set(live))
            if missing:
                raise GatewayError(400, "invalid_request",
                                   f"Versions not published yet for {target.prompt_key}: {missing}")
        config = {"dataset_id": body.dataset_id, "prompts": [t.model_dump() for t in targets], "models": body.models}
        if len(targets) == 1:
            config.update(prompt_key=targets[0].prompt_key, versions=targets[0].versions)
        run = EvalRun(team_id=dataset.team_id, config=config)
        await save(db, run)
    await request.app.state.redis.rpush("eval-jobs", run.id)
    return {"run_id": run.id, "status": "queued"}


# Return the status, configuration, summary metrics, and per-example results of an evaluation run.
@router.get("/evaluations/runs/{run_id}")
async def get_run(run_id: int, request: Request, p: Principal = Depends(manager)):
    async with request.app.state.sessions() as db:
        run = await db.get(EvalRun, run_id)
    if not run or (p.team_id is not None and run.team_id != p.team_id):
        raise GatewayError(404, "not_found", "Run not found")
    return {"status": run.status, "config": run.config, "summary": run.summary, "results": run.results}


# Summarize primary vs candidate shadow-traffic latency, cost, and answer similarity for a team.
@router.get("/shadow/report")
async def shadow_report(team_id: int, request: Request, p: Principal = Depends(manager)):
    p.require(team_id)
    async with request.app.state.sessions() as db:
        rows = [r.data for r in await db.scalars(select(ShadowResult).where(ShadowResult.team_id == team_id)
                                                  .order_by(ShadowResult.id.desc()).limit(1000))]
    ok = [r for r in rows if not r["error"]]
    mean = lambda values: round(sum(values) / len(values), 3) if values else None
    rate = request.app.state.settings.usd_inr / 1e6
    side = lambda k: {"model": ok[0][k]["model"] if ok else None, "avg_ms": mean([r[k]["ms"] for r in ok]),
                      "total_cost_inr": round(sum(r[k]["cost_micro_usd"] for r in ok) * rate, 6)}
    return {"samples": len(rows), "errors": len(rows) - len(ok), "primary": side("primary"),
            "candidate": side("candidate"), "avg_answer_similarity": mean([r["similarity"] for r in ok])}


# Compute the value at quantile q (0..1) from a list of numbers.
def percentile(values: list, q: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else 0


# Return all dashboard collections, provider health states, and 24-hour analytics summaries.
@router.get("/overview", dependencies=[Depends(platform)])
async def overview(request: Request):
    """Everything the dashboard shows. Never includes key hashes or prompt text."""
    state = request.app.state
    rate = state.settings.usd_inr / 1e6
    async with state.sessions() as db:
        # Helper to fetch recent rows from a model table as plain dictionaries.
        async def rows(model, *fields, limit=100):
            found = await db.scalars(select(model).order_by(model.id.desc()).limit(limit))
            return [{f: getattr(x, f) for f in ("id", *fields)} for x in found]
        data = {"teams": await rows(Team, "name", limit=200),
                "keys": await rows(ApiKey, "team_id", "role", "revoked", "rpm"),
                "prompts": await rows(Prompt, "team_id", "key", "description"),
                "datasets": await rows(EvalDataset, "team_id", "name"),
                "runs": await rows(EvalRun, "team_id", "status", limit=20),
                "requests": await rows(RequestRecord, "request_id", "team_id", "status", "alias", "provider",
                                       "cache", "fallback", "duration_ms", "cost_micro_usd", limit=50)}
        raw_policies = await db.scalars(select(TeamPolicy).order_by(TeamPolicy.team_id))
        data["policies"] = [serialize_policy(pol, state.settings.usd_inr) for pol in raw_policies]
        r = RequestRecord
        cutoff = now() - timedelta(days=1)
        recent = (await db.execute(
            select(r.team_id, r.status, r.alias, r.provider, r.duration_ms,
                   r.input_tokens, r.output_tokens, r.cost_micro_usd, r.cache, r.fallback, r.created_at)
            .where(r.created_at >= cutoff)
            .order_by(r.id.desc()).limit(20_000))).all()
    for row in data["requests"]:
        row["cost_inr"] = round(row.pop("cost_micro_usd") * rate, 6)
    spend, team_reqs = {}, {}
    prov_acc, status_acc, model_acc = {}, {}, {}
    current_hour = now().replace(minute=0, second=0, microsecond=0)
    buckets = {
        (current_hour - timedelta(hours=i)): {"ok": 0, "errors": 0}
        for i in range(23, -1, -1)
    }
    in_tok = out_tok = 0
    for row in recent:
        spend[row.team_id] = spend.get(row.team_id, 0) + row.cost_micro_usd * rate
        team_reqs[row.team_id] = team_reqs.get(row.team_id, 0) + 1
        in_tok += row.input_tokens
        out_tok += row.output_tokens
        status_acc[row.status] = status_acc.get(row.status, 0) + 1
        model_entry = model_acc.setdefault(row.alias, {"requests": 0, "cost": 0.0})
        model_entry["requests"] += 1
        model_entry["cost"] += row.cost_micro_usd * rate
        pkey = row.provider or "none"
        pe = prov_acc.setdefault(pkey, {"requests": 0, "errors": 0, "ms": [], "cost": 0.0, "tokens": 0})
        pe["requests"] += 1
        if row.status != "ok":
            pe["errors"] += 1
        pe["ms"].append(row.duration_ms)
        pe["cost"] += row.cost_micro_usd * rate
        pe["tokens"] += row.input_tokens + row.output_tokens
        if row.created_at is not None:
            ts = row.created_at.replace(minute=0, second=0, microsecond=0)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=current_hour.tzinfo)
            if ts in buckets:
                buckets[ts]["ok" if row.status == "ok" else "errors"] += 1

    looked = [x for x in recent if x.cache != "off"]
    error_count = sum(x.status != "ok" for x in recent)
    data["stats"] = {
        "requests": len(recent),
        "error_count": error_count,
        "p50_ms": percentile([x.duration_ms for x in recent], .5),
        "p95_ms": percentile([x.duration_ms for x in recent], .95),
        "error_rate": error_count / max(1, len(recent)),
        "cache_hits": sum(x.cache == "hit" for x in looked),
        "cache_looked": len(looked),
        "cache_hit_rate": sum(x.cache == "hit" for x in looked) / max(1, len(looked)),
        "fallbacks": sum(x.fallback for x in recent),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "total_spend_inr": round(sum(spend.values()), 4),
        "spend_inr": {str(k): round(v, 4) for k, v in spend.items()},
        "team_requests": {str(k): v for k, v in team_reqs.items()},
        "by_provider": sorted([
            {"provider": k, "requests": v["requests"], "errors": v["errors"],
             "p50_ms": percentile(v["ms"], .5), "cost_inr": round(v["cost"], 4), "tokens": v["tokens"]}
            for k, v in prov_acc.items()
        ], key=lambda x: -x["requests"]),
        "by_status": sorted(
            [{"status": k, "count": v} for k, v in status_acc.items()],
            key=lambda x: -x["count"]),
        "by_model": sorted(
            [{"model": k, "requests": v["requests"], "cost_inr": round(v["cost"], 4)}
             for k, v in model_acc.items()],
            key=lambda x: -x["requests"]),
        "hourly": [
            {"hour": ts.strftime("%H:%M"), "ts": ts.isoformat(), "ok": v["ok"], "errors": v["errors"]}
            for ts, v in buckets.items()
        ],
    }
    try:
        shared = {k.decode(): v.decode() for k, v in (await state.redis.hgetall("breakers")).items()}
    except Exception:
        shared = {}
    data["providers"] = {n: shared.get(n, b.state) for n, b in state.router.breakers.items()}
    data["models"] = list(state.router.routes)
    return data
