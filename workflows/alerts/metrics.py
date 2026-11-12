"""What a threshold alert can watch: metric -> the table(s) it lives in and how to read its current value.

This registry is the single source of truth for CDC. `install(conn)` writes metric -> tables into
`alert_metric_tables`; a trigger on `alerts` (workflows/alerts/sql/cdc.sql) then keeps the Debezium
publication `dbz_alerts` to exactly the tables that active threshold alerts need. A table nobody has an
alert on is not streamed at all.

    metric   entity        table(s) streamed         value
    stock    item (sku)    inventory                 qty_on_hand
    price    item (sku)    products                  sell_price
    cost     item (sku)    products                  landed_cost
    sales    none          sales, sale_items         today's sales total (completed bills)
    sales    item (sku)    sales, sale_items         today's quantity sold of that item
    balance  none          bank_ledger               latest balance_after

To add one: write a Metric below (tables + locate + value) and re-run setup (or `python -m workflows.alerts.metrics`).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

# locate(conn, table, row) -> (merchant_id, sku or None)   | None if the row can't be placed
Locate = Callable[[object, str, dict], Optional[tuple]]
# value(conn, merchant_id, sku or None) -> float | None    (None: nothing to compare, e.g. unknown item)
Value = Callable[[object, str, Optional[str]], Optional[float]]


@dataclass(frozen=True)
class Metric:
    name: str
    aliases: tuple[str, ...]
    tables: tuple[str, ...]
    entity: str                 # "required" (per item), "none" (whole business), "optional"
    locate: Locate
    value: Value
    unit: Callable[[object, str, Optional[str]], str] = lambda conn, m, sku: ""
    # Column in the changed row that IS the value (stock: qty_on_hand). When an event carries it, the evaluator
    # uses it instead of re-reading the DB, so every change is judged in order - a backlog after an outage
    # doesn't collapse a dip-and-recover into one final value. None for totals (sales) that need a query.
    row_column: Optional[str] = None

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def _one(conn, sql, args):
    row = conn.execute(sql, args).fetchone()
    if row is None:
        return None
    v = row[0] if not isinstance(row, dict) else next(iter(row.values()))
    return None if v is None else float(v)


def _by_sku(conn, table, row):
    return (row["merchant_id"], row.get("sku")) if row.get("merchant_id") else None


def _by_merchant(conn, table, row):
    return (row["merchant_id"], None) if row.get("merchant_id") else None


def _sales_locate(conn, table, row):
    if table == "sales":
        return _by_merchant(conn, table, row)
    # sale_items has no merchant_id: find it through the bill
    if not row.get("sale_id"):
        return None
    r = conn.execute("SELECT merchant_id FROM sales WHERE sale_id=%s", (row["sale_id"],)).fetchone()
    if r is None:
        return None
    return ((r["merchant_id"] if isinstance(r, dict) else r[0]), row.get("sku"))


def _sales_value(conn, m, sku):
    today = "s.ts >= current_date AND s.ts < current_date + 1 AND coalesce(s.status, 'completed') <> 'cancelled'"
    if sku is None:
        return _one(conn, f"SELECT coalesce(sum(s.total), 0) FROM sales s WHERE s.merchant_id=%s AND {today}", (m,))
    return _one(conn, "SELECT coalesce(sum(si.qty), 0) FROM sale_items si JOIN sales s USING (sale_id) "
                      f"WHERE s.merchant_id=%s AND si.sku=%s AND {today}", (m, sku))


def _item_unit(conn, m, sku):
    if not sku:
        return "₹"
    r = conn.execute("SELECT unit FROM products WHERE merchant_id=%s AND sku=%s", (m, sku)).fetchone()
    return ((r["unit"] if isinstance(r, dict) else r[0]) or "") if r else ""


METRICS: tuple[Metric, ...] = (
    Metric("stock", ("quantity", "qty", "inventory", "units", "count", "stock level"), ("inventory",), "required",
           _by_sku,
           lambda c, m, s: _one(c, "SELECT qty_on_hand FROM inventory WHERE merchant_id=%s AND sku=%s", (m, s)),
           unit=_item_unit, row_column="qty_on_hand"),
    Metric("price", ("selling price", "sell price", "sell_price", "mrp", "rate", "sale price"), ("products",),
           "required", _by_sku,
           lambda c, m, s: _one(c, "SELECT sell_price FROM products WHERE merchant_id=%s AND sku=%s", (m, s)),
           unit=lambda c, m, s: "₹", row_column="sell_price"),
    Metric("cost", ("landed cost", "landed_cost", "purchase price", "buying price", "cost price"), ("products",),
           "required", _by_sku,
           lambda c, m, s: _one(c, "SELECT landed_cost FROM products WHERE merchant_id=%s AND sku=%s", (m, s)),
           unit=lambda c, m, s: "₹", row_column="landed_cost"),
    Metric("sales", ("sale", "revenue", "turnover", "daily sales", "today's sales", "sales total"),
           ("sales", "sale_items"), "optional", _sales_locate, _sales_value, unit=_item_unit),
    Metric("balance", ("bank balance", "account balance", "bank", "bank_balance"), ("bank_ledger",), "none",
           _by_merchant,
           lambda c, m, s: _one(c, "SELECT balance_after FROM bank_ledger WHERE merchant_id=%s "
                                   "ORDER BY ts DESC LIMIT 1", (m,)),
           unit=lambda c, m, s: "₹", row_column="balance_after"),
)

_BY_NAME = {n: mt for mt in METRICS for n in mt.names}


def metric(name: Optional[str]) -> Optional[Metric]:
    """'Stock' / 'bank balance' -> its Metric, or None when we can't watch it yet."""
    return _BY_NAME.get((name or "").strip().lower())


def for_table(table: str) -> list[Metric]:
    return [mt for mt in METRICS if table in mt.tables]


def all_tables() -> set[str]:
    return {t for mt in METRICS for t in mt.tables}


def install(conn) -> int:
    """Write metric name/alias -> tables into alert_metric_tables (read by the publication trigger)."""
    rows = [(n, list(mt.tables)) for mt in METRICS for n in mt.names]
    conn.execute("DELETE FROM alert_metric_tables")
    for n, tables in rows:
        conn.execute("INSERT INTO alert_metric_tables (metric, tables) VALUES (%s, %s)", (n, tables))
    conn.execute("SELECT alerts_sync_publication_now()")
    return len(rows)


if __name__ == "__main__":
    from workflows.inventory.store import connect
    with connect() as c:
        print(f"installed {install(c)} metric names;",
              "dbz_alerts streams:", c.execute("SELECT alerts_sync_publication_now()").fetchone()[0])
