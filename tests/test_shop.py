"""Shop chat: stock questions, the item list, price changes and sales told by message, on the inventory workflow's shop data.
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
    assert ask(ShopMessage(kind="price", item="hamam")) .startswith(
        "Hamam Soap 100g: you sell it at ₹45 a piece and buy it at ₹38 (₹7 margin).")
    assert ask(ShopMessage(kind=None)) is None


@pytest.mark.integration
def test_shops_without_stock_data_are_told_so(seeded_db):
    from tests.conftest import KIRANA_OWNER
    assert shop.handle("how much rice is left?", KIRANA_OWNER) == shop.NO_CATALOG


# ---- the item list, price changes, pack sizes ------------------------------------ #
def test_pack_sizes_are_read():
    from workflows.shop.stock import size_of
    assert size_of("1 liter") == size_of("Sunflower Oil 1L") == ("ml", Decimal(1000))
    assert size_of("Aavin Ghee 200ml") == ("ml", Decimal(200)) and size_of("5kg") == ("g", Decimal(5000))
    assert size_of("5 lemon") is size_of("2 gold winner") is size_of("Candles (pack of 6)") is None


def test_price_wording():
    from workflows.shop.stock import price_line
    row = {"name": "Coca-Cola 750ml", "unit": "pcs", "sell_price": Decimal(40), "landed_cost": Decimal(34)}
    assert price_line(row) == "Coca-Cola 750ml: you sell it at ₹40 a piece and buy it at ₹34 (₹6 margin)"
    assert price_line(row | {"unit": "kg", "sell_price": Decimal(30)}).endswith("₹30 a kg and buy it at ₹34 (₹4 below cost)")
    assert price_line(row | {"landed_cost": None}).endswith("(no purchase cost recorded)")


@pytest.mark.integration
def test_item_list_pages(m001, monkeypatch):
    from rbac import get_principal
    monkeypatch.setattr(shop, "extract_shop_message", lambda t: ShopMessage(kind="list_items"))
    first = shop._answer("list items", get_principal(OWNER), "M001")
    lines = first.split("\n")
    assert lines[0] == "Your items (83): stock, selling price, purchase cost (page 1 of 3):"
    assert lines[1].startswith("- Aachi Chilli Powder 100g: ") and ", sell ₹38, buy ₹32" in lines[1]
    assert lines[-1] == 'Send "list items page 2" for the next 30.' and len(first) < 4096
    monkeypatch.setattr(shop, "extract_shop_message", lambda t: ShopMessage(kind="list_items", page=3))
    last = shop._answer("list items page 3", get_principal(OWNER), "M001")
    assert "(page 3 of 3)" in last and "Yippee Noodles 70g" in last and "next" not in last
    monkeypatch.setattr(shop, "extract_shop_message", lambda t: ShopMessage(kind="list_items", item="soap"))
    soaps = shop._answer("list soaps", get_principal(OWNER), "M001")
    assert soaps.startswith('Your items (3), matching "soap"') and "Hamam Soap 100g" in soaps


def sell_price(sku):
    from db import get_conn
    with get_conn() as conn:
        return conn.execute("SELECT sell_price FROM products WHERE merchant_id = 'M001' AND sku = %s",
                            (sku,)).fetchone()["sell_price"]


def coke_sku():
    from workflows.shop.stock import find_items
    return find_items("M001", "coca cola")[0]


@pytest.mark.integration
def test_price_change_needs_yes(m001, monkeypatch):
    from db import get_conn
    sku = coke_sku()
    original = sell_price(sku)  # put back at the end (may not be the dataset's ₹40 after testing on WhatsApp)
    old = Decimal(40)
    change = ShopMessage(kind="set_price", item="coca cola", new_price=100)
    try:
        with get_conn() as conn:
            conn.execute("UPDATE products SET sell_price = %s WHERE merchant_id = 'M001' AND sku = %s", (old, sku))
        monkeypatch.setattr(shop, "extract_shop_message", lambda t: change)
        from rbac import get_principal
        ask = shop._answer("Change price of coca cola to 100", get_principal(OWNER), "M001")
        assert ask.startswith(f"Change the selling price of Coca-Cola 750ml from ₹{old:.0f} to ₹100 a piece?")
        assert "You buy it at ₹34, so that's ₹66 margin." in ask and ask.endswith("Reply YES to save it.")
        assert sell_price(sku) == old                                    # nothing changed before YES
        assert say(monkeypatch, "YES", ShopMessage()) == "Saved: Coca-Cola 750ml now sells at ₹100 a piece."
        assert sell_price(sku) == 100
        monkeypatch.setattr(shop, "extract_shop_message", lambda t: change)
        assert shop._answer("coke 100", get_principal(OWNER), "M001") == \
            "Coca-Cola 750ml already sells at ₹100 a piece."
        monkeypatch.setattr(shop, "extract_shop_message", lambda t: change.model_copy(update={"new_price": 90}))
        assert shop._answer("coke 90", get_principal(OWNER), "M001").startswith("Change the selling price")
        assert say(monkeypatch, "no", ShopMessage()) == "OK, the price is unchanged."
        assert sell_price(sku) == 100
    finally:
        with get_conn() as conn:
            conn.execute("UPDATE products SET sell_price = %s WHERE merchant_id = 'M001' AND sku = %s",
                         (original, sku))


@pytest.mark.integration
@pytest.mark.parametrize("text, msg, start", [
    ("change coke price", ShopMessage(kind="set_price", item="coca cola"), "What should the new price of coca cola be?"),
    ("change coke price to 100", ShopMessage(kind="set_price", item="coca cola", new_price=120),
     "What should the new price"),                                                  # 120 isn't in the message
    ("change price to 50", ShopMessage(kind="set_price", new_price=50), "Which item's price should I change?"),
])
def test_price_change_checks(m001, monkeypatch, text, msg, start):
    from rbac import get_principal
    monkeypatch.setattr(shop, "extract_shop_message", lambda t: msg)
    assert shop._answer(text, get_principal(OWNER), "M001").startswith(start)


@pytest.mark.integration
def test_staff_cannot_change_prices(m001, monkeypatch):
    import workflows.shop.prices as prices
    from rbac import get_principal
    denied = type("D", (), {"reason": "Only managers and owners can change prices.", "__bool__": lambda s: False})()
    monkeypatch.setattr(prices, "authorize", lambda *a, **kw: denied)
    monkeypatch.setattr(shop, "extract_shop_message",
                        lambda t: ShopMessage(kind="set_price", item="coca cola", new_price=100))
    assert shop._answer("coke price 100", get_principal(OWNER), "M001") == denied.reason
    assert say(monkeypatch, "YES", ShopMessage()) is None                 # nothing was waiting


GHEE = ShopMessage(kind="record_sale", customer="Bharat", total=500,
                   lines=[SaleLine(item="aavin nei", qty=1, size="1 liter")])


@pytest.mark.integration
@pytest.mark.parametrize("msg", [GHEE, GHEE.model_copy(update={"lines": [SaleLine(item="aavin nei", qty=1)]})])
def test_a_different_pack_size_is_not_swapped_in(m001, monkeypatch, msg):
    reply = say(monkeypatch, "Bharat aavin nei 1 liter 500 ku vaangunan", msg)   # size from the field or the text
    assert reply.startswith('You said 1 liter of "aavin nei", but your products are: Aavin Ghee 200ml.')
    assert say(monkeypatch, "YES", ShopMessage()) is None                         # nothing waiting


@pytest.mark.integration
def test_the_pack_size_picks_the_product(m001, monkeypatch):
    msg = ShopMessage(kind="record_sale", total=600, lines=[SaleLine(item="gold winner oil", qty=1, size="5 litre")])
    assert "1 pcs Gold Winner Sunflower Oil 5L = ₹600" in say(monkeypatch, "sold 1 gold winner oil 5 litre for 600", msg)
    msg = ShopMessage(kind="record_sale", total=330, lines=[SaleLine(item="toor dal", qty=2, size="2 kg")])
    assert "2 kg Toor Dal = ₹330" in say(monkeypatch, "sold 2 kg toor dal for 330", msg)  # loose: kg is the quantity


@pytest.mark.integration
def test_a_measure_without_a_count(m001, monkeypatch):
    dal = ShopMessage(kind="record_sale", total=330, lines=[SaleLine(item="toor dal", size="2 kg")])
    assert "2 kg Toor Dal = ₹330" in say(monkeypatch, "sold 2 kg toor dal for 330", dal)   # loose: the measure is the qty
    say(monkeypatch, "no", ShopMessage())
    half = ShopMessage(kind="record_sale", lines=[SaleLine(item="toor dal", size="500 g")])
    assert "0.5 kg Toor Dal" in say(monkeypatch, "sold 500 g toor dal", half)
    say(monkeypatch, "no", ShopMessage())
    ghee = ShopMessage(kind="record_sale", total=160, lines=[SaleLine(item="aavin ghee", size="200ml")])
    assert "1 pcs Aavin Ghee 200ml = ₹160" in say(monkeypatch, "sold aavin ghee 200ml for 160", ghee)  # one pack


@pytest.mark.parametrize("text, numbers", [
    ("Anita Khan bought five Hamam soaps for ₹225.", {5, 225}),       # a voice note: small numbers as words
    ("twenty five lux soap for 1,200", {25, 1200}),
    ("Twenty-one eggs", {21}),
    ("sold half kg sugar", {Decimal("0.5")}),
    ("someone bought soap", set()),                                    # no number hiding inside other words
])
def test_spoken_numbers_count_as_written(text, numbers):
    assert sales.numbers_in(text) == {Decimal(n) for n in numbers}
