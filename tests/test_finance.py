"""Finance workflow: formatting and ranges (offline), queries against generated data (integration)."""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

import workflows.finance.handler as handler
from workflows.finance import queries
from workflows.finance.handler import answer, change, rupees
from workflows.finance.models import FinanceQuery
from workflows.finance.queries import TZ, Payer, Totals, period_range, previous_range

NOW = datetime(2026, 11, 13, 15, 30, tzinfo=TZ)  # Friday afternoon


@pytest.mark.parametrize("amount, text", [(0, "₹0"), (999, "₹999"), (1000, "₹1,000"), (123456, "₹1,23,456"),
                                          (12345678.6, "₹1,23,45,679"), (Decimal("9870.50"), "₹9,871")])
def test_indian_grouping(amount, text):
    assert rupees(amount) == text


def test_percent_change_is_whole_numbers():
    assert change(Decimal(108), Decimal(100), "last Friday") == "8% more than last Friday"
    assert change(Decimal(80), Decimal(100), "x") == "20% less than x"
    assert change(Decimal(100.2), Decimal(100), "x") == "about the same as x"
    assert change(Decimal(5), Decimal(0), "x") is None


@pytest.mark.parametrize(
    "period, first, last_exclusive",
    [
        ("today", date(2026, 11, 13), NOW),
        ("yesterday", date(2026, 11, 12), datetime(2026, 11, 13, tzinfo=TZ)),
        ("this_week", date(2026, 11, 9), NOW),                                  # Monday
        ("last_week", date(2026, 11, 2), datetime(2026, 11, 9, tzinfo=TZ)),
        ("this_month", date(2026, 11, 1), NOW),
        ("last_month", date(2026, 10, 1), datetime(2026, 11, 1, tzinfo=TZ)),
    ],
)
def test_period_ranges_end_no_later_than_now(period, first, last_exclusive):
    r = period_range(period, NOW)
    assert (r.start.date(), r.end) == (first, last_exclusive)


def test_custom_range_and_validation():
    r = period_range("custom", NOW, date(2026, 11, 1), date(2026, 11, 7))
    assert (r.start.date(), r.end.date(), r.label) == (date(2026, 11, 1), date(2026, 11, 8), "01 Nov to 07 Nov")
    with pytest.raises(ValidationError):
        FinanceQuery(metric="sales", period="custom")
    assert FinanceQuery(metric="compare").compare_to == "previous_period"


def test_comparisons_cut_at_the_same_point():
    today = period_range("today", NOW)
    prev = previous_range(today, "today", "previous_period")
    assert (prev.start, prev.end, prev.label) == (today.start - timedelta(days=1), NOW - timedelta(days=1),
                                                  "yesterday at this time")
    week = previous_range(period_range("this_week", NOW), "this_week", "previous_period")
    assert (week.start.date(), week.end) == (date(2026, 11, 2), NOW - timedelta(days=7))
    month = previous_range(period_range("this_month", NOW), "this_month", "previous_period")
    assert (month.start.date(), month.end.date()) == (date(2026, 10, 1), date(2026, 10, 13))
    assert previous_range(today, "today", "same_day_last_week").start.date() == date(2026, 11, 6)


@pytest.fixture
def fake_numbers(monkeypatch):
    """answer() with the queries replaced: sales Rs 12,340 / 86 now, Rs 11,426 before."""
    monkeypatch.setattr(queries, "sales", lambda b, s, e, now=None: Totals(Decimal(12340), 86) if s.date() == NOW.date()
                        else Totals(Decimal(11426), 80))
    monkeypatch.setattr(queries, "collections", queries.sales)  # (UPI-only shop: the same money)
    monkeypatch.setattr(queries, "bank_balance", lambda b, now: None)  # no bank statement feed
    monkeypatch.setattr(queries, "settled_today", lambda b, now: Totals(Decimal("9870.40"), 64))
    monkeypatch.setattr(queries, "failed_payments", lambda b, s, e, now=None: Totals(Decimal(1250), 3))
    monkeypatch.setattr(queries, "top_customers", lambda b, s, e, now=None: [Payer("Selvi", "selvi.m@okdemo",
                                                                                    Decimal(4560), 12)])


@pytest.mark.parametrize(
    "query, reply",
    [
        (FinanceQuery(metric="sales"), "Sales today: ₹12,340 from 86 payments."),
        (FinanceQuery(metric="collections"), "UPI collected today: ₹12,340 from 86 payments."),
        (FinanceQuery(metric="compare", period="today"),
         "Sales today: ₹12,340 from 86 payments. That's 8% more than yesterday at this time (₹11,426)."),
        (FinanceQuery(metric="failed_payments"), "3 payments failed today, worth ₹1,250."),
        (FinanceQuery(metric="top_customers", period="this_month"),
         "Top customers this month:\n1. Selvi: ₹4,560 (12 payments)"),
        (FinanceQuery(metric="settlement"),
         "₹9,870 was settled to your bank today, from 64 payments."),
    ],
)
def test_replies(fake_numbers, query, reply):
    assert answer(query, "biz_sharma", NOW) == reply


