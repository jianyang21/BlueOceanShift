"""
Alert extractor: user text -> validated JSON rule -> RBAC gate -> alerts table.

Called after the orchestrator classifies a message as "Alerts-workflow":

    from workflows.alerts import process_alert
    result = process_alert(text, phone=sender)
    reply(result.message)

Env:
    SARVAM_API_KEY - Sarvam key (required); model and reasoning are set in llm/
    DATABASE_URL   - postgresql://user:pass@host:5432/db
    ALERT_TZ       - default timezone for schedules, defaults to Asia/Kolkata
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from openai import OpenAI
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from workflows.alerts.dedupe import dedupe_key, describe, subject
from workflows.alerts.models import AlertExtraction, AlertRule, AlertRuleAdapter, ScheduledRule
from workflows.alerts.schedule import next_run
from db import get_conn
from llm import chat_json
from rbac import Audience, Decision, Domain, Permission, Scope, authorize

load_dotenv()

DEFAULT_TZ = os.getenv("ALERT_TZ", "Asia/Kolkata")
MAX_ATTEMPTS = 2  # first try + one repair round with the validation error
# Metrics whose domain is fixed (product fields vs the bank). Sales is left to the model: an item's sales can be
# the inventory team's business.
METRIC_DOMAIN = {"stock": "inventory", "price": "inventory", "cost": "inventory", "balance": "finance"}

SYSTEM_PROMPT = """You convert a business user's chat message into an alert rule.

