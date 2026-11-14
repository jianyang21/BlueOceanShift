"""
One dataset for the whole app: the inventory workflow's shop data (M001 Sri Murugan Stores, M002 Lakshmi Bakery &
Sweets, M003 Sri Sakthi Medicals) feeds every workflow - stock, bills, finance answers, alerts.

    python -m workflows.inventory.setup_db --dataset <path>   # once: load the shop dataset
    python -m data.unify                                        # then, on any day you demo (about a minute)

1. Moves every date in the shop dataset so its year of history ends TODAY (it is a fixed year). Finance answers
   and alerts never look past "now", so today's later hours stay hidden until the time comes. Rows the app
   created itself (WhatsApp bills and text sales "WA-...", stock recounts) are left alone.
2. Plants the demo scenarios on the bills (data/UNIFIED.md): amounts are scaled on chosen days; quantities and
   stock are not touched.
3. Planned payments (each shop's rent; Sri Murugan's weekly Aavin dairy payment) for the cash-flow scenario.
4. Copies the dataset's UPI payments into `transactions` (what "UPI collected", failed payments and top
   customers read), and supplier payments as debits.

Safe to re-run: on the same day it moves nothing and plants the same numbers. The three synthetic UPI-only
shops (data/synthetic/) are not touched.
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from db import get_conn

TZ_NAME = os.getenv("ALERT_TZ", "Asia/Kolkata")
TZ = ZoneInfo(TZ_NAME)
APP_ROWS = "'WA-%%'"  # ids of rows the app created (bills from photos, sales told by message)

# table: (date/timestamp columns, rows to leave alone)
SHIFT = {
    "sales": (["ts"], f"sale_id LIKE {APP_ROWS}"),
    "payments": (["created_at", "resolved_at"], None),
    "settlements": (["covers_date", "settle_date", "settled_at"], None),
    "bank_ledger": (["ts"], None),
    "cash_book": (["date"], None),
    "customers": (["opt_in_date", "first_seen"], None),
    "khata_entries": (["ts"], f"entry_id LIKE {APP_ROWS}"),
    "purchases": (["bill_date", "delivered_at", "ordered_on", "paid_at"], f"purchase_id LIKE {APP_ROWS}"),
    "supplier_payments": (["paid_at"], None),
    "inventory": (["nearest_expiry"], None),
    "inventory_movements": (["date"], f"coalesce(ref_id, '') LIKE {APP_ROWS} OR ref_id = 'whatsapp'"),
    "production": (["date"], None),
    "stockout_events": (["ts"], None),
    "wishlists": (["requested_at", "notified_at"], None),
}
SHIFT_KEYED = {"calendar": "date", "daily_stock": "date", "daily_summary": "date", "price_history": "effective_from"}
HOP = 36500  # days: where key columns are parked mid-shift so rows never collide

SLOW_DAY_TOTAL = 4_620               # M001, 2 days ago
YESTERDAY_VS_LAST_WEEK = 1.12        # M001
STOPPED_DAYS_AGO = 11                # an M001 regular who came every 3-5 days
DAIRY_SHORTFALL = 4_000              # M001, Monday's Aavin payment vs projected sales
DECLINE = 0.80                       # M002, last 7 days vs the 7 before


def shops(conn) -> list[str]:
    return [r["merchant_id"] for r in conn.execute("SELECT merchant_id FROM merchants ORDER BY 1").fetchall()]


def dataset_end(conn) -> date:
    """Last day of the dataset's own history (UPI payments are never created by the app)."""
    return conn.execute("SELECT max(created_at)::date AS d FROM payments").fetchone()["d"]


def _in_a_key(conn, table: str, col: str) -> bool:
    """Is this column part of a primary key or unique index? (Then shifted rows could collide mid-update.)"""
    return conn.execute(
        """SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
           WHERE i.indrelid = %s::regclass AND i.indisunique AND a.attname = %s LIMIT 1""", (table, col)).fetchone() is not None


def shift_dates(conn, days: int) -> None:
    tables = {**SHIFT, **{t: ([c], None) for t, c in SHIFT_KEYED.items()}}
    for table, (cols, skip) in tables.items():
        where = f" WHERE NOT ({skip})" if skip else ""
        for col in cols:
            if _in_a_key(conn, table, col):  # hop far ahead first, then back: no two rows ever share a key
                conn.execute(f"UPDATE {table} SET {col} = {col} + make_interval(days => %(n)s){where}", {"n": HOP})
                conn.execute(f"UPDATE {table} SET {col} = {col} - make_interval(days => %(n)s){where}",
                             {"n": HOP - days})
            else:
                conn.execute(f"UPDATE {table} SET {col} = {col} + make_interval(days => %(n)s){where}", {"n": days})
    conn.execute("UPDATE calendar SET weekday = to_char(date, 'Dy'), is_weekend = extract(isodow FROM date) >= 6")


