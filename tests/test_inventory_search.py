"""Dashboard product search (workflows/inventory/search.py): English, Tamil script, Tanglish, any spelling."""
import re

import pytest

from workflows.inventory.search import key


@pytest.mark.parametrize("same", [("paal", "pal", "paalu", "பால்"), ("poondu", "pundu", "pondu", "பூண்டு"),
                                  ("thakkali", "takkali", "தக்காளி"), ("muttai", "muttaai", "முட்டை"),
                                  ("paneer", "paner"), ("thengai", "thengaai", "thenkai")])
def test_spellings_of_one_word_sound_the_same(same):
    assert len({key(w) for w in same}) == 1, {w: key(w) for w in same}


# --------------------------------------------------------------------------- #
# Integration: every product of every shop (shop data from python -m workflows.inventory.setup_db)
# --------------------------------------------------------------------------- #
@pytest.fixture
def shop_data(seeded_db):
    from workflows.inventory.store import db
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")


@pytest.mark.integration
def test_every_product_is_found_every_way_it_is_written(shop_data):
    from workflows.inventory.catalog import core_name, load_catalog
    from workflows.inventory.search import search
    from workflows.inventory.translit import tanglish
    from workflows.inventory.store import db
    shops = [r[0] for r in db().execute("SELECT DISTINCT merchant_id FROM products ORDER BY 1").fetchall()]
    misses, total = [], 0
    for m in shops:
        for p in load_catalog(m).values():
            tg = tanglish(core_name(p.tamil_name) or p.tamil_name)
            for how, q in {"english": p.name, "english short": core_name(p.name), "tamil": p.tamil_name,
                           "tanglish": tg, "tanglish, short vowels": re.sub(r"([aeiou])\1", r"\1", tg),
                           "code": p.sku}.items():
                if q and len(q.strip()) >= 2:
                    total += 1
                    if p.sku not in [h["sku"] for h in search(m, q)]:
                        misses.append(f"{m} {p.name}: {how} {q!r}")
    assert total > 500 and not misses, misses


@pytest.mark.integration
@pytest.mark.parametrize("m, query, first, also", [
    ("M001", "paal", "Aavin", "Milk Bread 400g"),             # Tamil name says பால், then English "milk" items
    ("M001", "பால்", "Aavin", "Milk Bread 400g"),
    ("M001", "muttai", "Egg", None),
    ("M001", "pundu", "Garlic", None),
    ("M001", "takkali", "Tomato", None),
    ("M001", "arisi", None, "Ponni Raw Rice"),
    ("M001", "ennai", "Gold Winner Sunflower Oil 1L", None),
    ("M002", "paf", None, "Veg Puff"),
    ("M002", "chamosa", "Samosa", None),
    ("M003", "kaichal", None, "Dolo 650 (15 tab)"),            # fever -> the shop's paracetamol brands
    ("M003", "bp", None, "Telma 40 (15 tab)"),
])
def test_how_owners_type(shop_data, m, query, first, also):
    from workflows.inventory.search import search
    names = [h["name"] for h in search(m, query)]
    assert names, query
    if first:
        assert names[0].startswith(first), names
    if also:
        assert also in names, names


@pytest.mark.integration
@pytest.mark.parametrize("m, query, never", [("M001", "ennai", "Aavin Butter 100g"),      # vennai is butter
                                              ("M001", "uppu", "Close Up 150g"),
                                              ("M001", "milk", "Black Pepper"),
                                              ("M003", "gas", "Pampers Pants M (20)"),
                                              ("M001", "kaichal", "Aachi Chilli Powder 100g")])  # Dolo is not தூள்
def test_no_lookalikes(shop_data, m, query, never):
    from workflows.inventory.search import search
    assert never not in [h["name"] for h in search(m, query)]


@pytest.mark.integration
def test_search_endpoint(shop_data):
    from flask import Flask
    from workflows.inventory import dashboard
    app = Flask(__name__)
    app.register_blueprint(dashboard.bp)
    c, tok = app.test_client(), dashboard.make_token("M001", "E001")
    hits = c.get(f"/d/{tok}/api/search?q=poondu").json
    assert hits[0]["name"] == "Garlic"
    assert c.get(f"/d/{tok}/api/search?q=zzzzqq").json == []
    assert c.get("/d/bad/api/search?q=poondu").status_code == 403
