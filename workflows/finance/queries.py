"""
Finance numbers from the transactions table: fixed, parameterised SQL only (the LLM never writes SQL).

Every function returns numbers, not text, and takes the business, a time range [start, end) and `now`
(the end is never later than now, so "today" means "today so far").

"Sales" are completed bills (any payment mode) for shops with bills - the shop dataset loaded by
workflows.inventory.setup_db and kept current by data.unify. Shops with only UPI data (data/synthetic/) fall
back to their UPI payments. "Collections" are always successful customer UPI payments:
    direction = 'credit' AND status = 'success' AND counterparty_type = 'customer'
(personal transfers from family and supplier payments are neither).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from db import get_conn

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))


@dataclass
class Totals:
    amount: Decimal
    count: int
    noun: str = "payment"   # what was counted: "payment" or "bill"


@dataclass
class Range:
    start: datetime   # inclusive
    end: datetime     # exclusive
    label: str        # "today", "this week", "1-7 Nov" ...


@dataclass
class Payer:
    name: str
    vpa: str
    amount: Decimal
    count: int


# --------------------------------------------------------------------------- #
# Time ranges (IST)
# --------------------------------------------------------------------------- #
def _midnight(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=TZ)


def _months_back(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    month_days = [31, 29 if (y % 4 == 0 and y % 100 != 0) or y % 400 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31,
                  30, 31]
    return date(y, m + 1, min(d.day, month_days[m]))


def period_range(period: str, now: datetime, start: Optional[date] = None, end: Optional[date] = None) -> Range:
    """The [start, end) of a named period, ending no later than now."""
    now = now.astimezone(TZ)
    today = now.date()
    if period == "today":
        first, last, label = today, today, "today"
    elif period == "yesterday":
        first = last = today - timedelta(days=1)
        label = "yesterday"
    elif period == "this_week":
        first, last, label = today - timedelta(days=today.weekday()), today, "this week"
    elif period == "last_week":
        first = today - timedelta(days=today.weekday() + 7)
        last, label = first + timedelta(days=6), "last week"
    elif period == "this_month":
        first, last, label = today.replace(day=1), today, "this month"
    elif period == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        first, label = last.replace(day=1), "last month"
    elif period == "custom" and start and end:
        first, last = start, end
        label = f"{first:%d %b}" if first == last else f"{first:%d %b} to {last:%d %b}"
    else:
        raise ValueError(f"unknown period {period!r}")
    return Range(_midnight(first), min(_midnight(last + timedelta(days=1)), now), label)


def previous_range(r: Range, period: str, compare_to: str) -> Range:
    """The range to compare with, cut at the same point (today so far vs yesterday up to the same time)."""
    if compare_to == "same_day_last_week":
        shift, label = timedelta(days=7), f"last {r.start:%A}"   # "last Friday"
    elif period in ("this_month", "last_month"):
        start = _midnight(_months_back(r.start.date(), 1))
        return Range(start, start + (r.end - r.start), "the same days last month")
    elif period in ("this_week", "last_week"):
        shift, label = timedelta(days=7), "the same days last week" if period == "this_week" else "the week before"
    elif period in ("today", "yesterday"):
        shift = timedelta(days=1)
        label = "yesterday at this time" if period == "today" else "the day before"
    else:  # custom: the same number of days just before
        shift, label = timedelta(days=(r.end.date() - r.start.date()).days or 1), "the period before"
    return Range(r.start - shift, r.end - shift, label)


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #
_SALES = """
SELECT COALESCE(SUM(amount), 0) AS amount, COUNT(*) AS count FROM transactions
WHERE business_id = %(b)s AND direction = 'credit' AND status = %(status)s AND counterparty_type = 'customer'
  AND ts >= %(start)s AND ts < %(end)s
"""

_TOP = """
SELECT payer_name AS name, payer_vpa AS vpa, SUM(amount) AS amount, COUNT(*) AS count FROM transactions
WHERE business_id = %(b)s AND direction = 'credit' AND status = 'success' AND counterparty_type = 'customer'
  AND ts >= %(start)s AND ts < %(end)s
