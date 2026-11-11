"""
Short-lived conversation state in Redis, per phone, for 10 minutes:
    "choose"  - the numbered business list we just sent  (workflows/team/business.py)
    "pending" - a team change waiting for YES            (workflows/team/members.py)

take() reads and deletes in one step, so a state is used by the next message only.
If Redis is down, put() returns False and take() returns None (callers then just ask again).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

import redis
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

TTL_SECONDS = 600
KEY_PREFIX = "team:"  # tests switch this to their own prefix

_redis: Optional[redis.Redis] = None


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                      socket_timeout=0.5, socket_connect_timeout=0.5)
    return _redis


def _key(kind: str, phone: str) -> str:
    return f"{KEY_PREFIX}{kind}:{phone}"


def put(kind: str, phone: str, value: Any) -> bool:
    try:
        _client().set(_key(kind, phone), json.dumps(value), ex=TTL_SECONDS)
        return True
    except redis.RedisError as e:
        log.warning("team state not saved, Redis unavailable: %r", e)
        return False


def take(kind: str, phone: str) -> Any:
    try:
        raw = _client().getdel(_key(kind, phone))
    except redis.RedisError as e:
        log.warning("team state not read, Redis unavailable: %r", e)
        return None
    return json.loads(raw) if raw else None
