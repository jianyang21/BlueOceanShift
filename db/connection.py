"""Shared Postgres connection helper."""
import os

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

load_dotenv()


def get_conn(**kwargs) -> psycopg.Connection:
    """New connection to DATABASE_URL. Use as a context manager: `with get_conn() as conn:`."""
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)