GROUP BY payer_name, payer_vpa
ORDER BY SUM(amount) DESC, payer_vpa
LIMIT %(n)s
"""


def _params(business_id: str, start: datetime, end: datetime, now: Optional[datetime], **extra) -> dict:
    end = min(end, now) if now else end
    return {"b": business_id, "start": start, "end": end, **extra}


_BILLS = f"""
SELECT COALESCE(SUM(total), 0) AS amount, COUNT(*) AS count FROM sales
WHERE merchant_id = %(b)s AND status = 'completed'
  AND ts >= (%(start)s::timestamptz AT TIME ZONE '{TZ.key}') AND ts < (%(end)s::timestamptz AT TIME ZONE '{TZ.key}')
"""


def _has_rows(table: str, column: str, business_id: str) -> bool:
    """Does the shop dataset table exist and have rows for this business? (Fixed table/column names only.)"""
    with get_conn() as conn:
        if not conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{table}",)).fetchone()["ok"]:
            return False
        return conn.execute(f"SELECT 1 FROM {table} WHERE {column} = %s LIMIT 1", (business_id,)).fetchone() is not None


def has_bills(business_id: str) -> bool:
    return _has_rows("sales", "merchant_id", business_id)


def sales(business_id: str, start: datetime, end: datetime, now: Optional[datetime] = None) -> Totals:
    """Completed bills if the shop has bills, else successful customer UPI payments."""
    if has_bills(business_id):
        with get_conn() as conn:
            row = conn.execute(_BILLS, _params(business_id, start, end, now)).fetchone()
        return Totals(row["amount"], row["count"], "bill")
    return collections(business_id, start, end, now)


def collections(business_id: str, start: datetime, end: datetime, now: Optional[datetime] = None) -> Totals:
    """Successful customer UPI payments ("how much came in by UPI")."""
    with get_conn() as conn:
        row = conn.execute(_SALES, _params(business_id, start, end, now, status="success")).fetchone()
    return Totals(row["amount"], row["count"])


def failed_payments(business_id: str, start: datetime, end: datetime, now: Optional[datetime] = None) -> Totals:
    with get_conn() as conn:
        row = conn.execute(_SALES, _params(business_id, start, end, now, status="failed")).fetchone()
    return Totals(row["amount"], row["count"])


def top_customers(business_id: str, start: datetime, end: datetime, now: Optional[datetime] = None,
                  limit: int = 5) -> list[Payer]:
    with get_conn() as conn:
        rows = conn.execute(_TOP, _params(business_id, start, end, now, n=limit)).fetchall()
    return [Payer(**r) for r in rows]


def settled_today(business_id: str, now: datetime) -> Totals:
    """What reached the bank today: the shop's settlement records if it has them, else a mocked T+1
    (yesterday's UPI collections)."""
    today = now.astimezone(TZ).date()
    if _has_rows("settlements", "merchant_id", business_id):
        with get_conn() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(net_amount), 0) AS amount, COALESCE(SUM(txn_count), 0)::int AS count
                   FROM settlements WHERE merchant_id = %s AND settle_date = %s AND status = 'SETTLED'""",
                (business_id, today)).fetchone()
        return Totals(row["amount"], row["count"])
    return collections(business_id, _midnight(today - timedelta(days=1)), _midnight(today))


def bank_balance(business_id: str, now: datetime) -> Optional[tuple[Decimal, datetime]]:
    """(balance, as of) from the shop's bank statement feed, or None if we don't have one."""
    if not _has_rows("bank_ledger", "merchant_id", business_id):
        return None
    with get_conn() as conn:
        row = conn.execute(
            """SELECT balance_after, ts FROM bank_ledger
               WHERE merchant_id = %s AND ts <= %s::timestamptz AT TIME ZONE %s ORDER BY ts DESC, entry_id DESC
               LIMIT 1""", (business_id, now, TZ.key)).fetchone()
    return (row["balance_after"], row["ts"]) if row else None
