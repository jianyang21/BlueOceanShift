"""Choosing a business, for people in more than one (Anil works at both seeded stores)."""
import uuid

import pytest

import workflows.team.state as state
from db import get_conn
from rbac import Membership, Permission, Principal, Role, authorize, get_principal, invalidate_user
from tests.conftest import KIRANA_OWNER, TWO_BUSINESS_USER
from workflows.team.business import SWITCH_RE, handle_business

PROMPT = "You work with more than one business. Reply 1 for Pune Megamart, 2 for Sharma Kirana Store."


@pytest.mark.parametrize(
    "text, name",
    [("switch to megamart", "megamart"), ("switch business to sharma", "sharma"), ("switch to sharma.", "sharma"),
     ("switch", None), ("switch business", None)],
)
def test_switch_command(text, name):
    assert SWITCH_RE.match(text).group("name") == name


@pytest.mark.parametrize("text", ["switch off the lights alert", "switch sharma", "please switch", "1"])
def test_not_a_switch_command(text):
    assert SWITCH_RE.match(text) is None


def test_single_business_users_are_left_alone(monkeypatch):
    monkeypatch.setattr(state, "take", lambda kind, phone: pytest.fail("no state needed"))
    one = Principal(user_id="u", phone="919800000001", name="R", is_active=True, memberships=[
        Membership(business_id="b1", business_name="B1", role=Role.OWNER)])
    assert handle_business("switch to b1", one) is None
    assert handle_business("1", one) is None


# --------------------------------------------------------------------------- #
# Integration: real Postgres/Redis with the dev seed
# --------------------------------------------------------------------------- #
@pytest.fixture
def anil(seeded_db, monkeypatch):
    monkeypatch.setattr(state, "KEY_PREFIX", f"test:{uuid.uuid4().hex[:8]}:")
    yield lambda text: handle_business(text, get_principal(TWO_BUSINESS_USER))
    with get_conn() as conn:
        conn.execute("UPDATE users SET active_business_id = NULL WHERE phone = %s", (TWO_BUSINESS_USER,))
    invalidate_user(TWO_BUSINESS_USER)
    state.take("choose", TWO_BUSINESS_USER)


def _active():
    with get_conn() as conn:
        return conn.execute("SELECT active_business_id FROM users WHERE phone = %s",
                            (TWO_BUSINESS_USER,)).fetchone()["active_business_id"]


@pytest.mark.integration
def test_any_message_gets_the_numbered_list_then_a_number_chooses(anil):
    assert anil("how much did we sell today?") == PROMPT
    assert anil("2") == "Done, you're now using Sharma Kirana Store. Please send your message again."
    assert _active() == "biz_sharma"
    d = authorize(TWO_BUSINESS_USER, Permission.FINANCE_VIEW)  # Anil is finance staff at both stores
    assert d.allowed and d.business_id == "biz_sharma"
    assert anil("how much did we sell today?") is None  # chosen: carry on as usual


@pytest.mark.integration
def test_number_only_counts_right_after_the_list(anil):
    assert anil("1") == PROMPT                      # no list was shown yet: ask, don't switch
    assert _active() is None
    assert anil("7") == PROMPT                      # out of range: ask again
    assert anil("1").startswith("Done, you're now using Pune Megamart")


@pytest.mark.integration
def test_switch_by_name_any_time(anil):
    assert anil("switch to sharma") == "Done, you're now using Sharma Kirana Store."
    assert anil("Switch to MEGAMART") == "Done, you're now using Pune Megamart."
    assert _active() == "biz_megamart"
    assert anil("switch") == PROMPT                 # no name: show the list even though one is chosen
    assert anil("switch to the moon") == PROMPT     # no match: show the list


@pytest.mark.integration
def test_owner_of_one_store_is_never_asked(seeded_db):
    assert handle_business("switch to megamart", get_principal(KIRANA_OWNER)) is None


@pytest.mark.integration
def test_without_redis_the_list_says_how_to_switch_by_name(anil, monkeypatch):
    monkeypatch.setattr(state, "put", lambda kind, phone, value: False)
    assert '"switch to Pune Megamart" or "switch to Sharma Kirana Store"' in anil("hello")
