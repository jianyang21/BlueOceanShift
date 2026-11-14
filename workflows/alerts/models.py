"""
Pydantic models for alert rules.

These are the single source of truth for the JSON stored in alerts.rule.
The extractor validates LLM output against them, and the future evaluators
(Kafka stream consumer, scheduler, nightly advisory job) can load rows back
with AlertRule.validate_python(row["rule"]).
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _norm(v: Optional[str]) -> Optional[str]:
    # Entities/metrics are stored lowercase so the stream evaluator can
    # match incoming events against an index without case games.
    return v.strip().lower() if isinstance(v, str) and v.strip() else None


# --------------------------------------------------------------------------- #
# Threshold: "tell me when Maggi stock goes below 20"  -> Kafka stream evaluator
# --------------------------------------------------------------------------- #
class Operator(str, Enum):
    lt = "lt"
    lte = "lte"
    gt = "gt"
    gte = "gte"
    eq = "eq"


class ThresholdRule(_Base):
    alert_type: Literal["threshold"] = "threshold"
    metric: str = Field(description="What is measured, e.g. 'stock', 'price', 'sales', 'balance'.")
    entity: Optional[str] = Field(
        None, description="The item/account/location the metric is about, e.g. 'maggi'. Null if global."
    )
    operator: Operator = Field(description="Comparison: lt, lte, gt, gte, eq.")
    value: float = Field(description="Numeric threshold to compare against.")
    unit: Optional[str] = Field(None, description="Unit if stated, e.g. 'units', 'cartons', 'INR'.")
    cooldown_minutes: int = Field(
        1440, ge=0,
        description="After an alert is sent, no repeat for this many minutes (default 24 h, to avoid spam). "
        "Only change it if the user asks, e.g. 'remind me at most every hour' -> 60.",
    )

    @field_validator("metric", "entity", "unit")
    @classmethod
    def _normalise(cls, v: Optional[str]) -> Optional[str]:
        return _norm(v)


# --------------------------------------------------------------------------- #
# Scheduled: "send me sales every day at 10 PM"  -> Celery Beat / cron
# --------------------------------------------------------------------------- #
class Frequency(str, Enum):
    once = "once"
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"


Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_CRON_DOW = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


class ScheduledRule(_Base):
    alert_type: Literal["scheduled"] = "scheduled"
    action: Literal["report", "reminder"] = Field(
        description="'report' = send data (e.g. sales summary); 'reminder' = send a message/note."
    )
    subject: str = Field(description="What to report or remind about, e.g. 'sales', 'pay supplier invoice'.")
    entity: Optional[str] = Field(None, description="Optional item/account scope, e.g. 'maggi'.")
    frequency: Frequency
    time_of_day: Optional[str] = Field(
        None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="24h HH:MM. Required unless frequency is 'once'."
    )
    days_of_week: list[Weekday] = Field(default_factory=list, description="Only for weekly.")
    day_of_month: Optional[int] = Field(None, ge=1, le=31, description="Only for monthly.")
    run_at: Optional[datetime] = Field(None, description="ISO-8601 datetime. Only for 'once'.")
    timezone: str = Field("Asia/Kolkata", description="IANA timezone name.")
    cron: Optional[str] = Field(None, description="Derived by the server - do not fill.")

    @field_validator("entity")
    @classmethod
    def _normalise(cls, v: Optional[str]) -> Optional[str]:
        return _norm(v)

    @model_validator(mode="after")
    def _check_and_derive_cron(self) -> "ScheduledRule":
        f = self.frequency
        if f is Frequency.once:
            if self.run_at is None:
                raise ValueError("run_at is required when frequency is 'once'")
            self.cron = None
            return self
        if not self.time_of_day:
            raise ValueError(f"time_of_day is required when frequency is '{f.value}'")
        hh, mm = (int(x) for x in self.time_of_day.split(":"))
        if f is Frequency.daily:
            self.cron = f"{mm} {hh} * * *"
        elif f is Frequency.weekly:
            if not self.days_of_week:
                raise ValueError("days_of_week is required when frequency is 'weekly'")
            dows = ",".join(str(_CRON_DOW[d]) for d in sorted(set(self.days_of_week), key=_CRON_DOW.get))
            self.cron = f"{mm} {hh} * * {dows}"
        elif f is Frequency.monthly:
            if self.day_of_month is None:
                raise ValueError("day_of_month is required when frequency is 'monthly'")
            self.cron = f"{mm} {hh} {self.day_of_month} * *"
        return self


# --------------------------------------------------------------------------- #
# Advisory: "warn me if sales are slipping"  -> nightly check (workers/alert_runner.py, workflows/alerts/advisory.py)
# --------------------------------------------------------------------------- #
class AdvisoryRule(_Base):
    alert_type: Literal["advisory"] = "advisory"
    metric: str = Field(description="Metric to watch for a pattern: 'sales' (bills), 'collections' (UPI money "
                        "received), 'failed_payments', or 'stock' (needs an entity).")
    entity: Optional[str] = Field(None, description="Optional item scope, e.g. 'maggi'. Null = whole business.")
    pattern: Literal["declining", "increasing", "anomaly", "volatile"] = Field(
        description="Trend to detect. 'slipping/dropping' = declining; 'spiking/rising' = increasing; "
        "'unusual/weird' = anomaly; 'fluctuating' = volatile."
    )
    lookback_days: int = Field(7, ge=1, le=365, description="Window of history to compare.")
    sensitivity: Literal["low", "medium", "high"] = Field("medium")
    evaluation: Literal["nightly", "weekly"] = Field("nightly")
    notes: Optional[str] = Field(None, description="Any extra nuance from the user to pass to the batch LLM.")

    @field_validator("metric", "entity")
    @classmethod
    def _normalise(cls, v: Optional[str]) -> Optional[str]:
        return _norm(v)


AlertRule = Annotated[Union[ThresholdRule, ScheduledRule, AdvisoryRule], Field(discriminator="alert_type")]
AlertRuleAdapter: TypeAdapter[AlertRule] = TypeAdapter(AlertRule)


class AlertExtraction(_Base):
    """Top-level object the LLM must return."""

    is_alert: bool = Field(description="False if the text is not actually an alert/reminder request.")
    domain: Literal["finance", "inventory", "general"] = Field(
        "general",
        description="finance = money: sales, payments, invoices, expenses, balances, bills. "
        "inventory = goods: stock, items, cartons, shipments, warehouse. general = neither.",
    )
    audience: Literal["me", "everyone"] = Field(
        "me",
        description="'everyone' ONLY if the user explicitly wants others/the team/all staff alerted "
        "('for everyone', 'alert the team', 'notify all staff'). Otherwise 'me'.",
    )
    rule: Optional[AlertRule] = Field(None, description="The extracted rule. Null if is_alert is false or info is missing.")
    visible_to: list[str] = Field(
        default_factory=list,
        description="Other people (names or phone numbers) the user explicitly wants notified. Exclude the user.",
    )
    clarification: Optional[str] = Field(
        None, description="If required info is missing/ambiguous, a short question to ask the user. Else null."
    )
