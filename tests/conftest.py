"""
Shared fixtures.

    pytest                      # everything; integration/llm tests skip if services/keys are missing
    pytest -m "not llm"         # skip live LLM calls
    pytest -m "not integration and not llm"   # pure offline unit tests

Integration tests run against the local docker DB with the dev seed loaded, and
delete any alerts/audit rows they created when the session ends.
"""
import os
from datetime import datetime, timezone

import pytest
from dotenv import load_dotenv

load_dotenv()


def _services_up() -> str | None:
    """Return None if Postgres + Redis are reachable, else the reason."""
    try:
        from db import get_conn

        with get_conn(connect_timeout=2) as conn:
            conn.execute("SELECT 1")
    except Exception as e:
        return f"Postgres not reachable ({e.__class__.__name__}) - run `docker compose up -d --wait`"
    try:
        from rbac.store import _client

        _client().ping()
    except Exception as e:
        return f"Redis not reachable ({e.__class__.__name__}) - run `docker compose up -d --wait`"
    return None


@pytest.fixture(scope="session")
def seeded_db():
    """Ensure the dev seed is loaded; clean up rows the tests create."""
    reason = _services_up()
    if reason:
        pytest.skip(reason)

    from db import get_conn
    from db.seed import main as seed

    seed()
    started = datetime.now(timezone.utc)
    yield
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE created_at >= %s", (started,))
        conn.execute("DELETE FROM audit_log WHERE ts >= %s", (started,))


@pytest.fixture(scope="session")
def llm_key():
    if not os.getenv("SARVAM_API_KEY"):
        pytest.skip("SARVAM_API_KEY not set")


# Seeded phone numbers (see db/seed.py)
KIRANA_OWNER = "919800000001"
KIRANA_STAFF_INV = "919800000002"
MEGA_OWNER = "919800000010"
MEGA_INV_MANAGER = "919800000011"
MEGA_INV_STAFF = "919800000012"
MEGA_FIN_MANAGER = "919800000013"
MEGA_FIN_STAFF = "919800000014"
MEGA_EXPIRED_HELPER = "919800000015"
TWO_BUSINESS_USER = "919800000020"
VEG_OWNER = "919800000030"
UNKNOWN = "919999999999"
