"""The nightly advisory check: due alerts -> their series' history -> detector -> message.

    for row, text in evaluate(rows, now): ...      # rows = alerts the runner claimed (workers/alert_runner.py)

Alerts on the same series (same shop, metric and item) share one history read. Every message is a template
filled with the detector's numbers, so nothing in it is invented. One series that fails is logged and
skipped; the others still run.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Iterator, Optional

from workflows.alerts import detectors, series
from workflows.alerts.advisory_metrics import SeriesMetric, metric
from workflows.alerts.detectors import Finding
from workflows.alerts.models import AdvisoryRule

log = logging.getLogger(__name__)
_skipped_once: set[str] = set()


def _skip_once(alert_id: str, why: str) -> None:
    if alert_id not in _skipped_once:
        _skipped_once.add(alert_id)
        log.warning("advisory alert %s skipped: %s", alert_id, why)


def problem(rule: AdvisoryRule) -> Optional[str]:
    """An advisory we could never evaluate -> the question to ask instead of saving it. None when it's fine."""
    from workflows.alerts.advisory_metrics import METRICS
    mt = metric(rule.metric)
    if mt is None:
        names = ", ".join(m.name.replace("_", " ") for m in METRICS)
        return f"I can't watch trends in \"{rule.metric}\" yet. I can watch: {names}. Which one did you mean?"
    if mt.entity == "required" and not rule.entity:
        return f"Which item should I watch the {mt.noun} of?"
    return None


def evaluate(rows: list[dict], now: datetime) -> Iterator[tuple[dict, str]]:
    """Yield (alert row, message) for every alert whose pattern shows up in its numbers."""
    from workflows.alerts.threshold import resolve_entity

    today = now.date()
    groups: dict = defaultdict(list)
    for row in rows:
        try:
            rule = AdvisoryRule.model_validate(row["rule"])
        except Exception:
            _skip_once(row["alert_id"], "rule can't be read")
            continue
        mt = metric(rule.metric)
        if mt is None:
            _skip_once(row["alert_id"], f"metric {rule.metric!r} isn't one advisories can watch")
            continue
        sku = None
        if rule.entity and mt.entity != "none":
            sku = resolve_entity(row["business_id"], rule.entity)
            if sku is None:
                _skip_once(row["alert_id"], f"item {rule.entity!r} isn't in this shop's products")
                continue
        if sku is None and mt.entity == "required":
            _skip_once(row["alert_id"], f"{mt.name} needs an item")
            continue
        groups[(row["business_id"], mt.name, sku)].append((row, rule))

    with series.connect() as conn:
        for (business_id, name, sku), items in groups.items():
            mt = metric(name)
            try:
                if not series.available(conn, mt):
                    for row, _ in items:
                        _skip_once(row["alert_id"], f"no {mt.source} data in this database")
                    continue
                days = max(detectors.days_needed(rule, mt.kind) for _, rule in items)
                values = series.history(conn, mt, business_id, sku, today - timedelta(days=days), today)
                for row, rule in items:
                    found = detectors.detect(rule, mt.kind, values, today)
                    if found:
                        yield row, message(conn, mt, business_id, sku, found, now)
            except Exception:
                log.exception("advisory series %s/%s/%s failed", business_id, name, sku)


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
def _formatter(conn, mt: SeriesMetric, business_id: str, sku: Optional[str]):
    if sku:                                 # item series are quantities (qty sold, qty on hand)
        r = conn.execute("SELECT unit FROM products WHERE merchant_id = %s AND sku = %s",
                         (business_id, sku)).fetchone()
        unit = (r["unit"] or "") if r else ""
        return lambda v: f"{f'{v:,.2f}'.rstrip('0').rstrip('.')} {unit}".strip()
    if mt.fmt == "money":
        from workflows.finance.handler import rupees
        return rupees
    return lambda v: f"{v:,.0f}"


def _subject(conn, mt: SeriesMetric, business_id: str, sku: Optional[str]) -> str:
    if not sku:
        return mt.noun
    r = conn.execute("SELECT name FROM products WHERE merchant_id = %s AND sku = %s",
                     (business_id, sku)).fetchone()
    return f"{(r['name'] if r else sku)} {mt.noun}"


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def message(conn, mt: SeriesMetric, business_id: str, sku: Optional[str], f: Finding, now: datetime) -> str:
    fmt, subject = _formatter(conn, mt, business_id, sku), _subject(conn, mt, business_id, sku)
    level = mt.kind == "level"
    are = "is" if level else "are"
    n = f.numbers
    if f.pattern in ("declining", "increasing"):
        down = n["change"] < 0
        pct = f"{abs(n['change']):.0%}"
        if level:
            word = "falling" if down else "rising"
            return (f"{_cap(subject)} is {word}: it averaged {fmt(n['last'])} over the last {n['days']} days, "
                    f"{pct} {'lower' if down else 'higher'} than the {n['days']} days before ({fmt(n['before'])}).")
        word = ("slipping" if down else "rising") if mt.fmt != "count" else ("down" if down else "up")
        if mt.fmt == "money" and not sku:
            return (f"{_cap(subject)} are {word}: the last {n['days']} days brought {fmt(n['last'])}, {pct} "
                    f"{'less' if down else 'more'} than the {n['days']} days before ({fmt(n['before'])}).")
        return (f"{_cap(subject)} are {word}: {fmt(n['last'])} in the last {n['days']} days, {pct} "
                f"{'fewer' if down else 'more'} than the {n['days']} days before ({fmt(n['before'])}).")
    if f.pattern == "anomaly":
        if level:
            return (f"Unusual reading: {subject} is {fmt(n['today'])}, against a usual {fmt(n['usual'])} "
                    f"over its last {n['points']} daily readings.")
        return (f"Unusual day: {subject} so far today {are} {fmt(n['today'])}, against {fmt(n['usual'])} on a "
                f"usual {now:%A} (last {n['weeks']} weeks).")
    if f.pattern == "volatile":
        return (f"{_cap(subject)} {'has' if level else 'have'} been swinging a lot: over the last {n['days']} days "
                f"{'it' if level else 'they'} went from {fmt(n['low'])} to {fmt(n['high'])} a day "
                f"(±{n['cv']:.0%} day to day, against ±{n['cv_before']:.0%} the {n['days']} days before).")
    return f"{_cap(subject)}: {f.pattern} pattern found."
