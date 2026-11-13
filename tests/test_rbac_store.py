"""Integration: Postgres loader, Redis cache, audit log and audience lookup (needs docker)."""
import pytest

import rbac.store as store
from db import get_conn
from db.seed import SEED_USERS
from rbac import Audience, Domain, Permission, Scope, audience, authorize, get_principal, invalidate_user
from tests.conftest import (
    MEGA_EXPIRED_HELPER,
    MEGA_INV_MANAGER,
    MEGA_OWNER,
    TWO_BUSINESS_USER,
    UNKNOWN,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("seeded_db")]


def _cached(phone):
    return store._client().exists(store._key(phone))


def _seed_names(rows):
    """Names of the fixed seed users only: local dev users (db/dev_users.local.json) may be in these teams too."""
    seed_phones = {phone for _, phone, _ in SEED_USERS}
    return {r["name"] for r in rows if r["phone"] in seed_phones}


def test_loader_reads_memberships_from_postgres():
    p = store.load_principal_from_db(TWO_BUSINESS_USER)
    assert p is not None
    assert {m.business_id for m in p.memberships} == {"biz_sharma", "biz_megamart"}


def test_chosen_business_is_loaded_and_used():
    assert not authorize(TWO_BUSINESS_USER, Permission.FINANCE_VIEW)  # two businesses, none chosen
    try:
        with get_conn() as conn:
            conn.execute("UPDATE users SET active_business_id = 'biz_megamart' WHERE phone = %s",
                         (TWO_BUSINESS_USER,))
        invalidate_user(TWO_BUSINESS_USER)
        assert get_principal(TWO_BUSINESS_USER).active_business_id == "biz_megamart"
        d = authorize(TWO_BUSINESS_USER, Permission.FINANCE_VIEW)
        assert d.allowed and d.business_id == "biz_megamart"
    finally:
        with get_conn() as conn:
            conn.execute("UPDATE users SET active_business_id = NULL WHERE phone = %s", (TWO_BUSINESS_USER,))
        invalidate_user(TWO_BUSINESS_USER)


def test_cache_miss_then_hit():
    invalidate_user(MEGA_INV_MANAGER)
    assert not _cached(MEGA_INV_MANAGER)
    p = get_principal(MEGA_INV_MANAGER)
    assert p.name == "Arjun" and _cached(MEGA_INV_MANAGER)
    assert get_principal(MEGA_INV_MANAGER) == p


def test_unknown_number_not_cached():
    assert get_principal(UNKNOWN) is None
    assert not _cached(UNKNOWN)


def test_invalidate_picks_up_db_change():
    get_principal(MEGA_INV_MANAGER)  # warm cache
    with get_conn() as conn:
        conn.execute("UPDATE users SET name = 'Arjun (renamed)' WHERE phone = %s", (MEGA_INV_MANAGER,))
    try:
        assert get_principal(MEGA_INV_MANAGER).name == "Arjun"  # still cached
        invalidate_user(MEGA_INV_MANAGER)
        assert get_principal(MEGA_INV_MANAGER).name == "Arjun (renamed)"
    finally:
        with get_conn() as conn:
            conn.execute("UPDATE users SET name = 'Arjun' WHERE phone = %s", (MEGA_INV_MANAGER,))
        invalidate_user(MEGA_INV_MANAGER)


def test_redis_down_falls_back_to_postgres(monkeypatch):
    import redis

    monkeypatch.setattr(store, "_redis", redis.Redis(host="localhost", port=6390,
                                                     socket_timeout=0.2, socket_connect_timeout=0.2))
    p = get_principal(MEGA_INV_MANAGER)
    assert p is not None and p.name == "Arjun"


def test_every_decision_is_audited():
    with get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"]
    authorize(MEGA_OWNER, Permission.FINANCE_VIEW)
    authorize(UNKNOWN, Permission.FINANCE_VIEW)
    with get_conn() as conn:
        rows = conn.execute("SELECT phone, allowed FROM audit_log ORDER BY audit_id DESC LIMIT 2").fetchall()
        after = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"]
    assert after == before + 2
    assert [(r["phone"], r["allowed"]) for r in rows] == [(UNKNOWN, False), (MEGA_OWNER, True)]


def test_expired_helper_denied_end_to_end():
    assert not authorize(MEGA_EXPIRED_HELPER, Permission.INVENTORY_VIEW)


def test_department_audience_excludes_expired_staff():
    d = authorize(MEGA_INV_MANAGER, Permission.ALERTS_CREATE, domain=Domain.INVENTORY, audience=Audience.EVERYONE)
    assert d.scope is Scope.DEPARTMENT
    names = _seed_names(audience(d.scope, business_id=d.business_id,
                                 creator_user_id=d.user_id, department_id=d.department_id))
    assert names == {"Arjun", "Ravi"}


def test_business_audience():
    names = _seed_names(audience(Scope.BUSINESS, business_id="biz_megamart", creator_user_id="u_priya"))
    assert names =={"Priya Kulkarni", "Arjun", "Ravi", "Meena", "Kiran", "Anil (works at both stores)"}
