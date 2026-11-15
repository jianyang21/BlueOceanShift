"""
Finance workflow: handle(text, phone) -> a short WhatsApp reply.

    rbac.authorize(FINANCE_VIEW) -> the LLM fills a FinanceQuery -> fixed queries (queries.py) -> reply

Numbers come only from the queries; the reply never invents any. There's no bank balance in our data,
so "balance" is answered with what we do know and says plainly that the balance isn't visible.
Money uses Indian grouping (Rs 1,23,456); percent changes are whole numbers.
"""
from __future__ import annotations

import os
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from rbac import Permission, authorize
from workflows.finance import queries
from workflows.finance.extractor import extract_finance_query
from workflows.finance.guard import safe_clarification, screen_reply
from workflows.finance.models import FinanceQuery

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
PRIVATE_METRICS = {"balance", "top_customers"}   # need FINANCE_PRIVATE: owners and managers, not staff
NO_NAME = "A customer (no name on UPI)"         # never fall back to the UPI ID or phone number
NOT_FINANCE = ('I can answer questions about your UPI sales, e.g. "How much did I collect today?" '
               'or "This week vs last week".')


def rupees(amount: Decimal | int | float) -> str:
    """Indian grouping, whole rupees: 123456.7 -> 'Rs 1,23,457' (with the rupee sign)."""
    n = int(Decimal(str(amount)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sign, s = ("-" if n < 0 else ""), str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join([head] + groups + [tail]) if head else ",".join(groups + [tail])
    return f"{sign}₹{s}"


def payments(n: int) -> str:
    return f"{n} payment" + ("" if n == 1 else "s")


def counted(t: queries.Totals) -> str:
    """'96 bills' / '1 payment': what a total was made of."""
    return f"{t.count} {t.noun}" + ("" if t.count == 1 else "s")


def change(now_amount: Decimal, before: Decimal, label: str) -> Optional[str]:
    """'8% more than yesterday at this time', or None when there's nothing to compare with."""
    if not before:
        return None
    pct = round((Decimal(now_amount) - before) * 100 / before)
    if pct == 0:
        return f"about the same as {label}"
    return f"{abs(pct)}% {'more' if pct > 0 else 'less'} than {label}"


def answer(q: FinanceQuery, business_id: str, now: datetime) -> str:
    """The reply for an extracted query. Only numbers from queries.py go into it."""
    if q.metric == "balance":
        today = queries.period_range("today", now)
        got = queries.collections(business_id, today.start, today.end, now)
        settled = queries.settled_today(business_id, now)
        seen = (f"UPI collected today {rupees(got.amount)} from {payments(got.count)}; {rupees(settled.amount)} "
                "was settled to your bank today.")
        balance = queries.bank_balance(business_id, now)
        if balance:
            amount, as_of = balance
            return f"Bank balance: {rupees(amount)} (bank statement, {as_of:%d %b %H:%M}). {seen}"
        return f"I can't see your bank balance. What I can see: {seen}"
    if q.metric == "settlement":
        settled = queries.settled_today(business_id, now)
        return f"{rupees(settled.amount)} was settled to your bank today, from {payments(settled.count)}."

    r = queries.period_range(q.period, now, q.start, q.end)
    if q.metric == "failed_payments":
        failed = queries.failed_payments(business_id, r.start, r.end, now)
        if not failed.count:
            return f"No failed UPI payments {r.label}."
        return f"{payments(failed.count).capitalize()} failed {r.label}, worth {rupees(failed.amount)}."
    if q.metric == "top_customers":
        top = queries.top_customers(business_id, r.start, r.end, now)
        if not top:
            return f"No customer payments {r.label} yet."
        lines = [f"{i}. {p.name or NO_NAME}: {rupees(p.amount)} ({payments(p.count)})" for i, p in enumerate(top, 1)]
        return f"Top customers {r.label}:\n" + "\n".join(lines)

    # sales (all bills, where the shop has them) / collections (UPI) / compare
    total = queries.collections if q.metric == "collections" else queries.sales
    got = total(business_id, r.start, r.end, now)
    word = "UPI collected" if q.metric == "collections" else "Sales"
    if not got.count:
        reply = f"No sales recorded {r.label} yet." if r.label in ("today", "this week", "this month") \
            else f"No sales recorded {r.label}."
    else:
        reply = f"{word} {r.label}: {rupees(got.amount)} from {counted(got)}."
    if q.compare_to:
        prev = queries.previous_range(r, q.period, q.compare_to)
        before = total(business_id, prev.start, prev.end, now)
        diff = change(got.amount, before.amount, prev.label)
        reply += (f" That's {diff} ({rupees(before.amount)})." if diff
                  else f" There were no sales in {prev.label} to compare with.")
    return reply


def _answer_checked(q: FinanceQuery, phone: str, business_id: str, now: datetime) -> str:
    """The bank balance and customer names need FINANCE_PRIVATE (audited); every reply is screened."""
    if q.metric in PRIVATE_METRICS:
        private = authorize(phone, Permission.FINANCE_PRIVATE, business_id=business_id)
        if not private:
            return private.reason
    return screen_reply(answer(q, business_id, now))


def answer_if_money_question(text: str, phone: str, now: Optional[datetime] = None) -> Optional[str]:
    """For messages the classifier didn't file under finance: the reply if this is a money question after
    all ("who are my top customers?"), else None. The RBAC check only runs when it is one."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    q = extract_finance_query(text, now)
    if q.metric is None:
        return None
    decision = authorize(phone, Permission.FINANCE_VIEW)
    if not decision:
        return decision.reason
    return _answer_checked(q, phone, decision.business_id, now)


def handle(text: str, phone: str, now: Optional[datetime] = None) -> str:
    decision = authorize(phone, Permission.FINANCE_VIEW)
    if not decision:
        return decision.reason
    now = (now or datetime.now(TZ)).astimezone(TZ)
    q = extract_finance_query(text, now)
    if q.metric is None:
        # the LLM's own words are sent only if they're a short, harmless question
        return safe_clarification(q.clarification) or NOT_FINANCE
    return _answer_checked(q, phone, decision.business_id, now)
