"""
Authentication for Vonage webhooks (/webhooks/inbound and /webhooks/status).

The mode comes from the environment, read on every request (auth_mode()):
    jwt    - VONAGE_SIGNATURE_SECRET is set: Vonage's signed-webhook JWT must be valid
    token  - else WEBHOOK_TOKEN is set: the webhook URL must end in ?token=<WEBHOOK_TOKEN>
    open   - else APP_ENV=dev: everything is accepted (local testing only, warned at startup)
    closed - otherwise: everything is rejected

Signed webhooks: https://developer.vonage.com/en/messages/concepts/signed-webhooks
The JWT (Authorization: Bearer ...) is HS256 with the account's signature secret and carries
iat, jti, iss ("Vonage"), api_key and payload_hash (SHA-256 of the request body).
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Optional

import jwt
from dotenv import load_dotenv

load_dotenv()

MAX_AGE_SECONDS = 300    # reject tokens issued more than 5 minutes ago
CLOCK_SKEW_SECONDS = 60  # accept a sender clock this far ahead of ours


def auth_mode() -> str:
    """'jwt', 'token', 'open' or 'closed' - see the module docstring."""
    if os.getenv("VONAGE_SIGNATURE_SECRET"):
        return "jwt"
    if os.getenv("WEBHOOK_TOKEN"):
        return "token"
    if os.getenv("APP_ENV") == "dev":
        return "open"
    return "closed"


def _bearer(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    return auth_header.removeprefix("Bearer ").strip() or None


def verify_jwt(
    auth_header: Optional[str], body: bytes, *, secret: str, api_key: Optional[str],
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Check a Vonage signed-webhook JWT. Returns None if valid, else why not (for the log, never the user)."""
    token = _bearer(auth_header)
    if token is None:
        return "no Bearer token in the Authorization header"
    try:
        # Time checks are done below against `now`, so tests can freeze time.
        claims = jwt.decode(
            token, secret, algorithms=["HS256"],
            options={"verify_iat": False, "verify_exp": False, "verify_nbf": False,
                     "require": ["iat", "api_key", "payload_hash"]},
        )
    except jwt.InvalidTokenError as e:
        return f"invalid JWT ({e})"

    if claims.get("iss") != "Vonage":
        return f"unexpected issuer {claims.get('iss')!r}"
    if not api_key or claims["api_key"] != api_key:
        return "api_key doesn't match VONAGE_API_KEY"
    try:
        issued = float(claims["iat"])
    except (TypeError, ValueError):
        return "iat is not a timestamp"
    age = (now or datetime.now(timezone.utc)).timestamp() - issued
    if age > MAX_AGE_SECONDS:
        return f"token is {int(age)} s old (max {MAX_AGE_SECONDS} s)"
    if age < -CLOCK_SKEW_SECONDS:
        return "token was issued in the future"
    if not hmac.compare_digest(str(claims["payload_hash"]).lower(), hashlib.sha256(body).hexdigest()):
        return "payload_hash doesn't match the request body"
    return None


def verify_token(given: Optional[str], expected: str) -> Optional[str]:
    """Check the ?token= fallback. Returns None if it matches, else why not."""
    if not given:
        return "no ?token= on the webhook URL"
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return "wrong ?token="
    return None


def check_webhook(
    auth_header: Optional[str], body: bytes, token: Optional[str], now: Optional[datetime] = None
) -> Optional[str]:
    """Apply the current auth_mode() to one request. Returns None to accept it, else the reason to reject."""
    mode = auth_mode()
    if mode == "jwt":
        return verify_jwt(auth_header, body, secret=os.environ["VONAGE_SIGNATURE_SECRET"],
                          api_key=os.getenv("VONAGE_API_KEY"), now=now)
    if mode == "token":
        return verify_token(token, os.environ["WEBHOOK_TOKEN"])
    if mode == "open":
        return None
    return "no VONAGE_SIGNATURE_SECRET or WEBHOOK_TOKEN is set, and APP_ENV isn't dev"


def startup_warning() -> Optional[str]:
    """A loud warning for the server to print at startup, or None if the setup is fine."""
    mode = auth_mode()
    if mode == "open":
        return ("WARNING: webhooks are NOT authenticated (APP_ENV=dev and no VONAGE_SIGNATURE_SECRET or "
                "WEBHOOK_TOKEN). Anyone with the URL can post messages as any phone number.")
    if mode == "closed":
        return ("WARNING: every webhook will be rejected with 401. Set VONAGE_SIGNATURE_SECRET or "
                "WEBHOOK_TOKEN, or APP_ENV=dev for local testing.")
    if mode == "jwt" and not os.getenv("VONAGE_API_KEY"):
        return "WARNING: VONAGE_SIGNATURE_SECRET is set but VONAGE_API_KEY isn't, so every webhook will be rejected."
    return None


def describe_auth_header(auth_header: Optional[str]) -> str:
    """What arrived in the Authorization header, without the token itself. Used to learn if the sandbox signs."""
    token = _bearer(auth_header)
    if token is None:
        return "no Authorization: Bearer header (unsigned webhook)"
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return "Authorization: Bearer header that isn't a JWT"
    key_ok = claims.get("api_key") == os.getenv("VONAGE_API_KEY")
    return (f"signed webhook: iss={claims.get('iss')!r}, claims={sorted(claims)}, "
            f"api_key matches VONAGE_API_KEY: {'yes' if key_ok else 'no'}")
