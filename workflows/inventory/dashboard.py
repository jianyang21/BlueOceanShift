"""Shop dashboard: a private page per shop, opened from the link in the Sunday WhatsApp report.

    link(merchant_id, user_id) -> url        signed, expires after LINK_DAYS (owners only)
    bp                                       Flask blueprint, registered by whatsapp_bridge on the bot's server

    GET /d/<token>                        the page (dashboard.html)
    GET /d/<token>/api/report?period=     week | month | quarter | year  (report.build)
    GET /d/<token>/api/item/<sku>         one item over 12 months       (report.item_detail)
    GET /d/<token>/api/search?q=          find items: English, Tamil, Tanglish (search.search)

A token is "<base64 json {b, u, e}>.<hmac>" signed with the secret in dashboard_secret. Every request checks
the signature, the expiry, and that the person is STILL an active owner of that shop (so removing an owner
cuts off their old links too).

Env: DASHBOARD_URL - the public address of this server (e.g. your ngrok URL); default http://localhost:3000.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from functools import cache
from pathlib import Path

from flask import Blueprint, Response, abort, jsonify, request

from workflows.inventory import report, search
from workflows.inventory.store import db

LINK_DAYS = 8                    # a week's report link stays valid until the next one arrives
PAGE = Path(__file__).with_name("dashboard.html")
bp = Blueprint("inventory_dashboard", __name__)


# ---------------------------------------------------------------- signed links

@cache
def _secret() -> bytes:
    db().execute("INSERT INTO dashboard_secret (id, secret) VALUES (1, %s) ON CONFLICT (id) DO NOTHING",
                 (secrets.token_hex(32),))
    return db().execute("SELECT secret FROM dashboard_secret WHERE id = 1").fetchone()[0].encode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(merchant_id: str, user_id: str, days: float = LINK_DAYS, now: float | None = None) -> str:
    body = _b64(json.dumps({"b": merchant_id, "u": user_id, "e": int((now or time.time()) + days * 86400)},
                           separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest()[:18])}"


def read_token(token: str, now: float | None = None) -> tuple[str, str] | None:
    """(merchant_id, user_id) for a valid, unexpired token of a current owner; None otherwise."""
    try:
        body, sig = token.split(".")
        good = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest()[:18])
        if not hmac.compare_digest(sig, good):
            return None
        d = json.loads(_unb64(body))
        if d["e"] < (now or time.time()):
            return None
    except (ValueError, KeyError, json.JSONDecodeError):
        return None
    if not is_owner(d["b"], d["u"]):
        return None
    return d["b"], d["u"]


def is_owner(merchant_id: str, user_id: str) -> bool:
    return db().execute(
        """SELECT 1 FROM memberships m JOIN users u USING (user_id)
           WHERE m.business_id=%s AND m.user_id=%s AND m.role='owner' AND m.is_active AND u.is_active
             AND (m.valid_until IS NULL OR m.valid_until > now())""", (merchant_id, user_id)).fetchone() is not None


def owners(merchant_id: str) -> list[tuple[str, str]]:
    """(user_id, phone) of the shop's current owners."""
    return db().execute(
        """SELECT u.user_id, u.phone FROM memberships m JOIN users u USING (user_id)
           WHERE m.business_id=%s AND m.role='owner' AND m.is_active AND u.is_active
             AND (m.valid_until IS NULL OR m.valid_until > now()) ORDER BY u.user_id""", (merchant_id,)).fetchall()


def base_url() -> str:
    return os.getenv("DASHBOARD_URL", "http://localhost:3000").rstrip("/")


def link(merchant_id: str, user_id: str) -> str:
    return f"{base_url()}/d/{make_token(merchant_id, user_id)}"


# ---------------------------------------------------------------- routes

EXPIRED = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Link expired</title><body style="font:18px/1.5 system-ui;margin:0;padding:32px 20px;background:#f6f5f2;color:#222">
<h2 style="margin-top:0">This link has expired</h2>
<p>Shop report links work for 8 days. Send <b>report</b> to the bot on WhatsApp to get a new one.</p></body>"""


def _who(token: str) -> tuple[str, str]:
    who = read_token(token)
    if who is None:
        abort(Response(EXPIRED, status=403, mimetype="text/html"))
    return who


@bp.get("/d/<token>")
def page(token: str):
    _who(token)
    resp = Response(PAGE.read_text(encoding="utf-8"), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"         # the token is in the URL: don't leak it to the CDN
    return resp


@bp.get("/d/<token>/api/report")
def api_report(token: str):
    m, _ = _who(token)
    kind = request.args.get("period", "week")
    if kind not in report.PERIODS:
        abort(400)
    return jsonify(report.build(m, kind))


@bp.get("/d/<token>/api/item/<sku>")
def api_item(token: str, sku: str):
    m, _ = _who(token)
    detail = report.item_detail(m, sku)
    if detail is None:
        abort(404)
    return jsonify(detail)


@bp.get("/d/<token>/api/search")
def api_search(token: str):
    m, _ = _who(token)
    return jsonify(search.search(m, request.args.get("q", "")[:60]))
