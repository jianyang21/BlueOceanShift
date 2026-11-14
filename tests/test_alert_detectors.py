"""Advisory detectors: pure functions over a daily series (no database)."""
from datetime import date, timedelta

import pytest

from workflows.alerts.detectors import days_needed, detect
from workflows.alerts.models import AdvisoryRule

TODAY = date(2026, 11, 13)  # a Friday


def rule(**kw):
    return AdvisoryRule(**{"metric": "sales", **kw})


def series(*values, today=TODAY):
    """series(a, b, c) -> {today-1: c, today-2: b, today-3: a}: oldest first, ending yesterday."""
    return {today - timedelta(days=len(values) - i): v for i, v in enumerate(values)}


def test_declining_fires_on_a_big_enough_drop():
    values = series(*[1000] * 7, *[800] * 7)
    found = detect(rule(pattern="declining"), "flow", values, TODAY)
    assert found.numbers == {"last": 5600, "before": 7000, "change": pytest.approx(-0.2), "days": 7}
    assert detect(rule(pattern="increasing"), "flow", values, TODAY) is None
    assert detect(rule(pattern="declining", sensitivity="low"), "flow", values, TODAY) is None  # needs 25%


def test_trend_ignores_today_and_needs_history():
    values = series(*[1000] * 14)
    values[TODAY] = 0                                     # today is still in progress: not part of the window
    assert detect(rule(pattern="declining"), "flow", values, TODAY) is None
    assert detect(rule(pattern="declining"), "flow", series(*[0] * 7, *[500] * 7), TODAY) is None  # nothing before


def test_level_trend_averages_the_readings_it_has():
    values = series(*[40, None, 42, 38, None, 40, 40], *[20, 22, None, 18, 20, 20, 20])
    found = detect(rule(pattern="declining", metric="stock", entity="maggi"), "level", values, TODAY)
    assert found.numbers["last"] == 20 and found.numbers["before"] == 40
    sparse = series(*[40] * 7, None, None, None, None, None, 20, 20)
    assert detect(rule(pattern="declining"), "level", sparse, TODAY) is None  # too few readings this week


def test_anomaly_compares_with_the_same_weekday():
    values = {TODAY - timedelta(days=7 * k): v
              for k, v in enumerate([950, 1000, 1050, 1000, 980, 1020, 990, 1010], start=1)}
    values[TODAY - timedelta(days=1)] = 9999              # a different weekday: ignored
    values[TODAY] = 5000
    found = detect(rule(pattern="anomaly"), "flow", values, TODAY)
    assert found.numbers["today"] == 5000 and found.numbers["usual"] == pytest.approx(1000)
    values[TODAY] = 1030
    assert detect(rule(pattern="anomaly"), "flow", values, TODAY) is None


def test_anomaly_needs_four_weeks_of_history():
    values = {TODAY - timedelta(days=7 * k): 1000 + k for k in range(1, 4)}
    values[TODAY] = 5000
    assert detect(rule(pattern="anomaly"), "flow", values, TODAY) is None


def test_volatile_fires_when_swings_grow():
    calm, wild = [1000, 1020, 980, 1010, 990, 1000, 1000], [400, 1600, 500, 1500, 300, 1700, 1000]
    found = detect(rule(pattern="volatile"), "flow", series(*calm, *wild), TODAY)
    assert found.numbers["low"] == 300 and found.numbers["high"] == 1700
    assert detect(rule(pattern="volatile"), "flow", series(*wild, *wild), TODAY) is None   # always this wild
    assert detect(rule(pattern="volatile"), "flow", series(*calm, *calm), TODAY) is None


def test_days_needed():
    assert days_needed(rule(pattern="declining", lookback_days=10), "flow") == 20
    assert days_needed(rule(pattern="anomaly"), "flow") == 56
    assert days_needed(rule(pattern="anomaly"), "level") == 14


def test_advisories_that_could_never_fire_are_questioned_not_saved():
    from workflows.alerts.extractor import watch_problem
    assert "expenses" in watch_problem(rule(metric="expenses", pattern="declining"))
    assert watch_problem(rule(metric="stock", pattern="declining")) == "Which item should I watch the stock of?"
    assert watch_problem(rule(metric="UPI payments", pattern="anomaly")) is None
    assert watch_problem(rule(metric="sales", entity="maggi", pattern="declining")) is None
