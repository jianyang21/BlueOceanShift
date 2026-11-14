"""Live: the finance extractor on real Sarvam LLM calls, and the honest "balance" answer end to end."""
from datetime import datetime

import pytest

from workflows.finance.extractor import extract_finance_query
from workflows.finance.queries import TZ

pytestmark = [pytest.mark.llm, pytest.mark.usefixtures("llm_key")]

NOW = datetime(2026, 11, 13, 15, 30, tzinfo=TZ)


@pytest.mark.parametrize(
    "text, metric, period, compare_to",
    [
        ("how much did I collect today?", {"collections", "sales"}, "today", None),
        ("innaiku sales evlo?", {"sales", "collections"}, "today", None),
        ("nethu evlo vandhuchu?", {"collections", "sales"}, "yesterday", None),
        ("last week vs this week", {"compare"}, "this_week", "previous_period"),
        ("any failed payments yesterday?", {"failed_payments"}, "yesterday", None),
        ("indha maasam top customers yaaru?", {"top_customers"}, "this_month", None),
        ("how much balance do I have?", {"balance"}, "today", None),
    ],
)
def test_reads_money_questions(text, metric, period, compare_to):
    q = extract_finance_query(text, NOW)
    assert q.metric in metric and q.period == period and q.compare_to == compare_to


@pytest.mark.integration
def test_balance_question_end_to_end(seeded_db):
    from tests.conftest import KIRANA_OWNER
    from workflows.finance import handle

    reply = handle("how much balance do I have?", KIRANA_OWNER)
    assert reply.startswith("I can't see your bank balance.")
