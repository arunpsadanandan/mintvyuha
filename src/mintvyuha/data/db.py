"""Database connection. Settings come from settings.toml; the password from .env or the local default."""
import os

import psycopg

from mintvyuha.config import SETTINGS

LOCAL_DEFAULT_PASSWORD = "mintvyuha_local"   # same default as docker-compose.yml


def connect() -> psycopg.Connection:
    db = SETTINGS["database"]
    return psycopg.connect(
        host=db["host"], port=db["port"], dbname=db["name"], user=db["user"],
        password=os.environ.get("POSTGRES_PASSWORD", LOCAL_DEFAULT_PASSWORD),
    )
