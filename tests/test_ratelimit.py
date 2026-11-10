"""Retry dedupe and the sliding-window rate limit. Integration tests use real Redis with their own key prefix."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import redis

import whatsapp.ratelimit as rl

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
PHONE, OTHER = "919800000090", "919800000091"


@pytest.fixture
def real_redis(monkeypatch):
    try:
        rl._client().ping()
    except redis.RedisError as e:
        pytest.skip(f"Redis not reachable ({e.__class__.__name__}) - run `docker compose up -d --wait`")
    prefix = f"test:{uuid.uuid4().hex[:8]}:"
    monkeypatch.setattr(rl, "KEY_PREFIX", prefix)
    yield
    for key in rl._client().scan_iter(f"{prefix}*"):
        rl._client().delete(key)


def send(n, phone=PHONE, now=NOW):
    return [rl.check_rate(phone, now=now) for _ in range(n)]


@pytest.mark.integration
def test_duplicate_message_uuid_is_caught(real_redis):
    assert rl.is_duplicate("m-1") is False
    assert rl.is_duplicate("m-1") is True
    assert rl.is_duplicate("m-2") is False
    assert rl.is_duplicate(None) is False and rl.is_duplicate("") is False


@pytest.mark.integration
def test_eleventh_message_warns_then_silence(real_redis):
    assert send(10) == ["allow"] * 10
    assert send(3) == ["warn", "drop", "drop"]


@pytest.mark.integration
def test_window_slides(real_redis):
    send(10)
    assert rl.check_rate(PHONE, now=NOW + timedelta(seconds=30)) == "warn"
    assert rl.check_rate(PHONE, now=NOW + timedelta(seconds=61)) == "allow"


@pytest.mark.integration
def test_phones_are_limited_separately(real_redis):
    send(12)
    assert rl.check_rate(OTHER, now=NOW) == "allow"


@pytest.mark.integration
def test_global_limit_warns_each_phone_once(real_redis, monkeypatch):
    monkeypatch.setattr(rl, "GLOBAL_LIMIT", 3)
    assert [rl.check_rate(f"91980000010{i}", now=NOW) for i in range(3)] == ["allow"] * 3
    assert send(2, phone=PHONE) == ["warn", "drop"]
    assert send(1, phone=OTHER) == ["warn"]


@pytest.mark.integration
def test_same_member_counts_once(real_redis):
    assert [rl.check_rate(PHONE, member="m-1", now=NOW) for _ in range(15)] == ["allow"] * 15


# --------------------------------------------------------------------------- #
# Offline: Redis down
# --------------------------------------------------------------------------- #
class DownRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("Redis is down")
        return fail


def test_redis_down_lets_messages_through(monkeypatch):
    monkeypatch.setattr(rl, "_client", lambda: DownRedis())
    assert rl.is_duplicate("m-1") is False
    assert send(20) == ["allow"] * 20
