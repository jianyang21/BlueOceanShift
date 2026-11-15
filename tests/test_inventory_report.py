"""Weekly shop report + dashboard (workflows/inventory/report.py, dashboard.py, weekly_report.py).
Read-only on shop data; the report_runs rows a test creates are removed. WhatsApp sending is a fake."""
import datetime as dt

import pytest

from workflows.inventory.report import inr


@pytest.mark.parametrize("x, short, text", [(34311, True, "₹34,311"), (871000, True, "₹8.71 lakh"),
                                            (12345678, True, "₹1.23 crore"), (1234567, False, "₹12,34,567"),
                                            (-1370, True, "-₹1,370"), (0, True, "₹0")])
def test_rupees_indian_style(x, short, text):
    assert inr(x, short) == text


# --------------------------------------------------------------------------- #
# Integration: shop data (python -m workflows.inventory.setup_db)
# --------------------------------------------------------------------------- #
pytestmark_int = pytest.mark.integration
KIRANA, BAKERY = "M001", "M002"
KIRANA_OWNER_ID, KIRANA_OWNER = "E001", "919840112233"
KIRANA_STAFF_ID, KIRANA_STAFF = "E002", "919790045512"
# No fixed dates: the shop data may end on 31 Oct 2026 (as shipped) or today (after `python -m data.unify`).


@pytest.fixture
def shop_data(seeded_db):
    from workflows.inventory.store import db
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")


@pytestmark_int
def test_month_totals_match_the_bills(shop_data):
    from workflows.inventory import report
    from workflows.inventory.store import db
    p = report.period(KIRANA, "month")
    r = report.build(KIRANA, "month")
    assert r["period"]["start"] == p.start.isoformat() == p.start.replace(day=1).isoformat()
    total = db().execute("SELECT sum(si.amount) FROM sale_items si JOIN sales s USING (sale_id) WHERE s.merchant_id=%s "
                         "AND s.status='completed' AND s.ts >= %s AND s.ts < %s", (KIRANA, p.start, p.end)).fetchone()[0]
    assert abs(r["totals"]["revenue"] - float(total)) <= 1
    assert 0 < r["totals"]["earned"] < r["totals"]["revenue"]
    assert len(r["top_earned"]) == 5 and r["top_earned"][0]["earned"] >= r["top_earned"][-1]["earned"]


@pytestmark_int
def test_made_in_house_items_show_sales_only(shop_data):
    from workflows.inventory import report
    r = report.build(BAKERY, "week")
    own = [x for x in r["top_sold"] if report._made_in_house(BAKERY, x["sku"])]
    assert own and all(x["earned"] is None for x in own)
    assert "things you make yourself show sales only" in r["insights"][0]["text"]


@pytestmark_int
def test_message_has_at_most_five_points_and_the_link(shop_data):
    from workflows.inventory import report
    text = report.message(KIRANA, "https://bot/d/abc", "week")
    assert text.startswith(f"📊 Sri Murugan Stores – {report.period(KIRANA, 'week').label}")
    assert "5️⃣" in text and "6️⃣" not in text and text.rstrip().endswith("https://bot/d/abc")


@pytestmark_int
def test_links_are_signed_expire_and_need_a_current_owner(shop_data):
    from workflows.inventory import dashboard
    tok = dashboard.make_token(KIRANA, KIRANA_OWNER_ID)
    assert dashboard.read_token(tok) == (KIRANA, KIRANA_OWNER_ID)
    assert dashboard.read_token(tok[:-1] + ("A" if tok[-1] != "A" else "B")) is None          # tampered
    assert dashboard.read_token(dashboard.make_token(KIRANA, KIRANA_OWNER_ID, days=-1)) is None  # expired
    assert dashboard.read_token(dashboard.make_token(KIRANA, KIRANA_STAFF_ID)) is None         # staff: no profit view
    assert dashboard.read_token(dashboard.make_token(BAKERY, KIRANA_OWNER_ID)) is None         # another shop


@pytestmark_int
def test_dashboard_pages(shop_data):
    from flask import Flask
    from workflows.inventory import dashboard
    app = Flask(__name__)
    app.register_blueprint(dashboard.bp)
    c, tok = app.test_client(), dashboard.make_token(KIRANA, KIRANA_OWNER_ID)
    assert c.get(f"/d/{tok}").status_code == 200
    r = c.get(f"/d/{tok}/api/report?period=month")
    assert r.status_code == 200 and r.json["shop"] == "Sri Murugan Stores" and r.json["insights"]
    assert c.get(f"/d/{tok}/api/report?period=decade").status_code == 400
    item = c.get(f"/d/{tok}/api/item/K023").json
    assert item["name"] == "Garlic" and len(item["months"]) == 12
    assert c.get(f"/d/{tok}/api/item/NOPE").status_code == 404
    assert c.get("/d/not-a-token").status_code == 403
    assert c.get("/d/not-a-token/api/report").status_code == 403


@pytestmark_int
def test_report_command_is_for_owners(shop_data):
    from workflows.inventory.ask import answer
    assert answer(KIRANA_OWNER, "report").startswith("📊 Sri Murugan Stores")
    assert "owner only" in answer(KIRANA_STAFF, "report")


@pytestmark_int
def test_weekly_report_is_sent_once_per_week_to_owners(shop_data):
    from workflows.inventory import report, weekly_report
    from workflows.inventory.store import db
    end = report.period(KIRANA, "week").end - dt.timedelta(days=1)
    had = db().execute("SELECT 1 FROM report_runs WHERE business_id=%s AND period_end=%s", (KIRANA, end)).fetchone()
    db().execute("DELETE FROM report_runs WHERE business_id=%s AND period_end=%s", (KIRANA, end))
    from workflows.inventory import dashboard
    owners = sorted(phone for _, phone in dashboard.owners(KIRANA))  # the dataset's owner, plus any owner a
    sent = []                                                         # developer added in db/dev_users.local.json
    try:
        assert weekly_report.send_shop(KIRANA, lambda to, t: sent.append((to, t)) or True) == len(owners)
        assert weekly_report.send_shop(KIRANA, lambda to, t: sent.append((to, t)) or True) == 0   # same week again
        assert sorted(to for to, _ in sent) == owners and KIRANA_OWNER in owners
        assert all("/d/" in text for _, text in sent)
    finally:
        if not had:
            db().execute("DELETE FROM report_runs WHERE business_id=%s AND period_end=%s", (KIRANA, end))


def test_sent_on_sunday_night_only():
    from workflows.inventory.report import TZ
    from workflows.inventory.weekly_report import due
    sunday = dt.datetime(2026, 11, 15, 21, 5, tzinfo=TZ)
    assert due(sunday) and not due(sunday - dt.timedelta(hours=1)) and not due(sunday - dt.timedelta(days=1))
