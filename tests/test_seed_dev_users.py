"""Dev users file loaded by db.seed (your own WhatsApp number, never committed)."""
import json

import pytest

from db import get_conn
from db.seed import load_dev_users
from db.seed import main as seed
from rbac import Role, get_principal, invalidate_user

OWNER_ENTRY = {"phone": "919800000090", "name": "Dev Owner", "business_id": "biz_sharma",
               "role": "owner", "department_id": None}


def _write(tmp_path, data, name="dev_users.local.json"):
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def test_example_file_is_valid():
    users = load_dev_users("db/dev_users.example.json")
    assert [(u.role, u.department_id) for u in users] == [(Role.OWNER, None), (Role.STAFF, "dep_mega_inv")]


def test_missing_file_is_fine(tmp_path):
    assert load_dev_users(tmp_path / "nope.json") == []


@pytest.mark.parametrize("raw", ["+91 98000-00090", "9800000090", "919800000090"])
def test_phone_is_normalised(tmp_path, raw):
    (user,) = load_dev_users(_write(tmp_path, [{**OWNER_ENTRY, "phone": raw}]))
    assert user.phone == "919800000090"


@pytest.mark.parametrize(
    "change",
    [
        {"role": "boss"},
        {"department_id": "dep_sharma_inv"},                  # owner with a department
        {"role": "staff", "department_id": None},             # staff without one
        {"phone": "12"},
        {"nickname": "x"},                                    # unknown field
        {"phone": "919800000001"},                            # fixed seed number (Ramesh)
    ],
)
def test_bad_entry_is_rejected_with_its_index(tmp_path, change):
    path = _write(tmp_path, [OWNER_ENTRY, {**OWNER_ENTRY, **change}])
    with pytest.raises(ValueError, match="entry 1"):
        load_dev_users(path)


@pytest.mark.parametrize("data", ["{not json", json.dumps(OWNER_ENTRY)])
def test_file_must_be_a_json_list(tmp_path, data):
    with pytest.raises(ValueError, match="dev_users.local.json"):
        load_dev_users(_write(tmp_path, data))


# --------------------------------------------------------------------------- #
# Integration: real Postgres/Redis with the dev seed
# --------------------------------------------------------------------------- #
DEV_PHONE = "919800000099"


@pytest.mark.integration
def test_seed_loads_dev_users_file(seeded_db, tmp_path):
    path = _write(tmp_path, [
        {"phone": DEV_PHONE, "name": "Test Dev", "business_id": "biz_sharma", "role": "owner",
         "department_id": None},
        {"phone": DEV_PHONE, "name": "Test Dev", "business_id": "biz_megamart", "role": "staff",
         "department_id": "dep_mega_inv"},
    ])
    try:
        seed(dev_users_file=str(path))
        seed(dev_users_file=str(path))  # re-running rebuilds memberships, doesn't duplicate them
        p = get_principal(DEV_PHONE)
        assert p is not None and p.name == "Test Dev"
        assert sorted((m.business_id, m.role) for m in p.memberships) == [
            ("biz_megamart", Role.STAFF), ("biz_sharma", Role.OWNER)]
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM users WHERE phone = %s", (DEV_PHONE,))  # memberships cascade
        invalidate_user(DEV_PHONE)
