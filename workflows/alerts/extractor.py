"""
Alert extractor: user text -> validated JSON rule -> RBAC gate -> alerts table.

Called after the orchestrator classifies a message as "Alerts-workflow":

    from workflows.alerts import process_alert
    result = process_alert(text, phone=sender)
    reply(result.message)

Env:
    GROQ_API_KEY   - Groq key (required)
    GROQ_MODEL     - defaults to openai/gpt-oss-120b
    DATABASE_URL   - postgresql://user:pass@host:5432/db
    ALERT_TZ       - default timezone for schedules, defaults to Asia/Kolkata
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from groq import Groq
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from workflows.alerts.models import AlertExtraction, ScheduledRule
from workflows.alerts.schedule import next_run
from db import get_conn
from rbac import Audience, Decision, Domain, Permission, Scope, authorize

load_dotenv()

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
DEFAULT_TZ = os.getenv("ALERT_TZ", "Asia/Kolkata")
MAX_ATTEMPTS = 2  # first try + one repair round with the validation error

SYSTEM_PROMPT = """You convert a business user's chat message into an alert rule.

There are exactly three alert types:
1. "threshold"  - fires when a live value crosses a number.
   e.g. "tell me when Maggi stock goes below 20" -> metric=stock, entity=maggi, operator=lt, value=20
   metric must be one of: stock, price (selling price), cost (purchase price), sales (today's sales; with an
   entity = that item's quantity sold today), balance (bank balance).
   e.g. "alert me if today's sales cross 50000" -> metric=sales, entity=null, operator=gt, value=50000
   e.g. "tell me if bank balance drops below 10000" -> metric=balance, entity=null, operator=lt, value=10000
2. "scheduled"  - fires on the clock (a recurring report or a one-time reminder).
   e.g. "send me sales every day at 10 PM" -> action=report, subject=sales, frequency=daily, time_of_day=22:00
   e.g. "remind me tomorrow at 3pm to pay the supplier" -> action=reminder, frequency=once, run_at=<ISO datetime>
3. "advisory"   - fires on a fuzzy pattern/trend over time, with no exact number.
   e.g. "warn me if sales are slipping" -> metric=sales, pattern=declining
   e.g. "let me know if Maggi sales are dropping" -> metric=sales, entity=maggi, pattern=declining
   e.g. "tell me if UPI payments look unusual" -> metric=collections, pattern=anomaly
   e.g. "warn me if rice stock is running down faster" -> metric=stock, entity=rice, pattern=declining
   metric must be one of: sales (billed sales; with an entity = that item's quantity sold), collections
   (UPI money received), failed_payments (failed UPI payments), stock (needs an entity).

Rules:
- Output ONLY a JSON object that matches the JSON Schema below. No prose, no markdown.
- If the user gives an exact number to compare against, it is "threshold", not "advisory".
- Never invent numbers, times or items the user did not state. If something required is
  missing (e.g. no threshold value, no time), set rule=null and put a short question in "clarification".
- If the message is not an alert/reminder request at all, set is_alert=false and rule=null.
- Resolve relative dates ("tomorrow", "next Monday") using the current time given below.
- Leave "cron" null; the server computes it.
- "domain": what the alert is about. Stock/goods/shipments = inventory; sales/payments/invoices/
  expenses/balance = finance; anything else (e.g. "remind me to call mom") = general.
- "audience": "everyone" only when the user clearly asks for others to get it too
  ("for everyone", "alert my team", "notify all staff"). If unsure, "me".
- "visible_to": only other people explicitly named to also receive the alert. Never include the user ("me").

JSON Schema:
{schema}
"""


@dataclass
class AlertResult:
    status: str  # "created" | "denied" | "needs_clarification" | "not_alert"
    message: str  # ready to send back on WhatsApp
    alert_id: Optional[str] = None
    extraction: Optional[AlertExtraction] = None
    decision: Optional[Decision] = None


# --------------------------------------------------------------------------- #
# LLM extraction
# --------------------------------------------------------------------------- #
def extract_alert(text: str, client: Optional[Groq] = None, tz: str = DEFAULT_TZ) -> AlertExtraction:
    """Ask Groq for a rule and validate it with pydantic, retrying once with the error."""
    client = client or Groq(api_key=os.environ["GROQ_API_KEY"])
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
        resp = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0,
        )
        raw = resp.choices[0].message.content or ""
        try:
            extraction = AlertExtraction.model_validate_json(raw)
        except ValidationError as e:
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
        return extraction

    raise ValueError(f"LLM did not return a valid alert rule after {MAX_ATTEMPTS} attempts: {last_err}")


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
INSERT_SQL = """
INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope,
                    department_id, rule, source_text, visible_ppl, next_run_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def save_alert(conn: psycopg.Connection, extraction: AlertExtraction, decision: Decision, source_text: str,
               now: Optional[datetime] = None) -> str:
    """Insert an alert the gate has already allowed. Returns the new alert_id.
    Scheduled alerts get next_run_at (run_at for "once", else the next cron time); workers/alert_runner.py
    sets it up for the others."""
    assert extraction.rule is not None and decision.allowed
    alert_id = str(uuid.uuid4())
    # Personal alerts go only to the creator, so extra named people are dropped.
    visible = [] if decision.scope is Scope.PERSONAL else list(dict.fromkeys(extraction.visible_to))
    rule = extraction.rule
    next_run_at = (next_run(rule, now or datetime.now(ZoneInfo(rule.timezone)))
                   if isinstance(rule, ScheduledRule) else None)
    with conn.cursor() as cur:
        cur.execute(
            INSERT_SQL,
            (
                alert_id,
                decision.business_id,
                decision.user_id,
                extraction.rule.alert_type,
                extraction.domain,
                decision.scope.value,
                decision.department_id,
                Jsonb(extraction.rule.model_dump(mode="json")),
                source_text,
                Jsonb(visible),
                next_run_at,
            ),
        )
    conn.commit()
    return alert_id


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
        alert_id = save_alert(conn, extraction, decision, text)
    finally:
        if own_conn:
            conn.close()

    msg = f"{extraction.rule.alert_type.capitalize()} alert created {_SCOPE_TEXT[decision.scope]}."
    if decision.scope is Scope.PERSONAL and extraction.visible_to:
        msg += " (Others you named weren't added, since this alert is just for you.)"
    if decision.note:
        msg += f" {decision.note}"
    return AlertResult("created", msg, alert_id=alert_id, extraction=extraction, decision=decision)

