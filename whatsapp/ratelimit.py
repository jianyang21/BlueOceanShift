"""
Inbound traffic guards, kept in Redis.

    is_duplicate(message_uuid)       -> True if Vonage already delivered this message (a retry)
    check_rate(phone, member, now)   -> "allow" | "warn" | "drop"

Rate limits are sliding windows (a sorted set of timestamps per key): 10 messages
per 60 s per phone, and 100 per 60 s for the whole bot (it has one WhatsApp number).
The first message over a limit gets "warn" (send one polite reply); the rest of
that window gets "drop" (stay silent).

If Redis is down, messages are processed anyway and a line is logged: losing
dedupe or rate limiting for a while is better than a bot that ignores everyone.
"""
from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

import redis
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

KEY_PREFIX = "wa:"          # tests switch this to their own prefix
DEDUPE_TTL_SECONDS = 86400  # Vonage retries arrive well within a day
WINDOW_SECONDS = 60
PER_PHONE_LIMIT = 10
GLOBAL_LIMIT = 100

_redis: Optional[redis.Redis] = None


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                      socket_timeout=0.5, socket_connect_timeout=0.5)
    return _redis


def is_duplicate(message_uuid: Optional[str]) -> bool:
    """True if this message_uuid was seen in the last day. The first call for a uuid records it."""
    if not message_uuid:
        return False
    try:
        first_time = _client().set(f"{KEY_PREFIX}seen:{message_uuid}", 1, nx=True, ex=DEDUPE_TTL_SECONDS)
    except redis.RedisError as e:
        log.warning("dedupe skipped, Redis unavailable: %r", e)
        return False
    return not first_time


def _under_limit(r: redis.Redis, key: str, limit: int, now_ts: float, member: str) -> bool:
    """Record this hit and return True if there were fewer than `limit` hits in the last WINDOW_SECONDS.

    Not atomic: two requests at the same moment can both see limit-1 and both get in.
    """
    r.zremrangebyscore(key, 0, now_ts - WINDOW_SECONDS)
    if r.zcard(key) >= limit:
        return False
    r.zadd(key, {member: now_ts})
    r.expire(key, WINDOW_SECONDS)
    return True


def check_rate(phone: str, member: Optional[str] = None, now: Optional[datetime] = None) -> str:
    """'allow', 'warn' (first message over a limit: reply once) or 'drop' (stay silent).

    member identifies this message in the window (use the message_uuid); a random id if not given.
    """
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    member = member or uuid.uuid4().hex
    try:
        r = _client()
        # Per phone first, so one person's flood doesn't use up the bot-wide budget.
        if (_under_limit(r, f"{KEY_PREFIX}rl:phone:{phone}", PER_PHONE_LIMIT, now_ts, member)
                and _under_limit(r, f"{KEY_PREFIX}rl:global", GLOBAL_LIMIT, now_ts, member)):
            return "allow"
        first_warning = r.set(f"{KEY_PREFIX}rl:warned:{phone}", 1, nx=True, ex=WINDOW_SECONDS)
    except redis.RedisError as e:
        log.warning("rate limit skipped, Redis unavailable: %r", e)
        return "allow"
    return "warn" if first_warning else "drop"
