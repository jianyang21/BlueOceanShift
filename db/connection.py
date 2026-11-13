"""Shared Postgres connection helper."""
import os

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

load_dotenv()


# Without a timeout, a connect attempt while Postgres is down can wait forever (seen on Docker Desktop), so
# callers that retry - e.g. the alerts Kafka consumer - never get an error to retry on.
CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "10"))


def get_conn(**kwargs) -> psycopg.Connection:
    """New connection to DATABASE_URL. Use as a context manager: `with get_conn() as conn:`."""
    kwargs.setdefault("connect_timeout", CONNECT_TIMEOUT)
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)
