"""Offline: pydantic alert rule models."""
import pytest
from pydantic import ValidationError

from workflows.alerts.models import AlertExtraction, AlertRuleAdapter


def rule(**kw):
    return AlertRuleAdapter.validate_python(kw)


def test_threshold_normalises_names():
    r = rule(alert_type="threshold", metric=" Stock ", entity="Maggi", operator="lt", value=20)
    assert (r.metric, r.entity, r.value, r.cooldown_minutes) == ("stock", "maggi", 20.0, 1440)


def test_threshold_rejects_unknown_operator():
    with pytest.raises(ValidationError):
        rule(alert_type="threshold", metric="stock", operator="below", value=20)


@pytest.mark.parametrize(
    "extra, cron",
    [
        (dict(frequency="daily", time_of_day="22:00"), "0 22 * * *"),
        (dict(frequency="weekly", time_of_day="09:30", days_of_week=["fri", "mon", "fri"]), "30 9 * * 1,5"),
        (dict(frequency="monthly", time_of_day="08:05", day_of_month=1), "5 8 1 * *"),
    ],
)
def test_scheduled_cron_is_derived_server_side(extra, cron):
    r = rule(alert_type="scheduled", action="report", subject="sales", cron="* * * * *", **extra)
    assert r.cron == cron  # LLM-supplied cron is overwritten


@pytest.mark.parametrize(
    "extra",
    [
        dict(frequency="daily"),  # no time
        dict(frequency="weekly", time_of_day="10:00"),  # no days
        dict(frequency="monthly", time_of_day="10:00"),  # no day_of_month
        dict(frequency="once"),  # no run_at
        dict(frequency="daily", time_of_day="25:00"),  # bad time
    ],
)
def test_scheduled_rejects_incomplete(extra):
    with pytest.raises(ValidationError):
        rule(alert_type="scheduled", action="report", subject="sales", **extra)


def test_once_has_no_cron():
    r = rule(alert_type="scheduled", action="reminder", subject="pay supplier",
             frequency="once", run_at="2026-11-11T15:00:00+05:30")
    assert r.cron is None


def test_advisory_defaults():
    r = rule(alert_type="advisory", metric="Sales", pattern="declining")
    assert (r.metric, r.lookback_days, r.sensitivity, r.evaluation) == ("sales", 7, "medium", "nightly")


def test_extraction_defaults_to_personal_general():
    e = AlertExtraction.model_validate({"is_alert": False})
    assert (e.domain, e.audience, e.rule, e.visible_to) == ("general", "me", None, [])


def test_extraction_forbids_unknown_fields():
    with pytest.raises(ValidationError):
        AlertExtraction.model_validate({"is_alert": True, "priority": "high"})
