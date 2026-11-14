"""Shop chat: stock questions and sales told by message, on the inventory workflow's shop data.
The LLM is stubbed (see test_shop_llm.py for real calls); integration tests skip without the shop data."""
import uuid
from decimal import Decimal

import pytest

import workflows.shop as shop
import workflows.shop.sales as sales
import workflows.team.state as state
from workflows.shop import looks_like_a_sale
from workflows.shop.models import SaleLine, ShopMessage


@pytest.mark.parametrize("text", ["Suganya 5 hamam soap vaangunanga for 150", "Suganya bought 5 hamam soaps for 150",
                                  "sold 2 kg toor dal 330 cash", "Ravi 3 lux soap vaangittu ponaar 129 GPay"])
def test_sale_statements_are_noticed(text):
    assert looks_like_a_sale(text)


@pytest.mark.parametrize("text", ["how much toor dal is left?", "who bought the most today?",
                                  "Innaki yaar lam kadaki vanthanga? evlo ku vaangunanga?", "add 50 kg rice to stock",
                                  "remind me at 6 pm to call the supplier"])
def test_questions_and_other_messages_are_not(text):
    assert not looks_like_a_sale(text)


def test_numbers_must_be_in_the_message():
    written = sales.numbers_in("Suganya 5 hamam soap for 150")
    assert sales._num(5.0, written) == Decimal(5) and sales._num(150, written) == Decimal(150)
    assert sales._num(225, written) is None  # e.g. the model multiplying list price x qty


def test_amounts_with_commas_are_read_whole():
    written = sales.numbers_in("Suganya 10 rice bag for ₹1,200 and 2 oil for 1,02,500.50")
    assert sales._num(1200, written) == Decimal(1200) and sales._num(102500.5, written) == Decimal("102500.5")
    assert sales._num(200, written) is None


# --------------------------------------------------------------------------- #
# Integration: Sri Murugan Stores (M001) from the inventory shop data
# --------------------------------------------------------------------------- #
OWNER = "919800000050"  # fake (the seed's 9198000000xx series), registered as M001's owner for these tests


@pytest.fixture
def m001(seeded_db, monkeypatch):
    from db import get_conn
    from rbac import invalidate_user

    with get_conn() as conn:
        loaded = conn.execute("SELECT to_regclass('public.products') IS NOT NULL AS ok").fetchone()["ok"]
        if not loaded or not conn.execute("SELECT 1 FROM products WHERE merchant_id = 'M001'").fetchone():
            pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")
        user_id = f"u_shoptest_{uuid.uuid4().hex[:6]}"
        conn.execute("INSERT INTO users (user_id, phone, name) VALUES (%s, %s, 'Shop Test')", (user_id, OWNER))
        conn.execute("INSERT INTO memberships (user_id, business_id, role) VALUES (%s, 'M001', 'owner')", (user_id,))
        before = {r["sku"]: r["qty_on_hand"] for r in conn.execute(
            "SELECT sku, qty_on_hand FROM inventory WHERE merchant_id = 'M001'").fetchall()}
    invalidate_user(OWNER)
    monkeypatch.setattr(state, "KEY_PREFIX", f"test:{uuid.uuid4().hex[:8]}:")
    yield
    with get_conn() as conn:  # put every sale, movement and stock quantity back
        sale_ids = [r["sale_id"] for r in conn.execute(
            "SELECT sale_id FROM sales WHERE merchant_id = 'M001' AND sale_id LIKE 'WA-T%%'").fetchall()]
        conn.execute("DELETE FROM khata_entries WHERE sale_id = ANY(%s)", (sale_ids,))
        conn.execute("DELETE FROM sale_items WHERE sale_id = ANY(%s)", (sale_ids,))
        conn.execute("DELETE FROM inventory_movements WHERE ref_id = ANY(%s)", (sale_ids,))
        conn.execute("DELETE FROM sales WHERE sale_id = ANY(%s)", (sale_ids,))
        for sku, qty in before.items():
            conn.execute("UPDATE inventory SET qty_on_hand = %s WHERE merchant_id = 'M001' AND sku = %s", (qty, sku))
        conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
    invalidate_user(OWNER)


def say(monkeypatch, text, msg: ShopMessage):
    from rbac import get_principal

    monkeypatch.setattr(shop, "extract_shop_message", lambda t: msg)
    return shop.handle_command(text, get_principal(OWNER))


def stock_of(sku):
    from db import get_conn

    with get_conn() as conn:
        return conn.execute("SELECT qty_on_hand FROM inventory WHERE merchant_id = 'M001' AND sku = %s",
                            (sku,)).fetchone()["qty_on_hand"]


