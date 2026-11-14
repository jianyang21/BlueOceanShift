"""What an advisory alert can watch: metric -> how to get its value for a day.

    metric           kind   item       source                        one day's value
    sales            flow   optional   sales / sale_items (bills)    total billed (₹); with an item: qty sold
    collections      flow   no         transactions (UPI)            money received from customers (₹)
    failed_payments  flow   no         transactions (UPI)            number of failed customer payments
    stock            level  required   inventory                     qty_on_hand, read each night

flow  = a total per day, computed from the source rows whenever it's needed (full history from day one).
level = a reading of "now". Past days can't be read back, so a reading is kept each night from the day the
        series is first watched (in daily_metrics, which workflows/alerts/series.py creates on its own).

To add a metric: write a SeriesMetric below. Detectors, the series store and the runner don't change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Optional

# flow:  days(conn, business_id, sku or None, first, last) -> {day: value} for days that have rows
Days = Callable[[object, str, Optional[str], date, date], dict]
# level: reading(conn, business_id, [sku or None, ...]) -> {sku or None: value} for the ones it can read
Reading = Callable[[object, str, list], dict]


@dataclass(frozen=True)
class SeriesMetric:
    name: str
    aliases: tuple[str, ...]
    kind: str                   # "flow" | "level"
    entity: str                 # "none" (whole business only), "optional", "required" (per item)
    source: str                 # table that must exist for this metric to be available
    noun: str                   # "sales" -> "Sales are slipping", "Maggi sales are slipping"
    fmt: str                    # "money" | "count" | "qty" (qty uses the item's unit)
    days: Optional[Days] = None
    reading: Optional[Reading] = None

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def _by_day(conn, sql: str, args: dict) -> dict:
    return {r["day"]: float(r["value"]) for r in conn.execute(sql, args).fetchall()}


def _range(b: str, first: date, last: date, **extra) -> dict:
    return {"b": b, "first": first, "end": last + timedelta(days=1), **extra}


# Bills. sales.ts is the shop's local time (timestamp without time zone), so ts::date is the shop's day.
def _sales_days(conn, b, sku, first, last):
    live = "coalesce(s.status, 'completed') <> 'cancelled'"
    if sku is None:
        return _by_day(conn, f"""SELECT s.ts::date AS day, sum(s.total) AS value FROM sales s
                                 WHERE s.merchant_id = %(b)s AND s.ts >= %(first)s AND s.ts < %(end)s AND {live}
                                 GROUP BY 1""", _range(b, first, last))
    return _by_day(conn, f"""SELECT s.ts::date AS day, sum(si.qty) AS value
                             FROM sales s JOIN sale_items si USING (sale_id)
                             WHERE s.merchant_id = %(b)s AND si.sku = %(sku)s
                               AND s.ts >= %(first)s AND s.ts < %(end)s AND {live}
                             GROUP BY 1""", _range(b, first, last, sku=sku))


# UPI payments. transactions.ts is timestamptz; series.connect() sets the session time zone to the shop's.
_UPI = """SELECT ts::date AS day, {agg} AS value FROM transactions
          WHERE business_id = %(b)s AND direction = 'credit' AND counterparty_type = 'customer'
            AND status = %(status)s AND ts >= %(first)s AND ts < %(end)s
          GROUP BY 1"""


def _collections_days(conn, b, sku, first, last):
    return _by_day(conn, _UPI.format(agg="sum(amount)"), _range(b, first, last, status="success"))


def _failed_days(conn, b, sku, first, last):
    return _by_day(conn, _UPI.format(agg="count(*)"), _range(b, first, last, status="failed"))


def _stock_reading(conn, b, skus):
    rows = conn.execute("SELECT sku, qty_on_hand FROM inventory WHERE merchant_id = %s AND sku = ANY(%s)",
                        (b, [s for s in skus if s])).fetchall()
    return {r["sku"]: float(r["qty_on_hand"]) for r in rows if r["qty_on_hand"] is not None}


METRICS: tuple[SeriesMetric, ...] = (
    SeriesMetric("sales", ("sale", "bills", "billing", "daily sales", "sales total", "revenue", "turnover",
                           "items sold", "qty sold", "quantity sold"),
                 "flow", "optional", "sales", "sales", "money", days=_sales_days),
    SeriesMetric("collections", ("collection", "upi", "upi collections", "upi payments", "payments received",
                                 "money received", "upi sales"),
                 "flow", "none", "transactions", "UPI collections", "money", days=_collections_days),
    SeriesMetric("failed_payments", ("failed payments", "failed payment", "failed transactions",
                                     "failed_transactions", "payment failures", "failed upi"),
                 "flow", "none", "transactions", "failed payments", "count", days=_failed_days),
    SeriesMetric("stock", ("stock level", "stock levels", "inventory", "qty", "quantity", "qty on hand"),
                 "level", "required", "inventory", "stock", "qty", reading=_stock_reading),
)

_BY_NAME = {n: mt for mt in METRICS for n in mt.names}


def metric(name: Optional[str]) -> Optional[SeriesMetric]:
    """'UPI payments' / 'Sales' -> its SeriesMetric, or None when advisories can't watch it yet."""
    return _BY_NAME.get((name or "").strip().lower())
