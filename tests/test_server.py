"""Offline: the webhook routes (auth, dedupe, rate limit) and handle_message, with Redis, the LLMs,
the worker pool and WhatsApp sending faked out."""
import hashlib
import json
import time
from types import SimpleNamespace

import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
import redis

import rate_limiter
import whatsapp.server as srv
from rate_limiter import RateLimiter
from rbac import Principal
from agent import AgentResult

SECRET = "test-signature-secret-0123456789abcdef"
API_KEY = "abcd1234"
PHONE = "919800000090"
MESSAGE = {"message_uuid": "m-1", "message_type": "text", "text": "hi", "from": PHONE,
           "profile": {"name": "Dev"}, "channel": "whatsapp"}


class FakePool:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append((fn.__name__, args))


@pytest.fixture
def env(monkeypatch):
    for name in ("VONAGE_SIGNATURE_SECRET", "WEBHOOK_TOKEN", "APP_ENV", "VONAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def set_env(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_env


@pytest.fixture
def web(monkeypatch, env):
    """Test client; the pool records jobs instead of running them, and Redis guards say 'new, allow'."""
    pool = FakePool()
    monkeypatch.setattr(srv, "_pool", pool)
    monkeypatch.setattr(srv, "is_duplicate", lambda uuid: False)
    monkeypatch.setattr(srv, "check_rate", lambda phone, member=None: "allow")
    client = srv.app.test_client()
    client.pool = pool
    return client


def post(client, path="/webhooks/inbound", payload=MESSAGE, auth=None, query=""):
    body = json.dumps(payload).encode()
    headers = {"Authorization": auth(body)} if auth else {}
    return client.post(path + query, data=body, headers=headers, content_type="application/json")


def signed(body, secret=SECRET):
    claims = {"iat": int(time.time()), "jti": "j-1", "iss": "Vonage", "api_key": API_KEY,
              "payload_hash": hashlib.sha256(body).hexdigest()}
    return "Bearer " + jwt.encode(claims, secret, algorithm="HS256")


def test_signed_message_is_queued(web, env):
    env(VONAGE_SIGNATURE_SECRET=SECRET, VONAGE_API_KEY=API_KEY)
    assert post(web, auth=signed).status_code == 200
    assert web.pool.jobs == [("handle_message", (PHONE, "Dev", "hi"))]


@pytest.mark.parametrize("path", ["/webhooks/inbound", "/webhooks/status"])
def test_unsigned_or_forged_is_rejected(web, env, path):
    env(VONAGE_SIGNATURE_SECRET=SECRET, VONAGE_API_KEY=API_KEY, APP_ENV="dev")
    assert post(web, path).status_code == 401
    assert post(web, path, auth=lambda b: signed(b, secret="forged-secret-0123456789abcdef-xyz")).status_code == 401
    assert web.pool.jobs == []


def test_token_mode(web, env):
    env(WEBHOOK_TOKEN="t0k3n")
    assert post(web, query="?token=wrong").status_code == 401
    assert post(web, "/webhooks/status").status_code == 401
    assert post(web, query="?token=t0k3n").status_code == 200
    assert len(web.pool.jobs) == 1


def test_closed_without_secrets_outside_dev(web, env):
    env(APP_ENV="prod")
    assert post(web).status_code == 401


def test_open_in_dev_without_secrets(web, env):
    env(APP_ENV="dev")
    assert post(web).status_code == 200
    assert post(web, "/webhooks/status").status_code == 200


def test_vonage_retry_is_skipped(web, env, monkeypatch):
    env(APP_ENV="dev")
    monkeypatch.setattr(srv, "is_duplicate", lambda uuid: True)
    assert post(web).status_code == 200
    assert web.pool.jobs == []


@pytest.mark.parametrize("verdict, jobs", [("warn", [("send_rate_limit_notice", (PHONE,))]), ("drop", [])])
def test_rate_limited(web, env, monkeypatch, verdict, jobs):
    env(APP_ENV="dev")
    monkeypatch.setattr(srv, "check_rate", lambda phone, member=None: verdict)
    assert post(web).status_code == 200
    assert web.pool.jobs == jobs


def test_non_text_is_ignored(web, env):
    env(APP_ENV="dev")
    assert post(web, payload={**MESSAGE, "message_type": "image", "text": None}).status_code == 200
    assert post(web, payload={**MESSAGE, "message_type": "audio", "text": None}).status_code == 200  # no url
    assert web.pool.jobs == []


# --------------------------------------------------------------------------- #
# handle_message: sends what the agent graph decided (the graph itself: tests/test_agent.py)
# --------------------------------------------------------------------------- #
class FakeSender:
    def __init__(self):
        self.sent = []

    def __call__(self, to, text):
        self.sent.append((to, text))
        return True


@pytest.fixture
def bot(monkeypatch):
    """handle_message with a fake agent result and a fake WhatsApp sender."""
    sender = FakeSender()
    monkeypatch.setattr(srv, "send_text", sender)
    monkeypatch.setattr(srv, "get_principal", lambda phone: Principal(
        user_id="u1", phone=phone, name="Dev", is_active=True))

    def agent_says(**result):
        monkeypatch.setattr(srv, "run_agent", lambda phone, text: AgentResult(**result))

    return SimpleNamespace(sender=sender, agent_says=agent_says)


def boom(*args, **kwargs):
    raise RuntimeError("connection to db-host:5432 refused")


def test_agent_reply_is_sent(bot):
    bot.agent_says(category="plan: sales_query", reply="Sales today: ₹12,340.", ms={"identify": 1, "plan": 2})
    out = srv.handle_message(PHONE, "Dev", "sales?")
    assert (out.category, out.reply, out.sent) == ("plan: sales_query", "Sales today: ₹12,340.", True)
    assert bot.sender.sent == [(PHONE, "Sales today: ₹12,340.")]
    assert set(out.ms) == {"identify", "plan", "send"}


def test_no_reply_sends_nothing(bot):
    bot.agent_says(category="DENIED: number not registered / inactive")
    assert srv.handle_message(PHONE, "Dev", "hello").reply is None
    assert bot.sender.sent == []


def test_a_crash_in_the_graph_sends_nothing(bot, monkeypatch):
    monkeypatch.setattr(srv, "run_agent", boom)
    out = srv.handle_message(PHONE, "Dev", "hello")
    assert out.reply is None and "db-host" in out.error
    assert bot.sender.sent == []


def test_rate_limit_notice_only_for_registered_users(bot, monkeypatch):
    srv.send_rate_limit_notice(PHONE)
    monkeypatch.setattr(srv, "get_principal", lambda phone: None)
    srv.send_rate_limit_notice("919999999999")
    assert bot.sender.sent == [(PHONE, srv.TOO_MANY_REPLY)]


# --------------------------------------------------------------------------- #
# Inbound guards: retry dedupe and rate limits (integration tests use real Redis, own key prefix)
# --------------------------------------------------------------------------- #
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
GUARD_PHONE, GUARD_OTHER = "919800000090", "919800000091"


@pytest.fixture
def guard_redis(monkeypatch):
    try:
        rate_limiter.redis_client().ping()
    except redis.RedisError as e:
        pytest.skip(f"Redis not reachable ({e.__class__.__name__}) - run `docker compose up -d --wait`")
    prefix = f"test:{uuid.uuid4().hex[:8]}:"
    monkeypatch.setattr(srv, "GUARD_PREFIX", prefix)
    monkeypatch.setattr(rate_limiter, "KEY_PREFIX", prefix)
    yield
    for key in rate_limiter.redis_client().scan_iter(f"{prefix}*"):
        rate_limiter.redis_client().delete(key)


def send_many(n, phone=GUARD_PHONE, now=NOW):
    return [srv.check_rate(phone, now=now) for _ in range(n)]


@pytest.mark.integration
def test_duplicate_message_uuid_is_caught(guard_redis):
    assert srv.is_duplicate("m-1") is False
    assert srv.is_duplicate("m-1") is True
    assert srv.is_duplicate("m-2") is False
    assert srv.is_duplicate(None) is False and srv.is_duplicate("") is False


@pytest.mark.integration
def test_eleventh_message_warns_then_silence(guard_redis):
    assert send_many(10) == ["allow"] * 10
    assert send_many(3) == ["warn", "drop", "drop"]


@pytest.mark.integration
def test_window_slides(guard_redis):
    send_many(10)
    assert srv.check_rate(GUARD_PHONE, now=NOW + timedelta(seconds=30)) == "warn"
    assert srv.check_rate(GUARD_PHONE, now=NOW + timedelta(seconds=61)) == "allow"


@pytest.mark.integration
def test_phones_are_limited_separately(guard_redis):
    send_many(12)
    assert srv.check_rate(GUARD_OTHER, now=NOW) == "allow"


@pytest.mark.integration
def test_global_limit_warns_each_phone_once(guard_redis, monkeypatch):
    monkeypatch.setattr(srv, "GLOBAL", RateLimiter("wa:global", limit=3, window_seconds=60))
    assert [srv.check_rate(f"91980000010{i}", now=NOW) for i in range(3)] == ["allow"] * 3
    assert send_many(2, phone=GUARD_PHONE) == ["warn", "drop"]
    assert send_many(1, phone=GUARD_OTHER) == ["warn"]


@pytest.mark.integration
def test_same_member_counts_once(guard_redis):
    assert [srv.check_rate(GUARD_PHONE, member="m-1", now=NOW) for _ in range(15)] == ["allow"] * 15


# --------------------------------------------------------------------------- #
# Offline: Redis down
# --------------------------------------------------------------------------- #
class _DownRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("Redis is down")
        return fail


def test_redis_down_lets_messages_through(monkeypatch):
    monkeypatch.setattr(rate_limiter, "redis_client", lambda: _DownRedis())
    monkeypatch.setattr(srv, "redis_client", lambda: _DownRedis())
    assert srv.is_duplicate("m-1") is False
    assert send_many(20) == ["allow"] * 20


# --------------------------------------------------------------------------- #
# /healthz and /tasks/tick (background jobs on a host without a worker)
# --------------------------------------------------------------------------- #
def test_healthz(web):
    assert web.get("/healthz").status_code == 200


@pytest.fixture
def ticks(monkeypatch):
    started = []
    monkeypatch.setattr(srv, "_tick_pool", SimpleNamespace(submit=lambda fn: started.append(fn)))
    yield started
    if srv._tick_lock.locked():
        srv._tick_lock.release()


def test_tick_route_is_off_without_a_token(web, ticks, monkeypatch):
    monkeypatch.delenv("TICK_TOKEN", raising=False)
    assert web.get("/tasks/tick?token=").status_code == 404
    assert ticks == []


def test_tick_needs_the_token(web, ticks, monkeypatch):
    monkeypatch.setenv("TICK_TOKEN", "tick-secret")
    assert web.get("/tasks/tick").status_code == 401
    assert web.get("/tasks/tick?token=wrong").status_code == 401
    assert ticks == []
    assert web.post("/tasks/tick", headers={"Authorization": "Bearer tick-secret"}).status_code == 202
    assert len(ticks) == 1


def test_one_tick_at_a_time(web, ticks, monkeypatch):
    monkeypatch.setenv("TICK_TOKEN", "tick-secret")
    assert web.get("/tasks/tick?token=tick-secret").status_code == 202
    second = web.get("/tasks/tick?token=tick-secret")
    assert (second.status_code, second.data) == (200, b"busy")
    assert len(ticks) == 1


def test_tick_frees_the_lock_even_when_the_jobs_fail(monkeypatch):
    import workers.jobs as jobs
    monkeypatch.setattr(jobs, "run_due", boom)
    srv._tick_lock.acquire()
    srv._run_tick()
    assert not srv._tick_lock.locked()


def test_tick_route_skips_webhook_auth(web, ticks, monkeypatch, env):
    env(APP_ENV="prod")  # webhooks closed; the tick has its own token
    monkeypatch.setenv("TICK_TOKEN", "tick-secret")
    assert web.get("/tasks/tick?token=tick-secret").status_code == 202