There are exactly three alert types:
1. "threshold"  - fires when a live value crosses a number.
   e.g. "tell me when Maggi stock goes below 20" -> metric=stock, entity=maggi, operator=lt, value=20
   metric is one of: stock, price (selling price), cost (purchase price), sales (today's sales; with an
   entity = that item's quantity sold today), balance (bank balance) - when the user means one of those.
   If they mean something else (footfall, customers, electricity units...), write their own word as the
   metric. Never swap in a different metric.
   e.g. "alert me if today's sales cross 50000" -> metric=sales, entity=null, operator=gt, value=50000
   e.g. "tell me if bank balance drops below 10000" -> metric=balance, entity=null, operator=lt, value=10000
2. "scheduled"  - fires on the clock (a recurring report or a one-time reminder).
   e.g. "send me sales every day at 10 PM" -> action=report, subject=sales, frequency=daily, time_of_day=22:00
   e.g. "remind me tomorrow at 3pm to pay the supplier" -> action=reminder, frequency=once, run_at=<ISO datetime>
   It needs a "when" from the user: once = a date and time, daily = a time, weekly = the day(s) and a time,
   monthly = the date and a time. If the message doesn't say it, set rule=null and ask for it.
3. "advisory"   - fires on a fuzzy pattern/trend over time, with no exact number.
   e.g. "warn me if sales are slipping" -> metric=sales, pattern=declining
   e.g. "let me know if Maggi sales are dropping" -> metric=sales, entity=maggi, pattern=declining
   e.g. "tell me if UPI payments look unusual" -> metric=collections, pattern=anomaly
   e.g. "warn me if rice stock is running down faster" -> metric=stock, entity=rice, pattern=declining
   metric is one of: sales (billed sales; with an entity = that item's quantity sold), collections
   (UPI money received), failed_payments (failed UPI payments), stock (needs an entity) - when the user
   means one of those. If they mean something else (expenses, purchases...), write their own word as the
   metric; never swap in a different one.

Rules:
- Output ONLY a JSON object that matches the JSON Schema below. No prose, no markdown.
- If the user gives an exact number to compare against, it is "threshold", not "advisory".
- Never invent numbers, times or items the user did not state. If something required is
  missing (e.g. no threshold value, no time), set rule=null and put a short question in "clarification".
- If the message is not an alert/reminder request at all, set is_alert=false and rule=null.
- Tamil/Tanglish words: keela/keezha pona = goes below, mela pona/thaandina = goes above, sollu/sollunga =
  tell me, ellarukkum = everyone, kammi aana/kammi aagitte = getting low (a trend), remind pannu = remind me,
  anuppu = send, dhinamum = every day, vilai/rate = price, naalai = tomorrow, kaalai = morning,
  rathiri = night, mani = o'clock.
  "paruppu keezha pona enakku sollunga" (goes below, no number) = threshold with the number missing: ask.
  "paal stock kammi aagitte irukka nu paathu sollu" (keeps getting low, no number) = advisory,
  metric=stock, entity=paal, pattern=declining.
- Resolve relative dates ("tomorrow", "next Monday") using the current time given below.
- Leave "cron" null; the server computes it.
- "domain": what the alert is about. Stock/goods/shipments and an item's price or cost = inventory;
  sales/payments/invoices/expenses/balance = finance; anything else (e.g. "remind me to call mom") = general.
- "audience": "everyone" only when the user clearly asks for others to get it too
  ("for everyone", "my team", "the team", "the whole team", "all staff", "ellarukkum"). If unsure, "me".
- "visible_to": only other people explicitly named to also receive the alert. Never include the user ("me").
- "clarification": one short, plain question a shopkeeper can answer, e.g. "Below what quantity of paruppu
  should I alert you?" (no unit the user didn't say). When you ask a question, set rule=null.

JSON Schema:
{schema}
"""


@dataclass
class AlertResult:
    # "created" | "exists" (the same alert is already active) | "updated" (its value changed)
    # | "denied" | "needs_clarification" | "not_alert"
    status: str
    message: str  # ready to send back on WhatsApp
    alert_id: Optional[str] = None
    extraction: Optional[AlertExtraction] = None
    decision: Optional[Decision] = None


# --------------------------------------------------------------------------- #
# LLM extraction
# --------------------------------------------------------------------------- #
def extract_alert(text: str, client: Optional[OpenAI] = None, tz: str = DEFAULT_TZ) -> AlertExtraction:
    """Ask the LLM (Sarvam, see llm/) for a rule and validate it with pydantic, retrying once with the error."""
    now = datetime.now(ZoneInfo(tz))
    system = SYSTEM_PROMPT.format(schema=json.dumps(AlertExtraction.model_json_schema()))
    messages = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": f"Current time: {now.isoformat()} ({tz}). Default timezone: {tz}.\n\nMessage: {text}",
        },
    ]

    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        raw = chat_json(messages, client)
        try:
            extraction = AlertExtraction.model_validate_json(raw)
        except ValidationError as e:
            asked = _ask_for_missing_when(raw)
            if asked is not None:  # a reminder/report with no time: ask, don't make the model invent one
                return asked
            last_err = e
            messages += [
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON object only.",
                },
            ]
            continue
        # Claims to be an alert but has nothing to save -> ask for detail.
        if extraction.is_alert and extraction.rule is None and not extraction.clarification:
            extraction.clarification = "Could you give a bit more detail about the alert you want?"
        return _settle(extraction, text)

    raise ValueError(f"LLM did not return a valid alert rule after {MAX_ATTEMPTS} attempts: {last_err}")


# What the user must say for each kind of schedule, and an example of saying it.
_WHEN_NEEDS = {
    "once": (("run_at",), "the date and time", '"remind me tomorrow at 9 am to pay rent"'),
    "daily": (("time_of_day",), "the time", '"every day at 9 pm"'),
    "weekly": (("days_of_week", "time_of_day"), "the day of the week and the time", '"every Monday at 9 pm"'),
    "monthly": (("day_of_month", "time_of_day"), "the date and the time", '"on the 1st of every month at 10 am"'),
}
# Any of these in the message means the user said when (a number, or a time-of-day word, English or Tamil).
_SAYS_WHEN = re.compile(
    r"\d|\b(morning|evening|night|tonight|noon|afternoon|midnight|kaa?lai\w*|maalai|saa?yangalam|ra+thiri|"
    r"iravu|madhiyam|mani\w*|o'?clock)\b", re.IGNORECASE)


_NUMBER = re.compile(r"(\d+(?:\.\d+)?)(?:\s*(k|thousand|l|lakhs?|lacs?|cr|crores?)\b)?", re.IGNORECASE)
_SCALE = {"k": 1e3, "thousand": 1e3, "l": 1e5, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5,
          "cr": 1e7, "crore": 1e7, "crores": 1e7}


def numbers_in(text: str) -> set[float]:
    """Every number written in the message: '50,000' and '1,00,000' whole, '10k' = 10000, '1.5 lakh' = 150000."""
    found = set()
    for n, unit in _NUMBER.findall(re.sub(r"(?<=\d),(?=\d)", "", text)):
        found.add(float(n))
        if unit:
            found.add(float(n) * _SCALE[unit.lower()])
    return found


def _when_question(action: Optional[str], frequency: str) -> str:
    _, what, example = _WHEN_NEEDS.get(frequency, _WHEN_NEEDS["once"])
    thing = "send this report" if action == "report" else "remind you"
    return f"When should I {thing}? Please send the request again with {what}, e.g. {example}."


def _ask_for_missing_when(raw: str) -> Optional[AlertExtraction]:
    """The model's JSON failed only because a schedule has no time/day/date: the clarifying question for it,
    else None (a real formatting problem, which the repair retry handles)."""
    try:
        data = json.loads(raw)
        rule = data.get("rule") or {}
        needs = _WHEN_NEEDS[rule.get("frequency")][0]
    except (ValueError, AttributeError, KeyError, TypeError):
        return None
    if rule.get("alert_type") != "scheduled" or all(rule.get(k) for k in needs):
        return None
    try:
        return AlertExtraction(is_alert=True, domain=data.get("domain") or "general",
                               audience=data.get("audience") or "me", rule=None,
                               clarification=_when_question(rule.get("action"), rule["frequency"]))
    except ValidationError:
        return None


def _settle(extraction: AlertExtraction, text: str) -> AlertExtraction:
    """Checks the model can't be trusted with:
    - a rule that comes with a question: the model wasn't sure, so ask rather than save its guess;
    - a schedule the user gave no time for ("remind me to pay the bill"): the model makes one up, so ask;
    - a threshold number that isn't in the message ("Maggi stock goes below" -> 0): ask for it;
    - the domain of a metric we know (price and cost are product fields, so inventory): from the metric,
      not the model's guess, so the RBAC check doesn't depend on wording."""
    rule = extraction.rule
    if rule is None:
        return extraction
    if extraction.clarification:
        extraction.rule = None
        return extraction
    if isinstance(rule, ScheduledRule) and not _SAYS_WHEN.search(text):
        extraction.rule = None
        extraction.clarification = _when_question(rule.action, rule.frequency.value)
        return extraction
    if rule.alert_type == "threshold" and rule.value not in numbers_in(text):
        extraction.rule = None
        what = f"{rule.entity} {rule.metric}" if rule.entity else rule.metric
        extraction.clarification = (f"At what number should I alert you about {what}? Please send it again "
                                    f'with the number, e.g. "alert me when Maggi stock goes below 20".')
        return extraction
    if rule.alert_type in ("threshold", "advisory"):
        from workflows.alerts.metrics import metric
        mt = metric(rule.metric)
        if mt is not None and mt.name in METRIC_DOMAIN:
            extraction.domain = METRIC_DOMAIN[mt.name]
        elif mt is not None and mt.name == "sales" and rule.alert_type == "advisory" and not rule.entity:
            extraction.domain = "finance"  # the shop's sales trend is money; one item's sales is left to the model
    return extraction


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
INSERT_SQL = """
INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope,
                    department_id, rule, source_text, visible_ppl, next_run_at, dedupe_key)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
FIND_SQL = "SELECT alert_id, rule, created_at FROM alerts WHERE dedupe_key = %s AND is_active FOR UPDATE"
# A changed value starts afresh: no cooldown from the old value, and the runner picks the next check time.
UPDATE_SQL = """
UPDATE alerts SET rule = %s, domain = %s, source_text = %s, visible_ppl = %s, next_run_at = %s,
                  last_fired_at = NULL
 WHERE alert_id = %s
"""


@dataclass
class Stored:
    status: str                         # "created" | "exists" | "updated"
    alert_id: str
    previous: Optional[AlertRule] = None   # the rule before an update
    created_at: Optional[datetime] = None  # when the existing alert was made ("exists" / "updated")


def store_alert(conn: psycopg.Connection, extraction: AlertExtraction, decision: Decision, source_text: str,
                now: Optional[datetime] = None) -> Stored:
    """Save an alert the gate has already allowed, unless the same alert is active already (see dedupe.py):
    then nothing changes ("exists"), or only its value does ("updated").
    Scheduled alerts get next_run_at (run_at for "once", else the next cron time); workers/alert_runner.py
    sets it up for the others."""
    assert extraction.rule is not None and decision.allowed
    rule = extraction.rule
    # Personal alerts go only to the creator, so extra named people are dropped.
    visible = [] if decision.scope is Scope.PERSONAL else list(dict.fromkeys(extraction.visible_to))
    next_run_at = (next_run(rule, now or datetime.now(ZoneInfo(rule.timezone)))
                   if isinstance(rule, ScheduledRule) else None)
    key = dedupe_key(rule, decision.business_id, decision.scope.value, decision.department_id, decision.user_id)
    cur = conn.cursor(row_factory=dict_row)

    existing = cur.execute(FIND_SQL, (key,)).fetchone()
    if existing is None:
        alert_id = str(uuid.uuid4())
        try:
            with conn.transaction():  # a savepoint: losing the race below undoes only this insert
                cur.execute(INSERT_SQL, (alert_id, decision.business_id, decision.user_id, rule.alert_type,
                                         extraction.domain, decision.scope.value, decision.department_id,
                                         Jsonb(rule.model_dump(mode="json")), source_text, Jsonb(visible),
                                         next_run_at, key))
        except psycopg.errors.UniqueViolation:  # the same alert was saved a moment ago by another message
            existing = cur.execute(FIND_SQL, (key,)).fetchone()
        else:
            conn.commit()
            return Stored("created", alert_id)

    old = AlertRuleAdapter.validate_python(existing["rule"])
    if old == rule:
        conn.commit()
        return Stored("exists", existing["alert_id"], created_at=existing["created_at"])
    cur.execute(UPDATE_SQL, (Jsonb(rule.model_dump(mode="json")), extraction.domain, source_text, Jsonb(visible),
                             next_run_at, existing["alert_id"]))
    conn.commit()
    return Stored("updated", existing["alert_id"], previous=old, created_at=existing["created_at"])


def save_alert(conn: psycopg.Connection, extraction: AlertExtraction, decision: Decision, source_text: str,
               now: Optional[datetime] = None) -> str:
    """store_alert(), returning only the alert_id (new or the existing one)."""
    return store_alert(conn, extraction, decision, source_text, now).alert_id


_SCOPE_TEXT = {
    Scope.PERSONAL: "just for you",
    Scope.DEPARTMENT: "for your whole department",
    Scope.BUSINESS: "for everyone in the business",
}


def watch_problem(rule) -> Optional[str]:
    """A threshold or advisory alert we could never fire (metric with no data source, or an item metric without an item)
    -> the question to ask instead of saving it. None when it can be watched."""
    if rule.alert_type == "advisory":
        from workflows.alerts.advisory import problem
        return problem(rule)
    if rule.alert_type != "threshold":
        return None
    from workflows.alerts.metrics import METRICS, metric
    mt = metric(rule.metric)
    if mt is None:
        names = ", ".join(m.name for m in METRICS)
        return f"I can't watch \"{rule.metric}\" yet. I can alert on: {names}. Which one did you mean?"
    if mt.entity == "required" and not rule.entity:
        return f"Which item should I watch the {mt.name} of?"
    return None


def item_problem(rule, business_id: Optional[str]) -> Optional[str]:
    """The alert names an item this shop doesn't sell ("football" at a bakery) -> ask, don't save an alert that
    can never fire. Shops without a product catalogue are not checked (nothing to check against)."""
    if rule.alert_type not in ("threshold", "advisory") or not rule.entity or not business_id:
        return None
    if rule.alert_type == "advisory":
        from workflows.alerts.advisory_metrics import metric
    else:
        from workflows.alerts.metrics import metric
    mt = metric(rule.metric)
    if mt is None or mt.entity == "none":
        return None
    try:
        from workflows.inventory.catalog import load_catalog
        if not load_catalog(business_id):
            return None
    except Exception:                                 # no shop data loaded (dev seed only)
        return None
    from workflows.alerts.threshold import resolve_entity
    if resolve_entity(business_id, rule.entity) is None:
        return (f"I couldn't find \"{rule.entity}\" in your products. Please send the alert again with the "
                f"item's name as you sell it, or its code (e.g. B004).")
    return None


# --------------------------------------------------------------------------- #
# Entry point used by the orchestrator / WhatsApp bot
# --------------------------------------------------------------------------- #
def process_alert(text: str, phone: str, conn: Optional[psycopg.Connection] = None) -> AlertResult:
    extraction = extract_alert(text)

    if not extraction.is_alert:
        return AlertResult("not_alert", "That doesn't look like an alert request.", extraction=extraction)
    if extraction.rule is None:
        return AlertResult("needs_clarification", extraction.clarification or "", extraction=extraction)

    problem = watch_problem(extraction.rule)
    if problem:
        return AlertResult("needs_clarification", problem, extraction=extraction)

    decision = authorize(
        phone, Permission.ALERTS_CREATE, domain=Domain(extraction.domain), audience=Audience(extraction.audience)
    )
    if not decision:
        return AlertResult("denied", decision.reason, extraction=extraction, decision=decision)

    problem = item_problem(extraction.rule, decision.business_id)
    if problem:
        return AlertResult("needs_clarification", problem, extraction=extraction, decision=decision)

    own_conn = conn is None
    conn = conn or get_conn()
    try:
        stored = store_alert(conn, extraction, decision, text)
    finally:
        if own_conn:
            conn.close()

    rule, scope_text = extraction.rule, _SCOPE_TEXT[decision.scope]
    if stored.status == "exists":
        made = stored.created_at.astimezone(ZoneInfo(DEFAULT_TZ)) if stored.created_at else None
        since = f"{made.day} {made:%b}" if made else ""
        msg = (f"You already have this {rule.alert_type} alert {scope_text}"
               f"{f' (set on {since})' if since else ''}. Nothing new was created.")
        return AlertResult("exists", msg, alert_id=stored.alert_id, extraction=extraction, decision=decision)
    if stored.status == "updated":
        now_text, was_text = describe(rule), describe(stored.previous)
        change = f": now {now_text} (was {was_text})" if now_text != was_text else ""
        msg = f"Updated your {subject(rule)} alert {scope_text}{change}. No second alert was added."
        return AlertResult("updated", msg, alert_id=stored.alert_id, extraction=extraction, decision=decision)

    msg = f"{rule.alert_type.capitalize()} alert created {scope_text}."
    if decision.scope is Scope.PERSONAL and extraction.visible_to:
        msg += " (Others you named weren't added, since this alert is just for you.)"
    if decision.note:
        msg += f" {decision.note}"
    return AlertResult("created", msg, alert_id=stored.alert_id, extraction=extraction, decision=decision)