# --------------------------------------------------------------------------- #
# Planted scenarios (on completed bills; the linked UPI payments are scaled with them)
# --------------------------------------------------------------------------- #
_DAY = "(ts::date = %(d)s AND merchant_id = %(m)s AND status = 'completed' AND sale_id NOT LIKE 'WA-%%')"


def day_sales(conn, merchant_id: str, day: date) -> float:
    return float(conn.execute(f"SELECT coalesce(sum(total), 0) AS t FROM sales WHERE {_DAY}",
                              {"d": day, "m": merchant_id}).fetchone()["t"])


def scale_day(conn, merchant_id: str, day: date, target: float) -> None:
    """Scale one day's bills (and their items and UPI payments) so the day's sales total `target`."""
    current = day_sales(conn, merchant_id, day)
    if not current:
        return
    f = {"f": target / current, "d": day, "m": merchant_id}
    conn.execute(f"UPDATE sale_items SET amount = round(amount * %(f)s::numeric, 2), unit_price = round(unit_price * %(f)s::numeric, 2) "
                 f"WHERE sale_id IN (SELECT sale_id FROM sales WHERE {_DAY})", f)
    conn.execute(f"UPDATE payments SET amount = round(amount * %(f)s::numeric, 2) "
                 f"WHERE sale_id IN (SELECT sale_id FROM sales WHERE {_DAY})", f)
    conn.execute(f"UPDATE sales SET total = round(total * %(f)s::numeric, 2) WHERE {_DAY}", f)
    # rounding: put the remaining paise on the day's biggest bill so the day adds up exactly
    conn.execute(
        f"""UPDATE sales SET total = total + (%(t)s::numeric - (SELECT sum(total) FROM sales WHERE {_DAY}))
            WHERE sale_id = (SELECT sale_id FROM sales WHERE {_DAY} ORDER BY total DESC, sale_id LIMIT 1)""",
        {**f, "t": round(target, 2)})


def projected_sales(conn, merchant_id: str, today: date) -> float:
    """Expected sales from today up to (not including) next Monday: per day, the average of the same
    weekday over the previous 4 weeks. The same rule as the SQL in data/UNIFIED.md."""
    ahead = [today + timedelta(days=i) for i in range(8 - today.isoweekday())]
    return sum(sum(day_sales(conn, merchant_id, d - timedelta(days=7 * k)) for k in (1, 2, 3, 4)) / 4 for d in ahead)


def stop_a_regular(conn, merchant_id: str, today: date) -> Optional[str]:
    """Pick the regular UPI payer who came every 3-5 days (most visits), and make them stop coming
    STOPPED_DAYS_AGO days ago: their later payments become one-off walk-ins. Returns their handle.
    Chosen from visits up to that day only, which stopping doesn't change, so every run picks the same person."""
    cutoff = today - timedelta(days=STOPPED_DAYS_AGO)
    row = conn.execute(
        """WITH visits AS (
               SELECT payer_vpa, created_at::date AS d FROM payments
               WHERE merchant_id = %(m)s AND method = 'UPI' AND status = 'SUCCESS' AND payer_vpa IS NOT NULL
                 AND created_at::date BETWEEN %(cut)s - 120 AND %(cut)s GROUP BY 1, 2)
           SELECT payer_vpa FROM visits GROUP BY payer_vpa
           HAVING count(*) >= 20 AND (max(d) - min(d))::numeric / (count(*) - 1) BETWEEN 3 AND 5
           ORDER BY count(*) DESC, payer_vpa LIMIT 1""", {"m": merchant_id, "cut": cutoff}).fetchone()
    if row is None:
        return None
    vpa = row["payer_vpa"]
    gone = {"m": merchant_id, "vpa": vpa, "cut": cutoff}
    conn.execute(
        """UPDATE sales SET customer_id = NULL WHERE sale_id IN (
               SELECT sale_id FROM payments WHERE merchant_id = %(m)s AND payer_vpa = %(vpa)s
                 AND created_at::date > %(cut)s)""", gone)
    conn.execute(
        """UPDATE payments SET payer_vpa = 'walkin.' || lower(txn_id) || '@okdemo', payer_name = NULL
           WHERE merchant_id = %(m)s AND payer_vpa = %(vpa)s AND created_at::date > %(cut)s""", gone)
    return vpa


