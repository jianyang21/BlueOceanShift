"""
Seed dev RBAC data into Postgres (source of truth), then drop stale Redis entries.

    python -m db.seed

Safe to re-run: rows are upserted by fixed IDs and seeded users' memberships are rebuilt.
Phone numbers are fake (9198000000xx). Add your own WhatsApp number to SEED_USERS to test via the bot.
"""
from datetime import datetime, timezone

from db import get_conn
from rbac import invalidate_users

BUSINESSES = [
    ("biz_sharma", "Sharma Kirana Store", "kirana"),
    ("biz_megamart", "Pune Megamart", "supermarket"),
]

DEPARTMENTS = [  # (department_id, business_id, name, domain)
    ("dep_sharma_fin", "biz_sharma", "Billing", "finance"),
    ("dep_sharma_inv", "biz_sharma", "Stock", "inventory"),
    ("dep_mega_fin", "biz_megamart", "Accounts", "finance"),
    ("dep_mega_inv", "biz_megamart", "Warehouse", "inventory"),
]

SEED_USERS = [  # (user_id, phone, name)
    ("u_ramesh", "919800000001", "Ramesh Sharma"),
    ("u_sunil", "919800000002", "Sunil"),
    ("u_priya", "919800000010", "Priya Kulkarni"),
    ("u_arjun", "919800000011", "Arjun"),
    ("u_ravi", "919800000012", "Ravi"),
    ("u_meena", "919800000013", "Meena"),
    ("u_kiran", "919800000014", "Kiran"),
    ("u_deepak", "919800000015", "Deepak (Diwali helper)"),
    ("u_anil", "919800000020", "Anil (works at both stores)"),
]

MEMBERSHIPS = [  # (user_id, business_id, role, department_id, valid_until)
    # Sharma Kirana: owner + one helper
    ("u_ramesh", "biz_sharma", "owner", None, None),
    ("u_sunil", "biz_sharma", "staff", "dep_sharma_inv", None),
    # Pune Megamart: owner, a manager + staff per department, an expired seasonal helper
    ("u_priya", "biz_megamart", "owner", None, None),
    ("u_arjun", "biz_megamart", "dept_manager", "dep_mega_inv", None),
    ("u_ravi", "biz_megamart", "staff", "dep_mega_inv", None),
    ("u_meena", "biz_megamart", "dept_manager", "dep_mega_fin", None),
    ("u_kiran", "biz_megamart", "staff", "dep_mega_fin", None),
    ("u_deepak", "biz_megamart", "staff", "dep_mega_inv", datetime(2026, 11, 1, tzinfo=timezone.utc)),
    # Someone registered with two businesses
    ("u_anil", "biz_sharma", "staff", "dep_sharma_fin", None),
    ("u_anil", "biz_megamart", "staff", "dep_mega_fin", None),
]


def main() -> None:
    with get_conn() as conn:
        conn.cursor().executemany(
            """INSERT INTO businesses (business_id, name, business_type) VALUES (%s, %s, %s)
               ON CONFLICT (business_id) DO UPDATE SET name = EXCLUDED.name, business_type = EXCLUDED.business_type""",
            BUSINESSES,
        )
        conn.cursor().executemany(
            """INSERT INTO departments (department_id, business_id, name, domain) VALUES (%s, %s, %s, %s)
               ON CONFLICT (department_id) DO UPDATE SET name = EXCLUDED.name, domain = EXCLUDED.domain""",
            DEPARTMENTS,
        )
        conn.cursor().executemany(
            """INSERT INTO users (user_id, phone, name) VALUES (%s, %s, %s)
               ON CONFLICT (user_id) DO UPDATE SET phone = EXCLUDED.phone, name = EXCLUDED.name, is_active = TRUE""",
            SEED_USERS,
        )
        conn.execute("DELETE FROM memberships WHERE user_id = ANY(%s)", ([u[0] for u in SEED_USERS],))
        conn.cursor().executemany(
            """INSERT INTO memberships (user_id, business_id, role, department_id, valid_until)
               VALUES (%s, %s, %s, %s, %s)""",
            MEMBERSHIPS,
        )
    # Only after the commit: drop cached principals so the next lookup re-reads Postgres.
    invalidate_users([u[1] for u in SEED_USERS])
    print(f"Seeded {len(BUSINESSES)} businesses, {len(DEPARTMENTS)} departments, "
          f"{len(SEED_USERS)} users, {len(MEMBERSHIPS)} memberships.")


if __name__ == "__main__":
    main()
