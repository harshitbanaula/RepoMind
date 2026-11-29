"""PostgreSQL-backed persistence for LangGraph agent threads."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from app.core.config import get_settings


def _psycopg_dsn(database_url: str) -> str:
    """Convert the application's SQLAlchemy URL to a psycopg URL."""
    url = make_url(database_url)
    if not url.drivername.startswith("postgresql"):
        raise ValueError("LangGraph checkpointing requires a PostgreSQL database")
    query = dict(url.query)
    ssl = query.pop("ssl", None)
    if ssl is not None:
        query["sslmode"] = ssl
    return url.set(drivername="postgresql", query=query).render_as_string(
        hide_password=False
    )


@asynccontextmanager
async def postgres_checkpointer() -> AsyncIterator[AsyncPostgresSaver]:
    """Open and initialize a durable checkpointer for one application lifetime.

    Use this context manager during application startup and keep it open while
    graphs are running. ``setup`` creates the tables managed by the SDK.
    """
    connection = await AsyncConnection.connect(
        _psycopg_dsn(get_settings().database_url),
        autocommit=True,
        row_factory=dict_row,
    )
    try:
        saver = AsyncPostgresSaver(
            connection,
            serde=JsonPlusSerializer(allowed_msgpack_modules=None),
        )
        await saver.setup()
        yield saver
    finally:
        await connection.close()