def plant(conn, today: date) -> dict:
    d = lambda n: today - timedelta(days=n)  # noqa: E731
    planted = {}
    scale_day(conn, "M001", d(2), SLOW_DAY_TOTAL)
    scale_day(conn, "M001", d(1), day_sales(conn, "M001", d(8)) * YESTERDAY_VS_LAST_WEEK)
    planted["stopped_regular"] = stop_a_regular(conn, "M001", today)
    last = sum(day_sales(conn, "M002", d(n)) for n in range(1, 8))
    before = sum(day_sales(conn, "M002", d(n)) for n in range(8, 15))
    if last:
        f = DECLINE * before / last
        for n in range(1, 8):
            scale_day(conn, "M002", d(n), day_sales(conn, "M002", d(n)) * f)
    return planted


def planned_payments(conn, today: date) -> None:
    ids = shops(conn)
    conn.execute("DELETE FROM planned_payments WHERE business_id = ANY(%s) AND is_synthetic", (ids,))
    for m in conn.execute("SELECT merchant_id, rent, rent_day FROM merchants WHERE rent IS NOT NULL").fetchall():
        conn.execute("""INSERT INTO planned_payments (business_id, name, amount, schedule, day_of_month)
                        VALUES (%s, 'Shop rent', %s, 'monthly', %s)""",
                     (m["merchant_id"], m["rent"], min(m["rent_day"] or 1, 28)))
    dairy = round(projected_sales(conn, "M001", today) + DAIRY_SHORTFALL)
    conn.execute("""INSERT INTO planned_payments (business_id, name, amount, schedule, weekday)
                    VALUES ('M001', 'Aavin milk (dairy)', %s, 'weekly', 0)""", (dairy,))


def copy_payments(conn) -> int:
    """The dataset's UPI payments and supplier payments, in the shape finance answers and alerts read."""
    ids = shops(conn)
    conn.execute("DELETE FROM transactions WHERE business_id = ANY(%s) AND txn_id LIKE 'D%%'", (ids,))
    n = conn.execute(
        f"""INSERT INTO transactions (txn_id, business_id, ts, amount, direction, status, payer_vpa, payer_name,
                                      counterparty_type, is_synthetic)
            SELECT 'D' || txn_id, merchant_id, created_at AT TIME ZONE '{TZ_NAME}', amount, 'credit',
                   lower(status), payer_vpa, payer_name, 'customer', TRUE
            FROM payments WHERE method = 'UPI' AND status IN ('SUCCESS', 'FAILED') AND amount > 0""").rowcount
    n += conn.execute(
        f"""INSERT INTO transactions (txn_id, business_id, ts, amount, direction, status, payer_vpa, payer_name,
                                      counterparty_type, is_synthetic)
            SELECT 'DS' || p.payment_id, p.merchant_id, p.paid_at AT TIME ZONE '{TZ_NAME}', p.amount, 'debit',
                   'success', NULL, s.name, 'supplier', TRUE
            FROM supplier_payments p LEFT JOIN suppliers s USING (supplier_id)
            WHERE p.amount > 0 AND p.paid_at IS NOT NULL""").rowcount
    return n


def unify(today: Optional[date] = None) -> dict:
    today = today or datetime.now(TZ).date()
    with get_conn() as conn:
        if not conn.execute("SELECT to_regclass('public.payments') IS NOT NULL AS ok").fetchone()["ok"]:
            raise SystemExit("The shop dataset isn't loaded: run python -m workflows.inventory.setup_db --dataset <path>")
        end = dataset_end(conn)
        days = (today - end).days
        if days:
            shift_dates(conn, days)
        planted = plant(conn, today)
        planned_payments(conn, today)
        copied = copy_payments(conn)
        if conn.execute("SELECT to_regclass('public.daily_metrics') IS NOT NULL AS ok").fetchone()["ok"]:
            # advisory alerts cache one number per day (workflows/alerts/series.py); those days just moved or
            # were re-planted, so let the next check recompute them
            conn.execute("DELETE FROM daily_metrics WHERE business_id = ANY(%s)", (shops(conn),))
    return {"shifted_days": days, "rows_copied": copied, **planted}


def main(argv: Optional[list[str]] = None) -> None:
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    started = time.perf_counter()
    result = unify()
    print(f"Shop dataset moved {result['shifted_days']} day(s) forward (now ends today); "
          f"{result['rows_copied']:,} payments copied into transactions; "
          f"regular who stopped coming: {result['stopped_regular']}. Done in {time.perf_counter() - started:.0f} s.")


if __name__ == "__main__":
    main()
