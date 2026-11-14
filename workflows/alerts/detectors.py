"""Advisory pattern detectors: pure functions over a daily series. No database, no LLM.

    detect(rule, kind, values, today) -> Finding | None

values maps day -> that day's number (None or missing = no reading that day). `kind` says how a window of
days adds up:
    flow   - a total per day (sales, collections): a window is the SUM of its days
    level  - a reading per day (stock): a window is the AVERAGE of the readings it has

Patterns (cut-offs depend on the rule's sensitivity: low / medium / high):
    declining / increasing - the last `lookback_days` full days (ending yesterday) against the same number of
                             days before them: fires on a drop / rise of at least 25% / 15% / 10%.
    anomaly                - today against its usual value: for flows the same weekday over the last 8 weeks
                             (or more, for a longer lookback), for levels the previous days' readings;
                             fires when today is more than 3 / 2.5 / 2 standard deviations away.
    volatile               - day-to-day swings (coefficient of variation) in the last `lookback_days` days
                             against the days before: fires when they grew 2x / 1.5x / 1.25x and are at
                             least 20% of the average.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Mapping, Optional

TREND_CUTOFF = {"low": 0.25, "medium": 0.15, "high": 0.10}
ANOMALY_SIGMAS = {"low": 3.0, "medium": 2.5, "high": 2.0}
VOLATILE_RATIO = {"low": 2.0, "medium": 1.5, "high": 1.25}
VOLATILE_MIN_CV = 0.2          # swings smaller than 20% of the average are never "all over the place"
ANOMALY_WEEKS = 8
ANOMALY_MIN_POINTS = 4         # fewer usable past values than this: not enough history to call anything unusual
LEVEL_ANOMALY_DAYS = 14

Values = Mapping[date, Optional[float]]


@dataclass(frozen=True)
class Finding:
    """What a detector found, with the numbers the message is built from (never invented)."""
    pattern: str
    numbers: dict = field(default_factory=dict)


def days_needed(rule, kind: str) -> int:
    """How many days before today the detector reads (today itself is read too)."""
    n = rule.lookback_days
    if rule.pattern == "anomaly":
        return _anomaly_weeks(rule) * 7 if kind == "flow" else max(n, LEVEL_ANOMALY_DAYS)
    return 2 * n


def detect(rule, kind: str, values: Values, today: date) -> Optional[Finding]:
    if rule.pattern in ("declining", "increasing"):
        return _trend(rule, kind, values, today)
    if rule.pattern == "anomaly":
        return _anomaly(rule, kind, values, today)
    if rule.pattern == "volatile":
        return _volatile(rule, values, today)
    return None


# --------------------------------------------------------------------------- #
def _days(values: Values, today: date, first: int, last: int) -> list[Optional[float]]:
    """Values for today-first ... today-last (first <= last, both days back from today)."""
    return [values.get(today - timedelta(days=d)) for d in range(first, last + 1)]


def _window(kind: str, xs: list[Optional[float]]) -> Optional[float]:
    if kind == "flow":
        return None if any(x is None for x in xs) else float(sum(xs))
    got = [x for x in xs if x is not None]
    return statistics.mean(got) if len(got) >= max(2, math.ceil(len(xs) / 2)) else None


def _trend(rule, kind: str, values: Values, today: date) -> Optional[Finding]:
    n = rule.lookback_days
    last, before = _window(kind, _days(values, today, 1, n)), _window(kind, _days(values, today, n + 1, 2 * n))
    if last is None or not before:
        return None
    change = (last - before) / before
    cutoff = TREND_CUTOFF[rule.sensitivity]
    if (rule.pattern == "declining" and change <= -cutoff) or (rule.pattern == "increasing" and change >= cutoff):
        return Finding(rule.pattern, {"last": last, "before": before, "change": change, "days": n})
    return None


def _anomaly_weeks(rule) -> int:
    return max(ANOMALY_WEEKS, math.ceil(rule.lookback_days / 7))


def _anomaly(rule, kind: str, values: Values, today: date) -> Optional[Finding]:
    now_value = values.get(today)
    if now_value is None:
        return None
    if kind == "flow":
        weeks = _anomaly_weeks(rule)
        past = [values.get(today - timedelta(days=7 * k)) for k in range(1, weeks + 1)]
        if len([p for p in past if p]) < ANOMALY_MIN_POINTS:
            return None
        past = [p or 0.0 for p in past]
    else:
        past = [p for p in _days(values, today, 1, max(rule.lookback_days, LEVEL_ANOMALY_DAYS)) if p is not None]
        if len(past) < ANOMALY_MIN_POINTS:
            return None
    mean, sd = statistics.mean(past), statistics.pstdev(past)
    if sd and abs(now_value - mean) > ANOMALY_SIGMAS[rule.sensitivity] * sd:
        return Finding("anomaly", {"today": now_value, "usual": mean, "points": len(past),
                                   "weeks": len(past) if kind == "flow" else None})
    return None


def _cv(xs: list[Optional[float]]) -> Optional[float]:
    got = [x for x in xs if x is not None]
    if len(got) < 3:
        return None
    mean = statistics.mean(got)
    return statistics.pstdev(got) / mean if mean > 0 else None


def _volatile(rule, values: Values, today: date) -> Optional[Finding]:
    n = rule.lookback_days
    last_days = _days(values, today, 1, n)
    last, before = _cv(last_days), _cv(_days(values, today, n + 1, 2 * n))
    if last is None or before is None or last < VOLATILE_MIN_CV:
        return None
    if before == 0 or last / before >= VOLATILE_RATIO[rule.sensitivity]:
        got = [x for x in last_days if x is not None]
        return Finding("volatile", {"cv": last, "cv_before": before, "low": min(got), "high": max(got), "days": n})
    return None
