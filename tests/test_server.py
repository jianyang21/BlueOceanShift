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
from workflows.alerts import AlertResult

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
# handle_message: every category gets a reply; errors never leak
# --------------------------------------------------------------------------- #
class FakeSender:
    def __init__(self):
        self.sent = []

    def __call__(self, to, text):
        self.sent.append((to, text))
        return True


@pytest.fixture
def bot(monkeypatch):
    """handle_message with a registered sender, a fixed category and a fake WhatsApp sender."""
    sender = FakeSender()
    monkeypatch.setattr(srv, "send_text", sender)
    monkeypatch.setattr(srv, "get_principal", lambda phone: Principal(
        user_id="u1", phone=phone, name="Dev", is_active=True))
    monkeypatch.setattr(srv, "process_alert", lambda text, phone: AlertResult(
        "created", "Threshold alert created just for you."))
    monkeypatch.delattr(srv.inventory, "handle", raising=False)
    monkeypatch.setattr(srv, "handle_team_command", lambda text, principal: None)  # not a team command
    monkeypatch.setattr(srv, "finance_handle", lambda text, phone: "Sales today: ₹12,340 from 86 payments.")
    monkeypatch.setattr(srv, "finance_if_money", lambda text, phone: None)  # Fallback: not a money question
    monkeypatch.setattr(srv, "shop_if_question", lambda text, phone: None)  # ...nor a stock question
    monkeypatch.setattr(srv, "shop_command", lambda text, principal: None)  # not a sale being reported
    monkeypatch.setattr(srv, "shop_handle", lambda text, phone: "Toor Dal: 42 kg.")

    def set_category(category):
        monkeypatch.setattr(srv, "classify", lambda text: category)

    return SimpleNamespace(sender=sender, category=set_category)


def test_team_command_replies_without_the_classifier(bot, monkeypatch):
    monkeypatch.setattr(srv, "handle_team_command", lambda text, principal: "Done, you're now using B2.")
    monkeypatch.setattr(srv, "classify", boom)
    out = srv.handle_message(PHONE, "Dev", "2")
    assert (out.category, out.reply) == ("Team", "Done, you're now using B2.")


@pytest.mark.parametrize(
    "category, expected",
    [
        ("Alerts-workflow", "Threshold alert created just for you."),
        ("Financial-workflow", "Sales today: ₹12,340 from 86 payments."),
        ("Inventory-workflow", "Toor Dal: 42 kg."),
        ("Fallback", srv.HELP_REPLY),
        ("Something-new", srv.HELP_REPLY),  # unknown category from the classifier
    ],
)
def test_every_category_gets_a_reply(bot, category, expected):
    bot.category(category)
    out = srv.handle_message(PHONE, "Dev", "hello")
    assert (out.category, out.reply, out.sent) == (category, expected, True)
    assert bot.sender.sent == [(PHONE, expected)]


def test_timing_per_step(bot):
    bot.category("Fallback")
    assert set(srv.handle_message(PHONE, "Dev", "hello").ms) == {"identify", "classify", "workflow", "send"}


def test_not_an_alert_gets_help(bot, monkeypatch):
    bot.category("Alerts-workflow")
    monkeypatch.setattr(srv, "process_alert", lambda text, phone: AlertResult(
        "not_alert", "That doesn't look like an alert request."))
    assert srv.handle_message(PHONE, "Dev", "hello").reply == srv.HELP_REPLY


def test_empty_workflow_reply_gets_help(bot, monkeypatch):
    bot.category("Alerts-workflow")
    monkeypatch.setattr(srv, "process_alert", lambda text, phone: AlertResult("needs_clarification", ""))
    assert srv.handle_message(PHONE, "Dev", "hello").reply == srv.HELP_REPLY


def test_inventory_uses_the_teammates_handle_when_it_exists(bot, monkeypatch):
    bot.category("Inventory-workflow")
    monkeypatch.setattr(srv.inventory, "handle", lambda text, phone: "Sugar: 8 kg left.", raising=False)
    assert srv.handle_message(PHONE, "Dev", "sugar stock?").reply == "Sugar: 8 kg left."


def boom(*args, **kwargs):
    raise RuntimeError("connection to db-host:5432 refused")


@pytest.mark.parametrize("broken", ["classify", "process_alert"])
def test_errors_get_a_generic_reply_without_details(bot, monkeypatch, broken):
    bot.category("Alerts-workflow")
    monkeypatch.setattr(srv, broken, boom)
    out = srv.handle_message(PHONE, "Dev", "alert me when rice is below 10 kg")
    assert out.reply == srv.ERROR_REPLY and "db-host" in out.error
    assert bot.sender.sent == [(PHONE, srv.ERROR_REPLY)]


def test_stop_skips_the_classifier(bot, monkeypatch):
    monkeypatch.setattr(srv, "classify", boom)
    monkeypatch.setattr(srv, "stop_latest", lambda phone: "Done - the alert has been removed.")
    out = srv.handle_message(PHONE, "Dev", "STOP")
    assert (out.category, out.reply) == ("STOP", "Done - the alert has been removed.")


@pytest.mark.parametrize("principal", [None, Principal(user_id="u1", phone=PHONE, name="Old", is_active=False)])
def test_unregistered_or_inactive_numbers_get_no_reply(bot, monkeypatch, principal):
    monkeypatch.setattr(srv, "get_principal", lambda phone: principal)
    bot.category("Fallback")
    assert srv.handle_message(PHONE, "Dev", "hello").reply is None
    assert bot.sender.sent == []


def test_lookup_failure_gets_no_reply(bot, monkeypatch):
    monkeypatch.setattr(srv, "get_principal", boom)  # can't tell if the sender is registered
    assert srv.handle_message(PHONE, "Dev", "hello").reply is None
    assert bot.sender.sent == []


def test_rate_limit_notice_only_for_registered_users(bot, monkeypatch):
    srv.send_rate_limit_notice(PHONE)
    monkeypatch.setattr(srv, "get_principal", lambda phone: None)
    srv.send_rate_limit_notice("919999999999")
    assert bot.sender.sent == [(PHONE, srv.TOO_MANY_REPLY)]


def test_money_question_filed_under_fallback_still_gets_a_finance_answer(bot, monkeypatch):
    bot.category("Fallback")
    reply = "Top customers this month:\n1. Selvi: ₹4,560"
    monkeypatch.setattr(srv, "finance_if_money", lambda text, phone: reply)
    out = srv.handle_message(PHONE, "Dev", "Who are my top customers this month?")
    assert out.reply == reply


def test_fallback_check_failing_still_gets_help(bot, monkeypatch):
    bot.category("Fallback")
    monkeypatch.setattr(srv, "finance_if_money", boom)
    assert srv.handle_message(PHONE, "Dev", "hi").reply == srv.HELP_REPLY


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
