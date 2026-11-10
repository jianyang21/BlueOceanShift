"""Offline: the webhook routes (auth, dedupe, rate limit) with the worker pool and Redis faked out."""
import hashlib
import json
import time

import jwt
import pytest

import whatsapp.server as srv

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
    assert post(web, payload={**MESSAGE, "message_type": "audio", "text": None}).status_code == 200
    assert web.pool.jobs == []
