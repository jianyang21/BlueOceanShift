"""
Deliver a triggered alert on WhatsApp, and handle "STOP" replies.

    from workflows.alerts.notify import fire_alert, stop_latest
    fire_alert(alert_id, "Rice stock is down to 15 kg (below 20 kg).")   # called by the evaluators
    stop_latest(phone)                                                     # called on a STOP reply

STOP applies to the alert the user was most recently notified about:
  - personal alert, or the user created it  -> alert deactivated (nobody gets it any more)
  - shared alert created by someone else    -> only this user is unsubscribed

Try it by hand (run from the repo root); without text, the alert's own words (source_text) are sent:
    python -m workflows.alerts.notify --id <alert_id> ["Rice stock is down to 15 kg"]
    python -m workflows.alerts.notify --latest <phone> ["..."]   # the latest alert this person created
It prints which alert the text went to, so a mismatch is visible. Normally workers/alert_runner.py fires alerts.
"""
from __future__ import annotations

import re
import sys
from typing import Callable, Optional

from db import get_conn
from rbac import Permission, audience, can, get_principal
from whatsapp.sender import send_text

STOP_WORDS = {"stop"}
STOP_HINT = "Reply STOP to stop this alert."
# What a spoken STOP may add ("Stop it.", "Stop this alert please"); naming something ("stop the rice alert")
# is a new request, not a reply to the last notification.
STOP_FILLER = {"it", "this", "that", "these", "alert", "alerts", "message", "messages", "please", "pls", "now",
               "thanks"}


def is_stop(text: str) -> bool:
    """True for STOP / stop / "Stop." / "Stop it." / "Stop this alert please" (a voice note's transcript)."""
    words = re.findall(r"[a-z]+", text.lower())
    return bool(words) and words[0] in STOP_WORDS and all(w in STOP_FILLER for w in words[1:])


def recipients(alert: dict) -> list[dict]:
    """Current recipients of an alert, minus anyone who replied STOP to it."""
    people = audience(
        alert["scope"],
        business_id=alert["business_id"],
        creator_user_id=alert["created_by"],
        department_id=alert["department_id"],
    )
    with get_conn() as conn:
        stopped = {
            r["user_id"]
            for r in conn.execute(
                "SELECT user_id FROM alert_unsubscribes WHERE alert_id = %s", (alert["alert_id"],)
            ).fetchall()
        }
    people = [p for p in people if p["user_id"] not in stopped]
    needed = required_permission(alert)
    if needed is None:
        return people
    # Finance alerts only reach people allowed to see that data, whoever the scope included.
    return [p for p in people if can(get_principal(p["phone"]), needed, alert["business_id"])]


def required_permission(alert: dict) -> Optional[Permission]:
    """What a person needs to receive this alert: FINANCE_PRIVATE for the bank balance, FINANCE_VIEW for
    other finance alerts (sales reports, sales thresholds), nothing for inventory and general ones."""
    if alert.get("domain") != "finance":
        return None
    rule = alert.get("rule") or {}
    about = f"{rule.get('metric') or ''} {rule.get('subject') or ''}".lower()
    return Permission.FINANCE_PRIVATE if "balance" in about else Permission.FINANCE_VIEW


def fire_alert(alert_id: str, text: str, send: Callable[[str, str], bool] = send_text) -> int:
    """Send a triggered alert to its recipients. Returns how many messages were sent."""
    with get_conn() as conn:
        alert = conn.execute(
            "SELECT * FROM alerts WHERE alert_id = %s AND is_active", (alert_id,)
        ).fetchone()
    if alert is None:
        return 0

    sent = 0
    for person in recipients(alert):
        if send(person["phone"], f"🔔 Alert: {text}\n\n{STOP_HINT}"):
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO alert_deliveries (alert_id, user_id) VALUES (%s, %s)",
                    (alert_id, person["user_id"]),
                )
            sent += 1
    return sent


def stop_latest(phone: str) -> str:
    """Stop the alert this user was most recently sent. Returns the reply to send back."""
    principal = get_principal(phone)
    if principal is None:
        return "You don't have any alerts to stop."
    user_id = principal.user_id

    with get_conn() as conn:
        alert = conn.execute(
            """SELECT a.alert_id, a.scope, a.created_by, a.source_text, a.is_active,
                      EXISTS (SELECT 1 FROM alert_unsubscribes s
                              WHERE s.alert_id = a.alert_id AND s.user_id = %(u)s) AS unsubscribed
               FROM alert_deliveries d JOIN alerts a USING (alert_id)
               WHERE d.user_id = %(u)s
               ORDER BY d.sent_at DESC, d.delivery_id DESC
               LIMIT 1""",
            {"u": user_id},
        ).fetchone()
        if alert is None:
            return "You don't have any alerts to stop."

        label = f'"{alert["source_text"]}"' if alert["source_text"] else "this alert"
        if not alert["is_active"] or alert["unsubscribed"]:
            return f"You've already stopped {label}."

        if alert["scope"] == "personal" or alert["created_by"] == user_id:
            conn.execute("UPDATE alerts SET is_active = FALSE WHERE alert_id = %s", (alert["alert_id"],))
            return f"Done - {label} has been removed. You won't get it any more."

        conn.execute(
            "INSERT INTO alert_unsubscribes (alert_id, user_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (alert["alert_id"], user_id),
        )
        return f"Done - you've been unsubscribed from {label}. Others still get it."


def _latest_alert_for(phone: str) -> Optional[str]:
    principal = get_principal(phone)
    if principal is None:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT alert_id FROM alerts WHERE created_by = %s AND is_active ORDER BY created_at DESC LIMIT 1",
            (principal.user_id,),
        ).fetchone()
    return row["alert_id"] if row else None


def _source_text(alert_id: str) -> Optional[str]:
    with get_conn() as conn:
        row = conn.execute("SELECT source_text FROM alerts WHERE alert_id = %s", (alert_id,)).fetchone()
    return row["source_text"] if row else None


def main(argv: list[str]) -> None:
    """--id <alert_id> [text] | --latest <phone> [text] | <alert_id> [text]. No text: the alert's own words."""
    if len(argv) >= 2 and argv[0] == "--latest":
        alert_id = _latest_alert_for(argv[1])
        if alert_id is None:
            sys.exit(f"No active alert created by {argv[1]}")
        argv = argv[2:]
    elif len(argv) >= 2 and argv[0] == "--id":
        alert_id, argv = argv[1], argv[2:]
    elif argv and not argv[0].startswith("--"):
        alert_id, argv = argv[0], argv[1:]
    else:
        sys.exit(__doc__)

    source = _source_text(alert_id)
    if source is None:
        sys.exit(f"No alert {alert_id}")
    text = " ".join(argv) or source
    # Show which alert this went to, so a mismatch (text meant for another alert) is visible.
    print(f'Alert {alert_id} ("{source}")')
    n = fire_alert(alert_id, text)
    print(f"  sent to {n} recipient(s): {text}")


if __name__ == "__main__":
    main(sys.argv[1:])
