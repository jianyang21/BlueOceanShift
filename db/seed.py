"""
Seed dev RBAC data into Postgres (source of truth), then drop stale Redis entries.

    python -m db.seed

Safe to re-run: rows are upserted by fixed IDs and seeded users' memberships are rebuilt.
The fixed phone numbers are fake (9198000000xx) and the tests rely on them.

To message the bot from your own phone, copy db/dev_users.example.json to
db/dev_users.local.json (gitignored), put your number in it and re-run this.
DEV_USERS_FILE points at a different file. Each entry is one membership.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from db import get_conn
from rbac import Role, invalidate_users, normalize_phone

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEV_USERS_FILE = "db/dev_users.local.json"

BUSINESSES = [
    ("biz_sharma", "Sharma Kirana Store", "kirana"),
    ("biz_megamart", "Pune Megamart", "supermarket"),
    ("biz_selvi_veg", "Selvi Vegetables", "vegetable_vendor"),  # one person, exempt goods only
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
    ("u_selvi", "919800000030", "Selvi K"),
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
    # Selvi Vegetables: a street vendor working alone (no departments)
    ("u_selvi", "biz_selvi_veg", "owner", None, None),
]


# --------------------------------------------------------------------------- #
# Optional local dev users (your own WhatsApp number), never committed
# --------------------------------------------------------------------------- #
class DevUser(BaseModel):
    """One entry in the dev users file: one person in one role."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    phone: str
    name: str
    business_id: str
    role: Role
    department_id: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def _normalise_phone(cls, v: str) -> str:
        phone = normalize_phone(v)
        if not 8 <= len(phone) <= 15:
            raise ValueError(f"{v!r} isn't a phone number; use digits with country code, e.g. 919876543210")
        return phone

    @model_validator(mode="after")
    def _owner_has_no_department(self) -> "DevUser":
        # Same rule as the owner_has_no_department constraint in db/schema.sql.
        if (self.role is Role.OWNER) != (self.department_id is None):
            raise ValueError('owners need "department_id": null; dept_manager and staff need a department_id')
        return self


def load_dev_users(path: str | Path) -> list[DevUser]:
    """Read the dev users file. A missing file is fine ([]); a bad entry raises ValueError naming it."""
    path = Path(path)
    if not path.is_absolute():
        path = REPO_ROOT / path
    if not path.exists():
        print(f"No dev users file at {path} (optional; see db/dev_users.example.json).")
        return []

    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(entries, list):
        raise ValueError(f"{path} must hold a JSON list of users")

    seed_phones = {phone for _, phone, _ in SEED_USERS}
    users = []
    for i, entry in enumerate(entries):
        try:
            user = DevUser.model_validate(entry)
        except ValidationError as e:
            raise ValueError(f"{path}, entry {i}: {e}") from None
        if user.phone in seed_phones:
            raise ValueError(f"{path}, entry {i}: {user.phone} is a fixed seed number the tests use; pick another")
        users.append(user)
    return users


def _seed_dev_users(conn, users: list[DevUser]) -> None:
    """Upsert each person by phone, then rebuild their memberships from the file."""
    user_ids = {}
    for u in users:
        row = conn.execute(
            """INSERT INTO users (phone, name) VALUES (%s, %s)
               ON CONFLICT (phone) DO UPDATE SET name = EXCLUDED.name, is_active = TRUE
               RETURNING user_id""",
            (u.phone, u.name),
        ).fetchone()
        user_ids[u.phone] = row["user_id"]
    conn.execute("DELETE FROM memberships WHERE user_id = ANY(%s)", (list(user_ids.values()),))
    conn.cursor().executemany(
        "INSERT INTO memberships (user_id, business_id, role, department_id) VALUES (%s, %s, %s, %s)",
        [(user_ids[u.phone], u.business_id, u.role.value, u.department_id) for u in users],
    )


def main(dev_users_file: str | None = None) -> None:
    # Read the dev file before writing anything, so a bad file changes nothing.
    dev_users = load_dev_users(dev_users_file or os.getenv("DEV_USERS_FILE") or DEFAULT_DEV_USERS_FILE)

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
            # active_business_id is reset so every run (and test session) starts with no business chosen.
            """INSERT INTO users (user_id, phone, name) VALUES (%s, %s, %s)
               ON CONFLICT (user_id) DO UPDATE SET phone = EXCLUDED.phone, name = EXCLUDED.name, is_active = TRUE,
                                                   active_business_id = NULL""",
            SEED_USERS,
        )
        conn.execute("DELETE FROM memberships WHERE user_id = ANY(%s)", ([u[0] for u in SEED_USERS],))
        conn.cursor().executemany(
            """INSERT INTO memberships (user_id, business_id, role, department_id, valid_until)
               VALUES (%s, %s, %s, %s, %s)""",
            MEMBERSHIPS,
        )
        if dev_users:
            _seed_dev_users(conn, dev_users)
    # Only after the commit: drop cached principals so the next lookup re-reads Postgres.
    invalidate_users([u[1] for u in SEED_USERS] + [u.phone for u in dev_users])
    print(f"Seeded {len(BUSINESSES)} businesses, {len(DEPARTMENTS)} departments, "
          f"{len(SEED_USERS)} users, {len(MEMBERSHIPS)} memberships.")
    if dev_users:
        print(f"Plus {len({u.phone for u in dev_users})} dev users ({len(dev_users)} memberships) from the dev users file.")


if __name__ == "__main__":
    main()
