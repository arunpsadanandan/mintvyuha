"""Database connections. Settings come from settings.toml; the password from .env or the local default."""
import os
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from mintvyuha.config import SETTINGS

LOCAL_DEFAULT_PASSWORD = "mintvyuha_local"   # same default as docker-compose.yml


def connect() -> psycopg.Connection:
    """System connection: loads, schema scripts, market-data reads. Not for a user's trading data."""
    db = SETTINGS["database"]
    return psycopg.connect(
        host=db["host"], port=db["port"], dbname=db["name"], user=db["user"],
        password=os.environ.get("POSTGRES_PASSWORD", LOCAL_DEFAULT_PASSWORD),
        connect_timeout=3,   # seconds; fail fast when no database answers
    )


@contextmanager
def user_session(user_id: int) -> Iterator[psycopg.Connection]:
    """One transaction acting as one user (FSD ISO-004, ISO-005).

    Inside the block the database only shows, and only accepts, rows that user may touch.
    The transaction commits when the block ends normally and rolls back on an error.
    """
    with connect() as conn, conn.transaction():
        conn.execute("SET LOCAL ROLE mv_app")                                        # row-level security now applies
        conn.execute("SELECT set_config('app.user_id', %s, true)", (str(int(user_id)),))  # who is acting
        yield conn
