"""Daily history for advisory alerts, stored in daily_metrics (one row per business, metric, item, day).

    history(conn, mt, business_id, sku, first, today) -> {day: value}

This is the only code that knows where advisory history lives; detectors just get the numbers. If the table
ever outgrows Postgres, this module moves to a replica / TimescaleDB / ClickHouse and nothing else changes.

Cost: each past day of a flow metric (sales, collections) is computed from the source rows ONCE and stored.
After that, a nightly check recomputes only today and yesterday (bills can still arrive late) - one small
indexed query per watched series, however much history the detector reads. Level metrics (stock) can't be
read back in time, so snapshot_levels() stores each night's reading for every watched item.

A bill saved with an older date calls invalidate(), which drops that day so the next check recomputes it.
"""
from __future__ import annotations

import logging
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from db import get_conn
from workflows.alerts.advisory_metrics import METRICS, SeriesMetric, metric

log = logging.getLogger(__name__)

ALL = ""                 # entity key of a whole-business series
RECOMPUTE_DAYS = 2       # today and yesterday are recomputed on every read; older days are final once stored
TZ_NAME = os.getenv("ALERT_TZ", "Asia/Kolkata")


def connect():
    """Autocommit connection whose session time zone is the shop's, so timestamptz::date is the shop's day."""
    conn = get_conn(autocommit=True)
    conn.execute("SELECT set_config('TimeZone', %s, false)", (TZ_NAME,))
    return conn


def available(conn, mt: SeriesMetric) -> bool:
    """False when the metric's source table isn't in this database (e.g. no shop data loaded)."""
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{mt.source}",)).fetchone()["ok"]


def _days(first: date, last: date):
    d = first
    while d <= last:
        yield d
        d += timedelta(days=1)


def _store(conn, business_id: str, mt: SeriesMetric, sku: Optional[str], values: dict) -> None:
    if not values:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO daily_metrics (business_id, metric, entity, day, value) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (business_id, metric, entity, day)
               DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            [(business_id, mt.name, sku or ALL, d, v) for d, v in values.items()])


def _stored(conn, business_id: str, mt: SeriesMetric, sku: Optional[str], first: date, last: date) -> dict:
    rows = conn.execute(
        """SELECT day, value FROM daily_metrics
           WHERE business_id = %s AND metric = %s AND entity = %s AND day BETWEEN %s AND %s""",
        (business_id, mt.name, sku or ALL, first, last)).fetchall()
    return {r["day"]: float(r["value"]) for r in rows}


def history(conn, mt: SeriesMetric, business_id: str, sku: Optional[str], first: date, today: date) -> dict:
    """{day: value} from `first` to `today`. Days with no reading (level metrics) are absent."""
    have = _stored(conn, business_id, mt, sku, first, today)
    if mt.kind == "flow":
        fresh = today - timedelta(days=RECOMPUTE_DAYS - 1)
        missing = [d for d in _days(first, today) if d not in have or d >= fresh]
        if missing:
            got = mt.days(conn, business_id, sku, missing[0], today)   # one query for the whole gap
            new = {d: got.get(d, 0.0) for d in missing}                # no rows that day = 0
            _store(conn, business_id, mt, sku, new)
            have.update(new)
    else:
        value = mt.reading(conn, business_id, [sku]).get(sku)
        if value is not None:
            _store(conn, business_id, mt, sku, {today: value})
            have[today] = value
    return have


def watched(conn, business_id: Optional[str] = None) -> dict:
    """{(business_id, metric name): {sku or None}} for every active advisory alert (items resolved to skus)."""
    from workflows.alerts.threshold import resolve_entity

    rows = conn.execute(
        """SELECT DISTINCT business_id, lower(trim(rule->>'metric')) AS metric, lower(trim(rule->>'entity')) AS entity
           FROM alerts WHERE is_active AND alert_type = 'advisory'
             AND (%(b)s::text IS NULL OR business_id = %(b)s)""", {"b": business_id}).fetchall()
    out: dict = defaultdict(set)
    for r in rows:
        mt = metric(r["metric"])
        if mt is None:
            continue
        sku = resolve_entity(r["business_id"], r["entity"]) if r["entity"] and mt.entity != "none" else None
        if sku is None and mt.entity == "required":
            continue
        out[(r["business_id"], mt.name)].add(sku)
    return out


def snapshot_levels(conn, today: date, business_id: Optional[str] = None) -> int:
    """Store today's reading of every watched level series (stock). Idempotent; returns how many were stored.
    Run once a night so weekly-evaluated alerts still get a reading for every day."""
    levels = {mt.name: mt for mt in METRICS if mt.kind == "level"}
    stored = 0
    for (b, name), skus in watched(conn, business_id).items():
        mt = levels.get(name)
        if mt is None or not available(conn, mt):
            continue
        for sku, value in mt.reading(conn, b, sorted(s for s in skus if s)).items():
            _store(conn, b, mt, sku, {today: value})
            stored += 1
    return stored


def invalidate(business_id: str, day: date, source: str = "sales") -> None:
    """Rows for `day` changed after it was stored (e.g. a bill saved with an older date): forget that day's
    flow values from `source` so the next check recomputes them."""
    names = [mt.name for mt in METRICS if mt.kind == "flow" and mt.source == source]
    with get_conn(autocommit=True) as conn:
        conn.execute("DELETE FROM daily_metrics WHERE business_id = %s AND day = %s AND metric = ANY(%s)",
                     (business_id, day, names))
