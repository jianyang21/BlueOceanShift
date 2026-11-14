"""Stock questions on WhatsApp (workflows/inventory/ask.py). Read-only: nothing is written to the database."""
import pytest

from workflows.inventory.ask import kind


@pytest.mark.parametrize("text, expected", [
    ("what should I order", "reorder"),
    ("what is low?", "reorder"),
    ("running out", "reorder"),
    ("top selling this week", "top"),
    ("what sold most today", "top"),
    ("slow moving items", "slow"),
    ("tell me when rice goes below 20", None),          # alert requests stay with the Alerts workflow
    ("remind me at 5pm to call the supplier", None),
    ("alert me if sugar is out of stock", None),
    ("", None),
])
def test_question_kinds_without_shop(text, expected):
    assert kind(text) == expected


# --------------------------------------------------------------------------- #
# Integration: real shop data (python -m workflows.inventory.setup_db)
# --------------------------------------------------------------------------- #
KIRANA_OWNER = "919840112233"      # M001 Sri Murugan Stores (shop data)
BAKERY_STAFF = "919003341209"      # M002


@pytest.fixture
def shop_data(seeded_db):
    from workflows.inventory.store import db
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")


@pytest.mark.integration
@pytest.mark.parametrize("text", ["how much poondu left?", "பூண்டு இருப்பு", "garlic stock", "poondu?"])
def test_item_question_in_english_tanglish_tamil(shop_data, text):
    from workflows.inventory.ask import answer
    reply = answer(KIRANA_OWNER, text)
    assert reply.startswith("Garlic (பூண்டு): ") and " kg left" in reply


@pytest.mark.integration
def test_general_word_lists_every_matching_product(shop_data):
    from workflows.inventory.ask import answer
    lines = answer(KIRANA_OWNER, "rice stock").splitlines()
    assert len(lines) >= 4 and all("Rice" in ln for ln in lines)


@pytest.mark.integration
def test_list_of_items(shop_data):
    from workflows.inventory.ask import answer
    reply = answer(KIRANA_OWNER, "garlic, sugar and egg")
    assert [ln.split(" (")[0] for ln in reply.splitlines()] == ["Garlic", "Sugar", "Egg"]


@pytest.mark.integration
def test_reorder_list_is_grouped_by_supplier(shop_data):
    from workflows.inventory.ask import answer
    reply = answer(KIRANA_OWNER, "what should I order")
    assert "to order" in reply and "-> arrives" in reply and "order " in reply


@pytest.mark.integration
def test_numbers_match_the_database(shop_data):
    from workflows.inventory.ask import answer
    from workflows.inventory.store import db
    qty = float(db().execute("SELECT qty_on_hand FROM inventory WHERE merchant_id='M001' AND sku='K023'").fetchone()[0])
    assert f": {qty:g} kg left" in answer(KIRANA_OWNER, "poondu?")


@pytest.mark.integration
def test_staff_can_ask_about_their_own_shop_only(shop_data):
    from workflows.inventory.ask import answer, wants
    assert answer(BAKERY_STAFF, "bread stock").startswith("Milk Bread")
    assert not wants(BAKERY_STAFF, "poondu?")              # the bakery doesn't sell garlic: not a lookalike
    assert "couldn't find" in answer(BAKERY_STAFF, "poondu stock")      # ...and it says so when clearly asked
    assert not wants("919999999999", "rice stock")          # unregistered number

