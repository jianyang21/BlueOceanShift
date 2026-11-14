"""The shared sliding-window rate limiter. Integration tests use real Redis with their own key prefix."""
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import redis

import rate_limiter
from rate_limiter import RateLimited, RateLimiter, env_limiter

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def real_redis(monkeypatch):
    try:
        rate_limiter.redis_client().ping()
    except redis.RedisError as e:
        pytest.skip(f"Redis not reachable ({e.__class__.__name__}) - run `docker compose up -d --wait`")
    prefix = f"test:{uuid.uuid4().hex[:8]}:"
    monkeypatch.setattr(rate_limiter, "KEY_PREFIX", prefix)
    yield
    for key in rate_limiter.redis_client().scan_iter(f"{prefix}*"):
        rate_limiter.redis_client().delete(key)


def hits(limiter, n, key="all", now=NOW):
    return [bool(limiter.hit(key, now=now)) for _ in range(n)]


@pytest.mark.integration
def test_allows_limit_requests_per_window(real_redis):
    lim = RateLimiter("t", limit=3, window_seconds=10)
    assert hits(lim, 5) == [True, True, True, False, False]


@pytest.mark.integration
def test_window_slides_and_says_when_a_slot_frees(real_redis):
    lim = RateLimiter("t", limit=2, window_seconds=10)
    lim.hit(now=NOW)
    lim.hit(now=NOW + timedelta(seconds=4))
    refused = lim.hit(now=NOW + timedelta(seconds=6))
    assert not refused and refused.retry_after == pytest.approx(4)  # the first one leaves at +10 s
    assert lim.hit(now=NOW + timedelta(seconds=10.5))                # ... and now it has
    assert not lim.hit(now=NOW + timedelta(seconds=11))              # the +4 s one is still in


@pytest.mark.integration
def test_keys_and_limiters_have_separate_budgets(real_redis):
    a, b = RateLimiter("a", limit=1, window_seconds=60), RateLimiter("b", limit=1, window_seconds=60)
    assert hits(a, 2, key="phone1") == [True, False]
    assert hits(a, 1, key="phone2") == [True]
    assert hits(b, 1, key="phone1") == [True]


@pytest.mark.integration
def test_same_member_uses_one_slot(real_redis):
    lim = RateLimiter("t", limit=1, window_seconds=60)
    assert all(lim.hit(member="retry-1", now=NOW) for _ in range(5))
    assert not lim.hit(member="other", now=NOW)


@pytest.mark.integration
def test_concurrent_requests_never_exceed_the_limit(real_redis):
    lim = RateLimiter("t", limit=5, window_seconds=60)
    results = []
    threads = [threading.Thread(target=lambda: results.append(bool(lim.hit()))) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 5


@pytest.mark.integration
def test_acquire_waits_for_a_slot(real_redis):
    lim = RateLimiter("t", limit=1, window_seconds=0.3)
    started = time.monotonic()
    lim.acquire(timeout=2)
    lim.acquire(timeout=2)  # has to wait for the first to leave the window
    assert time.monotonic() - started >= 0.25


@pytest.mark.integration
def test_acquire_gives_up_after_timeout(real_redis):
    lim = RateLimiter("t", limit=1, window_seconds=60)
    lim.acquire()
    with pytest.raises(RateLimited) as e:
        lim.acquire(timeout=0.2)
    assert e.value.retry_after > 50


@pytest.mark.integration
def test_decorator(real_redis):
    lim = RateLimiter("t", limit=2, window_seconds=60)

    @lim.limited(timeout=0)
    def call(x):
        return x * 2

    assert call(1) == 2 and call(2) == 4
    with pytest.raises(RateLimited):
        call(3)


@pytest.mark.integration
def test_reset(real_redis):
    lim = RateLimiter("t", limit=1, window_seconds=60)
    lim.hit()
    lim.reset()
    assert lim.hit()


# --------------------------------------------------------------------------- #
# Offline
# --------------------------------------------------------------------------- #
class DownRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("Redis is down")
        return fail


def test_redis_down_fails_open_by_default(monkeypatch):
    monkeypatch.setattr(rate_limiter, "redis_client", lambda: DownRedis())
    assert hits(RateLimiter("t", limit=1, window_seconds=60), 5) == [True] * 5


def test_redis_down_can_fail_closed(monkeypatch):
    monkeypatch.setattr(rate_limiter, "redis_client", lambda: DownRedis())
    refused = RateLimiter("t", limit=1, window_seconds=60, fail_open=False).hit()
    assert not refused and refused.retry_after == 60


def test_env_limiter_reads_its_numbers_from_env(monkeypatch):
    monkeypatch.setenv("FOO_RATE_LIMIT", "7")
    monkeypatch.setenv("FOO_RATE_WINDOW", "30")
    lim = env_limiter("foo", "FOO", limit=1, window_seconds=1)
    assert (lim.limit, lim.window_seconds) == (7, 30)
    monkeypatch.delenv("FOO_RATE_LIMIT")
    assert env_limiter("foo", "FOO", limit=1, window_seconds=1).limit == 1


@pytest.mark.parametrize("limit, window", [(0, 60), (5, 0), (5, -1)])
def test_rejects_nonsense_settings(limit, window):
    with pytest.raises(ValueError):
        RateLimiter("t", limit=limit, window_seconds=window)
