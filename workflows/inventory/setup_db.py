"""One-time (re-runnable) database setup for the inventory workflow, on the bot's DATABASE_URL.

    python -m workflows.inventory.setup_db --dataset ../merchant_bot_dataset_next

1. Shop data (products, stock, sales, purchases, suppliers ...) from the merchant_bot dataset, if not loaded yet.
2. db/schema.sql (RBAC + alerts tables), unchanged - it is idempotent.
3. workflows/inventory/sql/*.sql: stock triggers (stock never below 0), bill_extractions, shop_memory, undo,
   stock_alerts.
   Then workflows/alerts/sql/cdc.sql: publication dbz_alerts, kept by a trigger to only the tables that
   active alerts need (metric -> table map from workflows/alerts/metrics.py).
4. Links the dataset's shops to RBAC: every merchant becomes a business (business_id = merchant_id) with a
   "Stock" (inventory) and an "Accounts" (finance) department; employees become users (WhatsApp number with 91);
   owner -> owner, employee -> staff in Stock. Then drops the cached RBAC entries for those numbers.
   The dev seed (python -m db.seed) is separate and can be run before or after this.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from workflows.inventory.store import connect

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

# dataset tables in load order, with the CSV column list where it differs from the table
COPY = [("merchants", None), ("employees", None), ("suppliers", None), ("products", None), ("price_history", None),
        ("customers", None), ("calendar", None), ("sales", None), ("sale_items", None), ("settlements", None),
        ("payments", None), ("bank_ledger", "merchant_id,ts,description,category,amount,balance_after,ref"),
        ("cash_book", None),
        ("purchases", "purchase_id,merchant_id,supplier_id,supplier_name,bill_no,bill_date,delivered_at,doc_type,"
                      "line_count,subtotal,discount,gst_total,round_off,total,payment_terms,ordered_on,paid_at,"
                      "paid_via,paid_status"),
        ("purchase_items", None), ("supplier_payments", None), ("inventory", None),
        ("inventory_movements", "merchant_id,sku,date,type,qty,ref_id"), ("daily_stock", None), ("production", None),
        ("stockout_events", "merchant_id,sku,ts,qty_wanted,customer_id"), ("wishlists", None), ("khata_entries", None),
        ("alert_rules", None), ("daily_summary", None)]


def has_table(conn, name) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",)).fetchone()[0]


def load_dataset(conn, dataset: Path) -> None:
    print(f"loading shop data from {dataset} (about a minute)")
    conn.execute((dataset / "db" / "schema.sql").read_text(encoding="utf8"))
    for table, cols in COPY:
        src = dataset / "data" / f"{table}.csv"
        with conn.cursor().copy(f"COPY {table} {f'({cols})' if cols else ''} FROM STDIN "
                                "WITH (FORMAT csv, HEADER true, NULL '')") as cp, open(src, "rb") as f:
            while chunk := f.read(1 << 20):
                cp.write(chunk)
        print(f"  {table}")
    conn.execute((dataset / "db" / "post_load.sql").read_text(encoding="utf8"))


def link_rbac(conn) -> list[str]:
    shops = conn.execute("SELECT merchant_id, name, coalesce(category, 'kirana') FROM merchants ORDER BY 1").fetchall()
    for m, name, cat in shops:
        conn.execute("INSERT INTO businesses (business_id, name, business_type) VALUES (%s,%s,%s) "
                     "ON CONFLICT (business_id) DO UPDATE SET name=EXCLUDED.name, business_type=EXCLUDED.business_type",
                     (m, name, cat))
        for dep, dname, domain in ((f"dep_{m}_inv", "Stock", "inventory"), (f"dep_{m}_fin", "Accounts", "finance")):
            conn.execute("INSERT INTO departments (department_id, business_id, name, domain) VALUES (%s,%s,%s,%s) "
                         "ON CONFLICT (department_id) DO NOTHING", (dep, m, dname, domain))
    phones = []
    for emp, m, name, role, phone in conn.execute(
            "SELECT employee_id, merchant_id, name, role, phone FROM employees WHERE phone IS NOT NULL ORDER BY 1").fetchall():
        p = "91" + phone[-10:]
        phones.append(p)
        conn.execute("INSERT INTO users (user_id, phone, name) VALUES (%s,%s,%s) ON CONFLICT (user_id) "
                     "DO UPDATE SET phone=EXCLUDED.phone, name=EXCLUDED.name", (emp, p, name))
        conn.execute("DELETE FROM memberships WHERE user_id=%s AND business_id=%s", (emp, m))
        if role == "owner":
            conn.execute("INSERT INTO memberships (user_id, business_id, role) VALUES (%s,%s,'owner')", (emp, m))
        else:
            conn.execute("INSERT INTO memberships (user_id, business_id, role, department_id) "
                         "VALUES (%s,%s,'staff',%s)", (emp, m, f"dep_{m}_inv"))
    print(f"linked {len(shops)} shops and {len(phones)} people to RBAC")
    return phones


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", type=Path, help="path to merchant_bot_dataset_next (only needed for the first load)")
    a = ap.parse_args(argv)
    with connect() as conn:
        if not has_table(conn, "inventory"):
            if not a.dataset:
                raise SystemExit("Shop data is not loaded yet: pass --dataset <path to merchant_bot_dataset_next>")
            load_dataset(conn, a.dataset)
        conn.execute((REPO / "db" / "schema.sql").read_text(encoding="utf8"))
        print("applied db/schema.sql")
        for f in sorted((HERE / "sql").glob("*.sql")):
            conn.execute(f.read_text(encoding="utf8"))
            print(f"applied {f.relative_to(REPO)}")
        conn.execute((REPO / "workflows" / "alerts" / "sql" / "cdc.sql").read_text(encoding="utf8"))
        from workflows.alerts.metrics import install
        install(conn)
        print("applied workflows/alerts/sql/cdc.sql; Debezium streams:",
              ", ".join(conn.execute("SELECT alerts_wanted_tables()").fetchone()[0]) or "(nothing yet)")
        phones = link_rbac(conn)
    from rbac import invalidate_users
    invalidate_users(phones)


if __name__ == "__main__":
    main()
