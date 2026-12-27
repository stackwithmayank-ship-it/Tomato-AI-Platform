# SQLAlchemy ORM models defining all PostgreSQL database tables.
# Includes teams, API keys, request trace records, model prices, team policies,
# budget events, versioned prompts, evaluation datasets/runs, and shadow results.

from datetime import datetime, timezone
from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


# Return the current UTC timestamp with timezone info for default column values.
def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), dict: JSON, list: JSON}


class Row:
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Team(Row, Base):
    __tablename__ = "teams"
    name: Mapped[str] = mapped_column(String(100), unique=True)
    active: Mapped[bool] = mapped_column(default=True)


class ApiKey(Row, Base):
    __tablename__ = "api_keys"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(20), default="inference")
    revoked: Mapped[bool] = mapped_column(default=False)
    rpm: Mapped[int | None]


class RequestRecord(Row, Base):
    """Safe metadata only. Never add prompt or response text."""
    __tablename__ = "request_records"
    request_id: Mapped[str] = mapped_column(String(36), unique=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    status: Mapped[str] = mapped_column(String(40))
    alias: Mapped[str] = mapped_column(String(50))
    provider: Mapped[str | None] = mapped_column(String(20))
    model: Mapped[str | None] = mapped_column(String(100))
    prompt_ref: Mapped[str | None] = mapped_column(String(150))
    cache: Mapped[str] = mapped_column(String(10))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0)
    estimated: Mapped[bool] = mapped_column(default=False)
    duration_ms: Mapped[int] = mapped_column(default=0)
    overhead_ms: Mapped[int] = mapped_column(default=0)
    fallback: Mapped[bool] = mapped_column(default=False)
    spans: Mapped[list] = mapped_column(default=list)


class ModelPrice(Row, Base):
    __tablename__ = "model_prices"
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(100))
    input_usd_per_mtok: Mapped[float]
    output_usd_per_mtok: Mapped[float]
    effective_from: Mapped[datetime]


class TeamPolicy(Base):
    """Budgets and routing for one team. Empty limit = unlimited."""
    __tablename__ = "team_policies"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(10), default="quality")
    daily_micro_usd: Mapped[int | None] = mapped_column(BigInteger)
    monthly_micro_usd: Mapped[int | None] = mapped_column(BigInteger)
    monthly_tokens: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(10), default="block")
    cheaper_alias: Mapped[str | None] = mapped_column(String(50))
    warn_ratio: Mapped[float] = mapped_column(default=0.8)
    blocked_topics: Mapped[list] = mapped_column(default=list)
    cache_threshold: Mapped[float | None]
    cache_ttl: Mapped[int | None]
    shadow_alias: Mapped[str | None] = mapped_column(String(50))
    shadow_percent: Mapped[int] = mapped_column(default=0)


class BudgetEvent(Row, Base):
    __tablename__ = "budget_events"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    kind: Mapped[str] = mapped_column(String(20))
    request_id: Mapped[str] = mapped_column(String(36))


class Prompt(Row, Base):
    __tablename__ = "prompts"
    __table_args__ = (UniqueConstraint("team_id", "key"),)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    key: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(300), default="")


class PromptVersion(Row, Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("prompt_id", "version"),)
    prompt_id: Mapped[int] = mapped_column(ForeignKey("prompts.id"))
    version: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(String(300), default="")
    published: Mapped[bool] = mapped_column(default=False)


class PromptAlias(Base):
    __tablename__ = "prompt_aliases"
    prompt_id: Mapped[int] = mapped_column(ForeignKey("prompts.id"), primary_key=True)
    alias: Mapped[str] = mapped_column(String(20), primary_key=True)
    version: Mapped[int]


class PromptAuditEvent(Row, Base):
    __tablename__ = "prompt_audit_events"
    prompt_id: Mapped[int] = mapped_column(ForeignKey("prompts.id"))
    action: Mapped[str] = mapped_column(String(20))
    version: Mapped[int]
    alias: Mapped[str | None] = mapped_column(String(20))
    actor: Mapped[str] = mapped_column(String(80))


class EvalDataset(Row, Base):
    __tablename__ = "eval_datasets"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    name: Mapped[str] = mapped_column(String(80))
    examples: Mapped[list]


class EvalRun(Row, Base):
    __tablename__ = "eval_runs"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    status: Mapped[str] = mapped_column(String(10), default="queued")
    config: Mapped[dict]
    summary: Mapped[list] = mapped_column(default=list)
    results: Mapped[list] = mapped_column(default=list)


class ShadowResult(Row, Base):
    __tablename__ = "shadow_results"
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(36))
    data: Mapped[dict]  # numbers and model names only, never text
