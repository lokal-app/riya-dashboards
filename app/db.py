"""asyncpg pool + schema bootstrap."""
import contextvars
from pathlib import Path

import asyncpg
from loguru import logger

from app.config import settings

_pool: asyncpg.Pool | None = None
_slow: asyncpg.Pool | None = None   # dashboards: long queries, run in the background
# Code running under SLOW.set(True) (dashboard numbers) gets the no-limit pool
# from pool() too, so every helper it calls is covered.
SLOW: contextvars.ContextVar[bool] = contextvars.ContextVar("slow_db", default=False)
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"


async def connect() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        # Neon's pooler runs pgbouncer in transaction mode, where asyncpg's
        # implicit prepared statements break ("prepared statement does not
        # exist"). Disabling the statement cache is Neon's documented fix.
        pooled = "-pooler" in settings.DATABASE_URL
        _pool = await asyncpg.create_pool(
            settings.DATABASE_URL, min_size=2, max_size=20, command_timeout=30,
            statement_cache_size=0 if pooled else 100,
        )
        logger.info("postgres pool ready")
        await _apply_schema()
        await slow_pool()
    return _pool


async def _apply_schema() -> None:
    sql = SCHEMA_PATH.read_text()
    async with _pool.acquire() as con:
        await con.execute(sql)
    logger.info("schema applied")


async def slow_pool() -> asyncpg.Pool:
    """Small pool without the 30 s limit, for dashboard numbers computed in the
    background (warm loop). Request handlers keep using pool()."""
    global _slow
    if _slow is None:
        pooled = "-pooler" in settings.DATABASE_URL
        _slow = await asyncpg.create_pool(
            settings.DATABASE_URL, min_size=1, max_size=3, command_timeout=600,
            statement_cache_size=0 if pooled else 100,
        )
    return _slow


async def close() -> None:
    global _pool, _slow
    if _slow is not None:
        await _slow.close()
        _slow = None
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if SLOW.get() and _slow is not None:
        return _slow
    if _pool is None:
        raise RuntimeError("db.connect() not called")
    return _pool