def test_balance_is_honest(fake_numbers):
    reply = answer(FinanceQuery(metric="balance"), "biz_sharma", NOW)
    assert reply.startswith("I can't see your bank balance.")
    assert "₹12,340 from 86 payments" in reply and "₹9,870 was settled to your bank today" in reply


def test_not_a_money_question(monkeypatch):
    monkeypatch.setattr(handler, "authorize", lambda phone, perm: type("D", (), {"allowed": True, "business_id": "b",
                                                                                 "__bool__": lambda s: True})())
    monkeypatch.setattr(handler, "extract_finance_query", lambda text, now: FinanceQuery(metric=None))
    assert handler.handle("who won the match?", "919800000001", NOW) == handler.NOT_FINANCE


# --------------------------------------------------------------------------- #
# Integration: queries against generated data, checked with plain Python over the same rows
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def sharma(seeded_db):
    from data.synthetic.generate import generate, load
    from db import get_conn

    now = datetime.now(TZ)
    txns, planned = generate("biz_sharma", 120, 42, now)
    with get_conn() as conn:
        load(conn, "biz_sharma", txns, planned, reset=True)
    return now, txns


def expected(txns, start, end, status="success"):
    rows = [t for t in txns if t.direction == "credit" and t.status == status and t.counterparty_type == "customer"
            and start <= t.ts < end]
    return Totals(Decimal(sum(t.amount for t in rows)), len(rows))


@pytest.mark.integration
@pytest.mark.parametrize("period", ["today", "yesterday", "this_week", "last_week", "this_month", "last_month"])
def test_sales_match_the_generated_rows(sharma, period):
    now, txns = sharma
    r = period_range(period, now)
    assert queries.sales("biz_sharma", r.start, r.end, now) == expected(txns, r.start, r.end)


@pytest.mark.integration
def test_failed_top_and_settled(sharma):
    now, txns = sharma
    r = period_range("this_month", now)
    assert queries.failed_payments("biz_sharma", r.start, r.end, now) == expected(txns, r.start, r.end, "failed")
    top = queries.top_customers("biz_sharma", r.start, r.end, now, limit=3)
    assert len(top) == 3 and top[0].amount >= top[1].amount >= top[2].amount
    y = period_range("yesterday", now)
    assert queries.settled_today("biz_sharma", now) == expected(txns, y.start, y.end)


@pytest.mark.integration
def test_personal_transfers_are_not_sales(sharma):
    now, txns = sharma
    start = now - timedelta(days=119)
    personal = sum(t.amount for t in txns if t.counterparty_type == "personal" and t.ts >= start)
    assert personal > 0
    assert queries.sales("biz_sharma", start, now, now).amount == expected(txns, start, now).amount


@pytest.mark.integration
def test_handle_checks_rbac_and_answers_balance_honestly(sharma, monkeypatch):
    from tests.conftest import KIRANA_OWNER, MEGA_INV_STAFF

    monkeypatch.setattr(handler, "extract_finance_query", lambda text, now: FinanceQuery(metric="balance"))
    reply = handler.handle("how much balance do I have?", KIRANA_OWNER)
    assert reply.startswith("I can't see your bank balance.") and "UPI collected today ₹" in reply
    assert "don't work in finance" in handler.handle("how much balance do I have?", MEGA_INV_STAFF)


def test_answer_if_money_question(fake_numbers, monkeypatch):
    checked = []
    monkeypatch.setattr(handler, "authorize", lambda phone, perm: checked.append(perm) or type(
        "D", (), {"business_id": "biz_sharma", "__bool__": lambda s: True})())
    monkeypatch.setattr(handler, "extract_finance_query", lambda text, now: FinanceQuery(metric=None))
    assert handler.answer_if_money_question("hi", "919800000001", NOW) is None
    assert checked == []                                   # no RBAC check (or audit row) for non-money messages
    monkeypatch.setattr(handler, "extract_finance_query", lambda text, now: FinanceQuery(metric="sales"))
    assert handler.answer_if_money_question("sales?", "919800000001", NOW) == "Sales today: ₹12,340 from 86 payments."


def test_balance_from_the_bank_statement_feed(fake_numbers, monkeypatch):
    from datetime import datetime as dt
    monkeypatch.setattr(queries, "bank_balance", lambda b, now: (Decimal("184512.50"), dt(2026, 11, 13, 20, 0)))
    reply = answer(FinanceQuery(metric="balance"), "M001", NOW)
    assert reply.startswith("Bank balance: ₹1,84,513 (bank statement, 13 Nov 20:00).")


def test_bills_are_counted_as_bills(fake_numbers, monkeypatch):
    monkeypatch.setattr(queries, "sales", lambda b, s, e, now=None: Totals(Decimal(28410), 112, "bill"))
    assert answer(FinanceQuery(metric="sales"), "M001", NOW) == "Sales today: ₹28,410 from 112 bills."
