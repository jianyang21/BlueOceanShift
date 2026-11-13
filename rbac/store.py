"""
Principal loader: Redis cache in front of Postgres (Postgres is the source of truth).

    get_principal(phone)   -> Redis hit, else load from Postgres and cache it
    invalidate_user(phone) -> MUST be called after any change to that user's
                              users/memberships rows, or they keep stale access
                              until the TTL expires.

If Redis is unreachable we read Postgres directly - never "allow because cache is down".
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

import redis
from dotenv import load_dotenv

from db import get_conn
from rbac.models import Membership, Principal

load_dotenv()
log = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CACHE_TTL_SECONDS = int(os.getenv("RBAC_CACHE_TTL", "600"))
KEY_PREFIX = "rbac:v2:user:"  # bump the version if the cached JSON shape changes (v2: active_business_id)

_redis: Optional[redis.Redis] = None


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5)
    return _redis


def normalize_phone(phone: str) -> str:
    """'+91 98765-43210' / '9876543210' / '919876543210' -> '919876543210'."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:  # bare Indian mobile number
        digits = "91" + digits
    return digits


def _key(phone: str) -> str:
    return KEY_PREFIX + phone


# --------------------------------------------------------------------------- #
# Postgres (source of truth)
# --------------------------------------------------------------------------- #
_USER_SQL = "SELECT user_id, phone, name, is_active, active_business_id FROM users WHERE phone = %s"

_MEMBERSHIPS_SQL = """
SELECT m.business_id, b.name AS business_name, m.role,
       m.department_id, d.name AS department_name, d.domain, m.valid_until
FROM memberships m
JOIN businesses b       ON b.business_id = m.business_id
LEFT JOIN departments d ON d.department_id = m.department_id
WHERE m.user_id = %s AND m.is_active
ORDER BY m.business_id, m.role, m.department_id
"""


def load_principal_from_db(phone: str) -> Optional[Principal]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(_USER_SQL, (phone,))
        user = cur.fetchone()
        if user is None:
            return None
        cur.execute(_MEMBERSHIPS_SQL, (user["user_id"],))
        memberships = [Membership.model_validate(r) for r in cur.fetchall()]
    return Principal(**user, memberships=memberships)


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #
def get_principal(phone: str) -> Optional[Principal]:
    """Return the user's identity + memberships, or None if the number isn't registered."""
    phone = normalize_phone(phone)
    if not phone:
        return None

    try:
        cached = _client().get(_key(phone))
        if cached is not None:
            return Principal.model_validate_json(cached)
    except redis.RedisError as e:
        log.warning("RBAC cache read failed, using Postgres: %r", e)
        return load_principal_from_db(phone)

    principal = load_principal_from_db(phone)
    if principal is not None:  # unknown numbers are not cached, so a newly added user works immediately
        try:
            _client().set(_key(phone), principal.model_dump_json(), ex=CACHE_TTL_SECONDS)
        except redis.RedisError as e:
            log.warning("RBAC cache write failed: %r", e)
    return principal


def invalidate_user(phone: str) -> None:
    """Drop the cached entry. Call after committing any change to this user's RBAC rows."""
    try:
        _client().delete(_key(normalize_phone(phone)))
    except redis.RedisError as e:
        log.error("RBAC cache invalidation FAILED for %s; stale for up to %ss: %r", phone, CACHE_TTL_SECONDS, e)


def invalidate_users(phones: list[str]) -> None:
    for p in phones:
        invalidate_user(p)
