"""Integration: Postgres loader, Redis cache, audit log and audience lookup (needs docker)."""
import pytest

import rbac.store as store
from db import get_conn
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


def test_loader_reads_memberships_from_postgres():
    p = store.load_principal_from_db(TWO_BUSINESS_USER)
    assert p is not None
    assert {m.business_id for m in p.memberships} == {"biz_sharma", "biz_megamart"}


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
    names = {r["name"] for r in audience(d.scope, business_id=d.business_id,
                                         creator_user_id=d.user_id, department_id=d.department_id)}
    assert names == {"Arjun", "Ravi"}


def test_business_audience():
    names = {r["name"] for r in audience(Scope.BUSINESS, business_id="biz_megamart", creator_user_id="u_priya")}
    assert names == {"Priya Kulkarni", "Arjun", "Ravi", "Meena", "Kiran", "Anil (works at both stores)"}
