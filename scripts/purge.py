# Scheduled cleanup script to prune old request trace records from PostgreSQL.
# Deletes RequestRecord rows older than N days (default 30) to keep database size bounded.
import asyncio
import sys
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, ".")
from app.core.config import get_settings  # noqa: E402
from app.db.models import RequestRecord, now  # noqa: E402


# Connect to PostgreSQL and delete RequestRecord rows older than the retention window.
async def main(days: int) -> None:
    engine = create_async_engine(get_settings().database_url.get_secret_value())
    async with engine.begin() as conn:
        r = await conn.execute(delete(RequestRecord).where(RequestRecord.created_at < now() - timedelta(days=days)))
    print(f"deleted {r.rowcount}")
    await engine.dispose()


asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 30))
