"""When is a new alert the same as one that already exists?

Two active alerts are the same when they would message the same people about the same thing:

    same business, scope and department (and the same creator for a personal alert), and
    threshold   the same metric, item and direction (below / above / exactly)
    advisory    the same metric, item and pattern (declining / increasing / anomaly / volatile)
    scheduled   the same everything (two reminders at different times are two reminders)

What isn't part of that (the threshold value, the advisory's sensitivity or window) can change: asking for
"sales below 4000" when "sales below 5000" exists updates it instead of adding a second alert.

dedupe_key() hashes the identity; alerts.dedupe_key has a unique index over active alerts (db/schema.sql),
so two identical messages handled at the same moment can't both insert.
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from workflows.alerts.models import AdvisoryRule, AlertRule, Operator, ScheduledRule, ThresholdRule

KEY_VERSION = 1  # bump if the identity changes; old keys then simply stop matching
_DIRECTION = {Operator.lt: "below", Operator.lte: "below", Operator.gt: "above", Operator.gte: "above",
              Operator.eq: "exactly"}
_OP_TEXT = {Operator.lt: "below", Operator.lte: "at or below", Operator.gt: "above", Operator.gte: "at or above",
            Operator.eq: "exactly at"}


def identity(rule: AlertRule) -> dict:
    """The part of a rule that says WHAT is watched (not the value it's compared with)."""
    if isinstance(rule, ThresholdRule):
        return {"metric": rule.metric, "entity": rule.entity, "direction": _DIRECTION[rule.operator]}
    if isinstance(rule, AdvisoryRule):
        return {"metric": rule.metric, "entity": rule.entity, "pattern": rule.pattern}
    if isinstance(rule, ScheduledRule):
        return rule.model_dump(mode="json", exclude={"cron"})  # cron is derived from the rest
    raise TypeError(f"unknown rule type: {type(rule).__name__}")


def dedupe_key(rule: AlertRule, business_id: str, scope: str, department_id: Optional[str],
               created_by: str) -> str:
    who = {"business": business_id, "scope": scope, "department": department_id,
           # A personal alert belongs to its creator; a shared one is the same whoever asks for it again.
           "owner": created_by if scope == "personal" else None}
    raw = json.dumps({"v": KEY_VERSION, "type": rule.alert_type, "who": who, "watch": identity(rule)},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _number(v: float) -> str:
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,}"


def describe(rule: AlertRule) -> str:
    """The changeable part, in words: "below 5,000", "high sensitivity, last 14 days, nightly"."""
    if isinstance(rule, ThresholdRule):
        unit = f" {rule.unit}" if rule.unit and rule.unit.upper() not in ("INR", "RS", "RUPEES") else ""
        return f"{_OP_TEXT[rule.operator]} {_number(rule.value)}{unit}"
    if isinstance(rule, AdvisoryRule):
        return f"{rule.sensitivity} sensitivity, last {rule.lookback_days} days, checked {rule.evaluation}"
    return ""


def subject(rule: AlertRule) -> str:
    """What the alert is about: "sales", "maggi stock", "sending the sales report"."""
    if isinstance(rule, ScheduledRule):
        return rule.subject
    return f"{rule.entity} {rule.metric}" if rule.entity else rule.metric
