"""
One sliding-window rate limiter for the whole project, kept in Redis so every process shares it
(the WhatsApp server, the alert runner, CLIs).

Configure a limiter with how many requests are allowed in how many seconds:

    from rate_limiter import RateLimiter

    per_phone = RateLimiter("wa:phone", limit=10, window_seconds=60)
    stt = RateLimiter("sarvam:stt", limit=10, window_seconds=60)

Then use it in one of three ways:

    if per_phone.hit(phone):          # inbound traffic: allow or refuse at once
        ...
    stt.acquire(timeout=20)           # outbound API calls: wait for a free slot (RateLimited if none)
    @stt.limited(timeout=20)          # the same, as a decorator
    def call_api(...): ...

`key` splits one limiter into separate budgets (per phone, per business...); leave it out for one
shared budget. `member` names a request so the same one counted twice (e.g. a webhook retry) uses one
slot; it's random if not given.

How it works: each limiter key is a Redis sorted set of request timestamps. One Lua script (atomic, so
two requests at the same moment can't both take the last slot) drops timestamps older than the window,
counts the rest, and records the request if there's room. When full, it says how long until the
oldest request leaves the window.

If Redis is down, limiters fail open by default (allow, and log a warning): a bot that ignores everyone
is worse than a while without limits. Pass fail_open=False to refuse instead.
"""
from __future__ import annotations

import functools
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, TypeVar

import redis
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

KEY_PREFIX = "rl:"   # tests switch this to their own prefix
GLOBAL_KEY = "all"   # the key used when a limiter has one shared budget

T = TypeVar("T")

# KEYS[1] = limiter key; ARGV = now_ms, window_ms, limit, member. Returns {allowed (1/0), retry_after_ms}.
_SLIDING_WINDOW = """
local key, now, window, limit, member = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3]), ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
if redis.call('ZSCORE', key, member) then
  return {1, 0}
end
if redis.call('ZCARD', key) < limit then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, math.ceil(window))
  return {1, 0}
end
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
return {0, math.max(0, math.ceil(tonumber(oldest[2]) + window - now))}
"""

_lock = threading.RLock()  # re-entrant: _sliding_window() calls redis_client() while holding it
_redis: Optional[redis.Redis] = None
_script = None


def redis_client() -> redis.Redis:
    """The shared Redis connection (short timeouts, so a dead Redis never stalls a request)."""
    global _redis
    with _lock:
        if _redis is None:
            _redis = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                          socket_timeout=0.5, socket_connect_timeout=0.5)
        return _redis


def _sliding_window():
    global _script
    with _lock:
        if _script is None:
            _script = redis_client().register_script(_SLIDING_WINDOW)
        return _script


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: float  # seconds until a slot frees up (0 when allowed)

    def __bool__(self) -> bool:
        return self.allowed


class RateLimited(Exception):
    """acquire() waited `timeout` seconds and found no free slot."""

    def __init__(self, limiter: "RateLimiter", key: str, retry_after: float):
        self.limiter, self.key, self.retry_after = limiter, key, retry_after
        super().__init__(f"rate limit {limiter} reached for {key!r}; next slot in {retry_after:.1f} s")


class RateLimiter:
    def __init__(self, name: str, limit: int, window_seconds: float, *, fail_open: bool = True):
        if limit < 1 or window_seconds <= 0:
            raise ValueError("limit must be at least 1 and window_seconds more than 0")
        self.name, self.limit, self.window_seconds, self.fail_open = name, limit, window_seconds, fail_open

    def __repr__(self) -> str:
        return f"{self.name} ({self.limit} per {self.window_seconds:g} s)"

    def _key(self, key: str) -> str:
        return f"{KEY_PREFIX}{self.name}:{key}"

    def hit(self, key: str = GLOBAL_KEY, member: Optional[str] = None, now: Optional[datetime] = None) -> Decision:
        """Count one request against `key`'s budget if there's room. Never waits."""
        now_ms = (now.timestamp() if now else time.time()) * 1000
        try:
            allowed, retry_ms = _sliding_window()(
                keys=[self._key(key)],
                args=[now_ms, self.window_seconds * 1000, self.limit, member or uuid.uuid4().hex],
                client=redis_client())
        except redis.RedisError as e:
            log.warning("rate limiter %s skipped for %r, Redis unavailable: %r", self, key, e)
            return Decision(True, 0) if self.fail_open else Decision(False, self.window_seconds)
        return Decision(bool(allowed), int(retry_ms) / 1000)

    def acquire(self, key: str = GLOBAL_KEY, timeout: Optional[float] = 30,
                sleep: Callable[[float], None] = time.sleep) -> None:
        """Wait until `key` has a free slot and take it. Raises RateLimited after `timeout` seconds
        (None: wait as long as it takes)."""
        member = uuid.uuid4().hex
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            decision = self.hit(key, member=member)
            if decision:
                return
            wait = decision.retry_after + 0.05  # just past the moment the oldest request leaves the window
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0 or wait > left:
                    raise RateLimited(self, key, decision.retry_after)
            sleep(wait)

    def limited(self, key: str = GLOBAL_KEY, timeout: Optional[float] = 30):
        """Decorator: acquire() before every call of the function."""
        def wrap(fn: Callable[..., T]) -> Callable[..., T]:
            @functools.wraps(fn)
            def call(*args, **kwargs) -> T:
                self.acquire(key, timeout=timeout)
                return fn(*args, **kwargs)
            return call
        return wrap

    def reset(self, key: str = GLOBAL_KEY) -> None:
        """Forget every request counted against `key` (tests, or an admin clearing a lockout)."""
        redis_client().delete(self._key(key))


def env_limiter(name: str, env_prefix: str, limit: int, window_seconds: float, **kw) -> RateLimiter:
    """A limiter whose numbers can be changed in .env without touching code:
    <env_prefix>_RATE_LIMIT requests per <env_prefix>_RATE_WINDOW seconds (defaults as given)."""
    return RateLimiter(name,
                       limit=int(os.getenv(f"{env_prefix}_RATE_LIMIT", limit)),
                       window_seconds=float(os.getenv(f"{env_prefix}_RATE_WINDOW", window_seconds)),
                       **kw)


__all__ = ["Decision", "RateLimited", "RateLimiter", "env_limiter", "redis_client", "GLOBAL_KEY"]
