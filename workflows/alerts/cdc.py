"""Kafka consumer: Debezium change events -> alert evaluation -> WhatsApp.

    Postgres --(publication dbz_alerts: only tables active alerts need)--> Debezium Server
             --> Kafka topic mb.public.<table> --> this consumer --> threshold.on_change / stock built-ins
             --> workflows.alerts.notify.fire_alert --> WhatsApp

    python -m workflows.alerts.cdc            # run forever (also runs the daily reminders, see reminders.py)

It subscribes to the topic pattern ^mb\\.public\\..* , so when a new alert makes the trigger add a table to
the publication, Debezium creates that table's topic on its first change and this consumer joins it within
KAFKA_METADATA_REFRESH_MS (from the earliest offset, so the first event is not missed).

Delivery guarantees:
  * At-least-once. The offset is committed only after an event was handled. If handling fails, the consumer
    seeks back and retries the same event (backoff up to 30 s): a database/network outage delays alerts, it
    does not lose them. A non-transient error (a bug, a malformed row) is retried MAX_ATTEMPTS times, then
    logged and skipped so one bad event can't block the partition forever.
  * Stale events. A new consumer group starts at the oldest retained event. Threshold alerts are still
    evaluated (they compare the CURRENT value and alert_state makes them fire once), but the built-in stock
    warnings - whose text comes from the event's own numbers - are skipped when the change is older than
    MAX_EVENT_AGE_S, so a replay doesn't resend old "OUT OF STOCK" messages.
  * Heartbeats. Debezium writes public.debezium_heartbeat every few seconds so the replication slot keeps
    advancing while watched tables are quiet; those events are ignored here.

Env:
    KAFKA_BOOTSTRAP           default localhost:29092 (the compose file's host listener)
    KAFKA_GROUP               default alerts-evaluator
    KAFKA_TOPIC_PATTERN       default ^mb\\.public\\..*
    KAFKA_METADATA_REFRESH_MS default 10000
    ALERT_MAX_EVENT_AGE_S     default 1800 (30 min)
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "localhost:29092")
GROUP = os.environ.get("KAFKA_GROUP", "alerts-evaluator")
PATTERN = os.environ.get("KAFKA_TOPIC_PATTERN", r"^mb\.public\..*")
REFRESH_MS = int(os.environ.get("KAFKA_METADATA_REFRESH_MS", "10000"))
MAX_EVENT_AGE_S = int(os.environ.get("ALERT_MAX_EVENT_AGE_S", "1800"))
MAX_ATTEMPTS = 5                 # for non-transient errors; transient ones retry until they succeed
IGNORED_TABLES = {"debezium_heartbeat"}


@dataclass(frozen=True)
class Event:
    table: str
    before: Optional[dict]
    after: Optional[dict]
    ts_ms: Optional[int] = None  # commit time in Postgres (source.ts_ms)

    def age_s(self, now: Optional[float] = None) -> Optional[float]:
        return None if self.ts_ms is None else (now or time.time()) - self.ts_ms / 1000


def parse_event(topic: str, raw: Optional[bytes]) -> Optional[Event]:
    """Debezium JSON value -> Event. None for tombstones / non-change messages."""
    if not raw:
        return None                                  # tombstone after a delete
    try:
        ev = json.loads(raw)
    except ValueError:
        return None
    ev = ev.get("payload", ev) if isinstance(ev, dict) else None
    if not isinstance(ev, dict) or ("before" not in ev and "after" not in ev):
        return None
    src = ev.get("source") or {}
    table = src.get("table") or topic.rsplit(".", 1)[-1]
    ts = src.get("ts_ms") or ev.get("ts_ms")
    return Event(table, ev.get("before"), ev.get("after"), int(ts) if ts else None)


def handle(ev: Event) -> list[dict]:
    """Route one change. Raises on failure (the caller retries)."""
    if ev.table in IGNORED_TABLES:
        return []
    from workflows.alerts.threshold import on_change
    age = ev.age_s()
    if age is not None and age > MAX_EVENT_AGE_S:
        # replay / long backlog: no built-in warnings (their text is the old numbers), and thresholds are judged
        # by the current value, so nothing from the past is re-sent
        return on_change(ev.table, ev.before, ev.after, use_event_value=False)
    if ev.table == "inventory":
        from workflows.inventory.stock_alerts import EVALUATOR
        return EVALUATOR.handle(ev.before, ev.after)          # built-ins + threshold
    return on_change(ev.table, ev.before, ev.after)


def is_transient(e: BaseException) -> bool:
    """Database / network trouble that will likely pass: retry forever instead of skipping the event."""
    try:
        import psycopg
        if isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError)):
            return True
    except ImportError:
        pass
    try:
        import redis
        if isinstance(e, redis.ConnectionError):
            return True
    except ImportError:
        pass
    return isinstance(e, (ConnectionError, TimeoutError, OSError))


def run(once: bool = False, timeout: float = 1.0) -> None:
    from confluent_kafka import Consumer, KafkaError, TopicPartition

    for stream in (sys.stdout, sys.stderr):           # Windows console is cp1252: '₹' must not kill the loop
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    c = Consumer({
        "bootstrap.servers": BOOTSTRAP,
        "group.id": GROUP,
        "auto.offset.reset": "earliest",             # a topic created after we subscribed: read it from the start
        "enable.auto.commit": False,
        "topic.metadata.refresh.interval.ms": REFRESH_MS,
    })
    c.subscribe([PATTERN])
    print(f"alerts cdc: {BOOTSTRAP} topics {PATTERN} group {GROUP}", flush=True)
    attempts: dict[tuple, int] = {}
    try:
        while True:
            msg = c.poll(timeout)
            if msg is None:
                if once:
                    return
                continue
            if msg.error():
                if msg.error().code() not in (KafkaError._PARTITION_EOF, KafkaError.UNKNOWN_TOPIC_OR_PART):
                    print(f"[alerts cdc] kafka error: {msg.error()}", flush=True)
                continue
            where = (msg.topic(), msg.partition(), msg.offset())
            ev = parse_event(msg.topic(), msg.value())
            if ev:
                try:
                    for out in handle(ev):
                        print(f"[alert] {out}", flush=True)
                except Exception as e:
                    n = attempts[where] = attempts.get(where, 0) + 1
                    if is_transient(e) or n < MAX_ATTEMPTS:
                        wait = min(30, 2 ** min(n, 5))
                        print(f"[alerts cdc] {where} failed (attempt {n}, retry in {wait}s): {e!r}", flush=True)
                        c.seek(TopicPartition(*where))   # read this event again; nothing is committed
                        time.sleep(wait)
                        continue
                    print(f"[alerts cdc] {where} skipped after {n} attempts: {e!r}", flush=True)
            attempts.pop(where, None)
            c.commit(message=msg, asynchronous=False)
    finally:
        c.close()


if __name__ == "__main__":
    from workflows.alerts import reminders
    reminders.start_background()                      # daily "still below" reminders in the same process
    while True:
        try:
            run()
        except KeyboardInterrupt:
            break
        except Exception as e:                        # e.g. broker restarting
            print("alerts cdc error:", e, flush=True)
            time.sleep(3)
