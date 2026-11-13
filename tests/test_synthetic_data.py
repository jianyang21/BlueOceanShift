"""Synthetic UPI data: determinism (offline), planted scenarios with their documented SQL (integration)."""
import random
import re
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from data.synthetic import live
from data.synthetic.generate import PROFILES, TZ, daily_sales, generate, is_sale, load, projected_collections

NOW = datetime(2026, 11, 13, 15, 30, tzinfo=TZ)  # a Friday afternoon
SCENARIOS = Path(__file__).resolve().parent.parent / "data" / "synthetic" / "SCENARIOS.md"


def test_same_seed_same_rows():
    a, pa = generate("biz_sharma", 60, 42, NOW)
    b, pb = generate("biz_sharma", 60, 42, NOW)
    assert (len(a), sum(t.amount for t in a), a, pa) == (len(b), sum(t.amount for t in b), b, pb)


def test_other_seed_other_rows():
    assert generate("biz_sharma", 60, 1, NOW)[0] != generate("biz_sharma", 60, 2, NOW)[0]


def test_today_only_up_to_the_current_hour():
    txns, _ = generate("biz_megamart", 3, 42, NOW)
    today = [t for t in txns if t.ts.date() == NOW.date()]
    assert today and max(t.ts for t in today).hour < NOW.hour


def test_identifiers_are_fake():
    txns, _ = generate("biz_sharma", 60, 42, NOW)
    assert all(t.payer_vpa.split("@")[1].endswith("demo") for t in txns)
    assert len({t.txn_id for t in txns}) == len(txns)


def test_failed_payments_are_one_to_two_percent():
    txns, _ = generate("biz_sharma", 365, 42, NOW)
    credits = [t for t in txns if t.direction == "credit" and t.counterparty_type == "customer"]
    assert 0.01 <= sum(t.status == "failed" for t in credits) / len(credits) <= 0.02


def test_planted_numbers_in_memory():
    today = NOW.date()
    sharma, planned = generate("biz_sharma", 365, 42, NOW)
    daily = daily_sales(sharma)
    assert daily[today - timedelta(days=2)] == 4620
    assert round(daily[today - timedelta(days=1)] / daily[today - timedelta(days=8)], 2) == 1.12
    dairy = next(p for p in planned if p.name.startswith("Aavin"))
    assert abs(dairy.amount - projected_collections(daily, today) - 4000) < 1
    veg, _ = generate("biz_selvi_veg", 365, 42, NOW)
    assert abs(sum(daily_sales(veg).values()) - 3_200_000) < 500


def test_live_payment_trends():
    rng = random.Random(1)
    down = [live.make_payment("biz_sharma", rng, "down", NOW).amount for _ in range(200)]
    up = [live.make_payment("biz_sharma", rng, "up", NOW).amount for _ in range(200)]
    assert sum(down) * 3 < sum(up)


# --------------------------------------------------------------------------- #
# Integration: generate a year for every business into Postgres, then run the SQL from SCENARIOS.md
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def loaded(seeded_db):
    from db import get_conn

    started = time.perf_counter()
    now = datetime.now(TZ)
    with get_conn() as conn:
        for business_id in PROFILES:
            txns, planned = generate(business_id, 365, 42, now)
            load(conn, business_id, txns, planned, reset=True)
    return time.perf_counter() - started


def scenario_sql() -> list[str]:
    return re.findall(r"```sql\n(.*?)```", SCENARIOS.read_text(encoding="utf-8"), re.S)


def run(n: int) -> dict:
    from db import get_conn

    with get_conn() as conn:
        return conn.execute(scenario_sql()[n]).fetchone()


@pytest.mark.integration
def test_a_year_for_every_business_in_under_a_minute(loaded):
    assert loaded < 60


@pytest.mark.integration
def test_scenario_1_slow_day_then_a_good_one(loaded):
    row = run(0)
    assert row["two_days_ago"] == 4620 and row["yesterday_vs_last_week"] == Decimal("1.120")


@pytest.mark.integration
def test_scenario_2_regular_stopped_coming(loaded):
    row = run(1)
    assert (row["days_since_last_visit"], row["usual_gap_days"]) == (11, Decimal("4.0"))


@pytest.mark.integration
def test_scenario_3_short_for_the_dairy_payment(loaded):
    assert abs(run(2)["shortfall"] - 4000) <= 1


@pytest.mark.integration
def test_scenario_4_close_to_the_gst_threshold(loaded):
    assert abs(run(3)["last_12_months"] - 3_200_000) < 500


@pytest.mark.integration
def test_scenario_5_megamart_sales_slipping(loaded):
    assert run(4)["last_week_vs_week_before"] == Decimal("0.800")


@pytest.mark.integration
def test_generating_twice_needs_reset(loaded):
    from db import get_conn

    txns, planned = generate("biz_sharma", 5, 42)
    with pytest.raises(SystemExit, match="--reset"), get_conn() as conn:
        load(conn, "biz_sharma", txns, planned, reset=False)


def test_scenarios_doc_has_five_queries():
    assert len(scenario_sql()) == 5 and all(re.search(r"\bSELECT\b", q) for q in scenario_sql())


def test_only_sales_count_as_sales():
    t = generate("biz_sharma", 40, 42, NOW)[0]
    assert all(x.counterparty_type == "customer" for x in t if is_sale(x))
