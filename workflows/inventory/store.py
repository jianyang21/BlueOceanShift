"""Postgres connection for the inventory workflow.

Same database as the rest of the bot (DATABASE_URL, see db/connection.py). Our code indexes rows by
position, so this is a plain-tuple, autocommit connection; multi-statement writes use conn.transaction().
"""
from __future__ import annotations

import os
import threading

import psycopg
from dotenv import load_dotenv

load_dotenv()
_local = threading.local()


def connect() -> psycopg.Connection:
    """A new connection (the caller owns it)."""
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True,
                           connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "10")))


def db() -> psycopg.Connection:
    """This thread's shared connection (the webhook handles each message in its own thread)."""
    c = getattr(_local, "conn", None)
    if c is None or c.closed:
        c = _local.conn = connect()
    return c
