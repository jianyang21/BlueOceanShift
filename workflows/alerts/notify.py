"""
Deliver a triggered alert on WhatsApp, and handle "STOP" replies.

    from workflows.alerts.notify import fire_alert, stop_latest
    fire_alert(alert_id, "Rice stock is down to 15 kg (below 20 kg).")   # called by the evaluators
    stop_latest(phone)                                                     # called on a STOP reply

STOP applies to the alert the user was most recently notified about:
  - personal alert, or the user created it  -> alert deactivated (nobody gets it any more)
  - shared alert created by someone else    -> only this user is unsubscribed

Try it by hand (run from the repo root):
    python -m workflows.alerts.notify <alert_id> "Rice stock is down to 15 kg"
    python -m workflows.alerts.notify --latest <phone> "Rice stock is down to 15 kg"
"""
from __future__ import annotations

import sys
from typing import Callable, Optional

from db import get_conn
from rbac import audience, get_principal
from whatsapp.sender import send_text

STOP_WORDS = {"stop"}
STOP_HINT = "Reply STOP to stop this alert."


def is_stop(text: str) -> bool:
    """True for STOP / stop / Stop (surrounding spaces and a trailing '.' or '!' are ignored)."""
    return text.strip().rstrip(".!").strip().lower() in STOP_WORDS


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
    return [p for p in people if p["user_id"] not in stopped]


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


def main(argv: list[str]) -> None:
    if len(argv) >= 2 and argv[0] == "--latest":
        alert_id = _latest_alert_for(argv[1])
        if alert_id is None:
            sys.exit(f"No active alert created by {argv[1]}")
        argv = [alert_id, *argv[2:]]
    if not argv:
        sys.exit(__doc__)
    alert_id, text = argv[0], " ".join(argv[1:]) or "Your alert condition was met."
    n = fire_alert(alert_id, text)
    print(f"Alert {alert_id}: sent to {n} recipient(s).")


if __name__ == "__main__":
    main(sys.argv[1:])
