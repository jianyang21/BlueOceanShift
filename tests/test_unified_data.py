"""data.unify: the shop dataset feeds every workflow. Needs the shop dataset (skips without it)."""
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from workflows.finance import queries
from workflows.finance.handler import answer
from workflows.finance.models import FinanceQuery
from workflows.finance.queries import TZ, period_range

DOC = Path(__file__).resolve().parent.parent / "data" / "UNIFIED.md"
pytestmark = pytest.mark.integration


def scenario_sql() -> list[str]:
    return re.findall(r"```sql\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)


def one(sql: str, *params) -> dict:
    from db import get_conn

    with get_conn() as conn:
        return conn.execute(sql, params or None).fetchone()  # no params: "%" in LIKE is literal


@pytest.fixture(scope="module")
def unified(seeded_db):
    from data.unify import unify
    from db import get_conn

    with get_conn() as conn:
        if not conn.execute("SELECT to_regclass('public.payments') IS NOT NULL AS ok").fetchone()["ok"]:
            pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")
    synthetic_before = one("SELECT count(*) AS n FROM transactions WHERE business_id LIKE 'biz_%%'")["n"]
    first = unify()
    return first, synthetic_before


def test_dataset_ends_today_and_rerunning_changes_nothing(unified):
    from data.unify import unify

    today = datetime.now(TZ).date()
    assert one("SELECT max(created_at)::date AS d FROM payments")["d"] == today
    before = one("SELECT sum(total) AS t, count(*) AS n FROM sales")
    again = unify()
    assert again["shifted_days"] == 0 and again["stopped_regular"] == unified[0]["stopped_regular"]
    assert one("SELECT sum(total) AS t, count(*) AS n FROM sales") == before


def test_upi_payments_are_copied_and_synthetic_shops_untouched(unified):
    _, synthetic_before = unified
    copied = one("SELECT count(*) AS n FROM transactions WHERE business_id = 'M001' AND txn_id LIKE 'D%%' "
                 "AND direction = 'credit'")["n"]
    upi = one("SELECT count(*) AS n FROM payments WHERE merchant_id = 'M001' AND method = 'UPI' "
              "AND status IN ('SUCCESS', 'FAILED') AND amount > 0")["n"]
    assert copied == upi > 0
    assert one("SELECT count(*) AS n FROM transactions WHERE business_id LIKE 'biz_%%'")["n"] == synthetic_before


@pytest.mark.parametrize("n", range(4))
def test_planted_scenarios(unified, n):
    row = one(scenario_sql()[n])
    if n == 0:
        assert row["two_days_ago"] == 4620 and row["yesterday_vs_last_week"] == Decimal("1.120")
    elif n == 1:
        assert row["days_since_last_visit"] >= 11 and 3 <= row["usual_gap_days"] <= 5
    elif n == 2:
        assert abs(row["shortfall"] - 4000) <= 1
    else:
        assert row["last_week_vs_week_before"] == Decimal("0.800")


def test_finance_reads_bills_settlements_and_the_bank_statement(unified):
    now = datetime.now(TZ)
    r = period_range("this_week", now)
    bills = queries.sales("M001", r.start, r.end, now)
    expected = one("""SELECT COALESCE(sum(total), 0) AS t, count(*) AS n FROM sales WHERE merchant_id = 'M001'
                      AND status = 'completed' AND ts >= %s::timestamptz AT TIME ZONE 'Asia/Kolkata'
                      AND ts < %s::timestamptz AT TIME ZONE 'Asia/Kolkata'""", r.start, r.end)
    assert (bills.amount, bills.count, bills.noun) == (expected["t"], expected["n"], "bill") and bills.count > 0
    upi = queries.collections("M001", r.start, r.end, now)
    assert upi.noun == "payment" and 0 < upi.amount < bills.amount     # cash and card bills aren't UPI
    reply = answer(FinanceQuery(metric="balance"), "M001", now)
    assert reply.startswith("Bank balance: ₹")
    assert answer(FinanceQuery(metric="balance"), "biz_sharma", now).startswith("I can't see your bank balance.")


def test_doc_has_four_scenarios():
    assert len(scenario_sql()) == 4
