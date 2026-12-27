# Alembic migration environment script for the Tomato AI Platform.
# Connects Alembic to the SQLAlchemy Base metadata and runs database migrations
# asynchronously against the configured PostgreSQL database URL.

import asyncio
from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from app.core.config import get_settings
from app.db.models import Base

url = get_settings().database_url.get_secret_value()


# Configure Alembic context with model metadata and apply migration scripts.
def run(connection=None) -> None:
    options = {"connection": connection} if connection else {"url": url, "literal_binds": True}
    context.configure(target_metadata=Base.metadata, **options)
    with context.begin_transaction():
        context.run_migrations()


# Open an async database connection and run pending Alembic migrations inside it.
async def online() -> None:
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        await conn.run_sync(run)
    await engine.dispose()


if context.is_offline_mode():
    run()
else:
    asyncio.run(online())
