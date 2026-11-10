"""Offline: Vonage signed-webhook JWT, the ?token= fallback, and the mode picked from the environment."""
import hashlib
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from whatsapp.security import auth_mode, check_webhook, describe_auth_header, verify_jwt, verify_token

SECRET = "test-signature-secret-0123456789abcdef"  # >= 32 bytes, so PyJWT doesn't warn
API_KEY = "abcd1234"
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
BODY = b'{"message_uuid":"m-1","message_type":"text","text":"hi","from":"919800000090"}'


def bearer(body=BODY, secret=SECRET, drop=(), **claims):
    payload = {"iat": int(NOW.timestamp()), "jti": "j-1", "iss": "Vonage", "api_key": API_KEY,
               "payload_hash": hashlib.sha256(body).hexdigest(), **claims}
    for name in drop:
        payload.pop(name)
    return "Bearer " + jwt.encode(payload, secret, algorithm="HS256")


def check(auth_header, body=BODY, now=NOW):
    return verify_jwt(auth_header, body, secret=SECRET, api_key=API_KEY, now=now)


def test_valid_jwt():
    assert check(bearer()) is None


def test_hash_compare_ignores_hex_case():
    assert check(bearer(payload_hash=hashlib.sha256(BODY).hexdigest().upper())) is None


@pytest.mark.parametrize(
    "auth_header, body, now, reason",
    [
        (bearer(secret="another-secret-0123456789abcdef-xyz"), BODY, NOW, "invalid JWT"),   # bad signature
        (bearer(), BODY.replace(b"hi", b"pay"), NOW, "payload_hash"),                       # tampered body
        (bearer(), BODY, NOW + timedelta(seconds=301), "s old"),                            # stale iat
        (bearer(), BODY, NOW - timedelta(seconds=120), "future"),                           # iat ahead of us
        (bearer(api_key="someone-else"), BODY, NOW, "api_key"),                             # wrong account
        (bearer(iss="NotVonage"), BODY, NOW, "issuer"),
        (bearer(drop=["payload_hash"]), BODY, NOW, "invalid JWT"),                          # required claim
        (bearer(drop=["iat"]), BODY, NOW, "invalid JWT"),
        (bearer(iat="yesterday"), BODY, NOW, "not a timestamp"),
        (None, BODY, NOW, "no Bearer"),
        ("Basic dXNlcjpwYXNz", BODY, NOW, "no Bearer"),
        ("Bearer not-a-jwt", BODY, NOW, "invalid JWT"),
    ],
)
def test_bad_jwt_is_rejected(auth_header, body, now, reason):
    assert reason in check(auth_header, body, now)


def test_iat_just_inside_the_window():
    assert check(bearer(), now=NOW + timedelta(seconds=300)) is None
    assert check(bearer(), now=NOW - timedelta(seconds=60)) is None


def test_missing_api_key_setting_rejects():
    assert "api_key" in verify_jwt(bearer(), BODY, secret=SECRET, api_key=None, now=NOW)


@pytest.mark.parametrize("given, ok", [("s3cret-token", True), ("wrong", False), (None, False), ("", False)])
def test_token_fallback(given, ok):
    assert (verify_token(given, "s3cret-token") is None) is ok


# --------------------------------------------------------------------------- #
# Mode from the environment
# --------------------------------------------------------------------------- #
@pytest.fixture
def env(monkeypatch):
    for name in ("VONAGE_SIGNATURE_SECRET", "WEBHOOK_TOKEN", "APP_ENV", "VONAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def set_env(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_env


@pytest.mark.parametrize(
    "values, mode",
    [
        ({"VONAGE_SIGNATURE_SECRET": SECRET, "WEBHOOK_TOKEN": "t", "APP_ENV": "dev"}, "jwt"),
        ({"WEBHOOK_TOKEN": "t", "APP_ENV": "dev"}, "token"),
        ({"APP_ENV": "dev"}, "open"),
        ({"APP_ENV": "prod"}, "closed"),
        ({}, "closed"),                       # unset APP_ENV is treated as production
    ],
)
def test_auth_mode(env, values, mode):
    env(**values)
    assert auth_mode() == mode


def test_check_webhook_in_each_mode(env):
    env(APP_ENV="prod")
    assert check_webhook(None, BODY, None) is not None                       # closed
    env(APP_ENV="dev")
    assert check_webhook(None, BODY, None) is None                           # open
    env(WEBHOOK_TOKEN="t0k")
    assert check_webhook(None, BODY, "t0k") is None
    assert check_webhook(bearer(), BODY, None) is not None                   # a JWT doesn't replace the token
    env(VONAGE_SIGNATURE_SECRET=SECRET, VONAGE_API_KEY=API_KEY)
    assert check_webhook(bearer(), BODY, None, now=NOW) is None
    assert check_webhook(None, BODY, "t0k", now=NOW) is not None             # the token doesn't replace a JWT


def test_describe_auth_header_never_shows_the_token(env):
    env(VONAGE_API_KEY=API_KEY)
    header = bearer()
    text = describe_auth_header(header)
    assert "iss='Vonage'" in text and "matches VONAGE_API_KEY: yes" in text
    assert header.split()[1] not in text
    assert "unsigned" in describe_auth_header(None)