HAMAM = ShopMessage(kind="record_sale", customer="Suganya", total=150, lines=[SaleLine(item="hamam soap", qty=5)])


@pytest.mark.integration
def test_sale_by_message_is_confirmed_then_saved_and_stock_goes_down(m001, monkeypatch):
    before = stock_of("K052")
    reply = say(monkeypatch, "Suganya 5 hamam soap vaangunanga for 150", HAMAM)
    assert reply.startswith("Record this sale? Suganya: 5 pcs Hamam Soap 100g = ₹150 (your list price: ₹45 each). "
                            "Total ₹150, paid in cash.")
    assert "isn't in your customer list" in reply and reply.endswith("Reply YES to save it.")
    assert stock_of("K052") == before                         # nothing saved before YES
    done = say(monkeypatch, "YES", ShopMessage())
    assert done.startswith("Saved: ₹150 sale. Stock now: Hamam Soap 100g")
    assert stock_of("K052") == before - 5                     # the inventory workflow's trigger took it out
    from db import get_conn
    with get_conn() as conn:
        sale = conn.execute("SELECT s.total, s.payment_mode, i.qty, i.unit_price FROM sales s JOIN sale_items i "
                            "USING (sale_id) WHERE s.sale_id LIKE 'WA-T%%' ORDER BY s.ts DESC LIMIT 1").fetchone()
    assert (sale["total"], sale["payment_mode"], sale["qty"], sale["unit_price"]) == (150, "cash", 5, 30)


@pytest.mark.integration
def test_no_cancels_and_another_message_drops_it(m001, monkeypatch):
    before = stock_of("K052")
    say(monkeypatch, "Suganya 5 hamam soap vaangunanga for 150", HAMAM)
    assert say(monkeypatch, "no", ShopMessage()) == "OK, not saved."
    say(monkeypatch, "Suganya 5 hamam soap vaangunanga for 150", HAMAM)
    assert say(monkeypatch, "how much rice is left", ShopMessage()) is None  # moved on: no sale words
    assert say(monkeypatch, "YES", ShopMessage()) is None
    assert stock_of("K052") == before


@pytest.mark.integration
def test_missing_amount_uses_the_list_price_and_says_so(m001, monkeypatch):
    msg = ShopMessage(kind="record_sale", lines=[SaleLine(item="toor dal", qty=2)])
    reply = say(monkeypatch, "sold 2 kg toor dal", msg)
    assert "2 kg Toor Dal = ₹330" in reply and "your list price is used" in reply


@pytest.mark.integration
@pytest.mark.parametrize(
    "text, msg, start",
    [
        ("Suganya hamam soap vaangunanga for 150",
         ShopMessage(kind="record_sale", total=150, lines=[SaleLine(item="hamam soap", qty=5)]), "How many hamam soap?"),
        ("Suganya 5 rice vaangunanga for 300",
         ShopMessage(kind="record_sale", total=300, lines=[SaleLine(item="rice", qty=5)]), 'Which "rice"?'),
        ("Suganya 5 football vaangunanga for 300",
         ShopMessage(kind="record_sale", total=300, lines=[SaleLine(item="football", qty=5)]), "I couldn't find"),
        ("Suganya 5 hamam soap kadan la vaangunanga for 150",
         HAMAM.model_copy(update={"payment": "khata"}), "A credit (khata) sale needs a customer"),
    ],
)
def test_checks_before_asking_to_save(m001, monkeypatch, text, msg, start):
    assert say(monkeypatch, text, msg).startswith(start)


@pytest.mark.integration
def test_stock_questions(m001, monkeypatch):
    from rbac import get_principal
    principal = get_principal(OWNER)

    def ask(msg):
        monkeypatch.setattr(shop, "extract_shop_message", lambda t: msg)
        return shop._answer("q", principal, "M001")

    assert ask(ShopMessage(kind="item_stock", item="toor dal")).startswith("Toor Dal:")
    rice = ask(ShopMessage(kind="item_stock", item="rice"))
    assert rice.startswith('Items matching "rice":') and "Ponni Raw Rice" in rice and "Idli Rice" in rice
    assert ask(ShopMessage(kind="low_stock")).split("\n")[0].endswith("low or out of stock:")
    assert ask(ShopMessage(kind="overview")).startswith("Stock: 83 items, worth about ₹")
    assert ask(ShopMessage(kind="price", item="hamam")) .startswith("Hamam Soap 100g: ₹45 per pcs")
    assert ask(ShopMessage(kind=None)) is None


@pytest.mark.integration
def test_shops_without_stock_data_are_told_so(seeded_db):
    from tests.conftest import KIRANA_OWNER
    assert shop.handle("how much rice is left?", KIRANA_OWNER) == shop.NO_CATALOG
