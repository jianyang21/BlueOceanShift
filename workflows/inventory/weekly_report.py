"""The Sunday-night shop report: 4-5 insights on WhatsApp + a private dashboard link, to each shop's owners.

    python -m workflows.inventory.weekly_report --print M001     # show the message (sends nothing)
    python -m workflows.inventory.weekly_report --send M001      # send it now (still once per shop per week)
    python -m workflows.inventory.weekly_report                  # loop: sends every Sunday from SEND_AT

Also started in the background by the WhatsApp bridge. Each shop/week is claimed in report_runs before sending,
so restarts, several processes or a manual --send never send the same week twice.
Owners can also ask for it any time by sending "report" (workflows/inventory/ask.py).
"""
from __future__ import annotations

import datetime as dt
import sys
import threading
import time
from typing import Callable

from workflows.inventory import dashboard, report
from workflows.inventory.store import db

SEND_AT = dt.time(21, 0)          # Sunday 9 pm, in ALERT_TZ
SUNDAY = 6
CHECK_S = 300

Send = Callable[[str, str], bool]


def _send_whatsapp(to: str, text: str) -> bool:
    from whatsapp.sender import send_text
    return send_text(to, text)


def shops() -> list[str]:
    """Shops that have stock data and at least one owner."""
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        return []
    return [r[0] for r in db().execute(
        """SELECT DISTINCT p.merchant_id FROM products p JOIN memberships m ON m.business_id = p.merchant_id
           WHERE m.role = 'owner' AND m.is_active ORDER BY 1""").fetchall()]


def for_owner(merchant_id: str, user_id: str) -> str:
    return report.message(merchant_id, dashboard.link(merchant_id, user_id))


def send_shop(merchant_id: str, send: Send = _send_whatsapp, force: bool = False) -> int:
    """Send this week's report to the shop's owners. Returns how many got it (0 if already sent this week)."""
    period_end = report.period(merchant_id, "week").end - dt.timedelta(days=1)
    claimed = db().execute("INSERT INTO report_runs (business_id, period_end) VALUES (%s, %s) "
                           "ON CONFLICT DO NOTHING RETURNING business_id", (merchant_id, period_end)).fetchone()
    if not claimed and not force:
        return 0
    sent = sum(bool(send(phone, for_owner(merchant_id, uid))) for uid, phone in dashboard.owners(merchant_id))
    db().execute("UPDATE report_runs SET recipients=%s, sent_at=now() WHERE business_id=%s AND period_end=%s",
                 (sent, merchant_id, period_end))
    return sent


def due(now: dt.datetime) -> bool:
    local = now.astimezone(report.TZ)
    return local.weekday() == SUNDAY and local.time() >= SEND_AT


def run_once(now: dt.datetime | None = None, send: Send = _send_whatsapp) -> dict[str, int]:
    if not due(now or dt.datetime.now(report.TZ)):
        return {}
    out = {}
    for m in shops():
        try:
            n = send_shop(m, send)
            if n:
                out[m] = n
        except Exception as e:  # one shop failing must not stop the others
            print(f"[weekly report] {m} failed: {e!r}", flush=True)
    return out


def run_forever(check_s: int = CHECK_S) -> None:
    while True:
        try:
            for m, n in run_once().items():
                print(f"[weekly report] {m}: sent to {n} owner(s)", flush=True)
        except Exception as e:
            print(f"[weekly report] check failed: {e!r}", flush=True)
        time.sleep(check_s)


def start_background() -> threading.Thread:
    t = threading.Thread(target=run_forever, name="weekly-report", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args[:1] == ["--print"] and len(args) == 2:
        for uid, _ in dashboard.owners(args[1])[:1]:
            print(for_owner(args[1], uid))
    elif args[:1] == ["--send"] and len(args) == 2:
        print(f"sent to {send_shop(args[1])} owner(s) (0 = already sent this week)")
    elif not args:
        print(f"weekly report: Sundays from {SEND_AT:%H:%M} ({report.TZ})", flush=True)
        run_forever()
    else:
        sys.exit(__doc__)
