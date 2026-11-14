"""Asking for an alert that already exists: found ("exists") or its value changed ("updated"), never a second row.
Offline: what counts as the same alert (workflows/alerts/dedupe.py). Integration: process_alert against Postgres,
with the LLM extraction faked."""
import threading

import pytest

from tests.conftest import MEGA_FIN_MANAGER, MEGA_OWNER
from workflows.alerts import AlertExtraction, process_alert
from workflows.alerts import extractor
from workflows.alerts.dedupe import dedupe_key, describe, identity
from workflows.alerts.models import AdvisoryRule, ScheduledRule, ThresholdRule

TAG = "[dedupe test] "  # source_text prefix, so cleanup only touches this file's rows


def threshold(value=987654.0, operator="gt", **kw):
    return ThresholdRule(metric="sales", operator=operator, value=value, **kw)


def advisory(**kw):
    return AdvisoryRule(metric="sales", pattern="declining", **kw)


def key(rule, scope="personal", department=None, by="u1", business="b1"):
    return dedupe_key(rule, business, scope, department, by)


# --------------------------------------------------------------------------- #
# Offline: the identity
# --------------------------------------------------------------------------- #
def test_threshold_value_isnt_part_of_the_identity():
    assert key(threshold(5000, "lt")) == key(threshold(4000, "lt")) == key(threshold(4000, "lte"))


def test_threshold_direction_item_and_metric_are():
    keys = {key(threshold(5000, "lt")), key(threshold(5000, "gt")), key(threshold(5000, "eq")),
            key(threshold(5000, "lt", entity="maggi")), key(ThresholdRule(metric="stock", operator="lt", value=5000))}
    assert len(keys) == 5


def test_advisory_tuning_isnt_part_of_the_identity_but_pattern_is():
    assert key(advisory()) == key(advisory(sensitivity="high", lookback_days=14, evaluation="weekly"))
    assert key(advisory()) != key(AdvisoryRule(metric="sales", pattern="anomaly"))


def test_scheduled_alerts_at_different_times_are_different():
    six = ScheduledRule(action="reminder", subject="call the supplier", frequency="daily", time_of_day="18:00")
    nine = ScheduledRule(action="reminder", subject="call the supplier", frequency="daily", time_of_day="09:00")
    assert key(six) != key(nine)
    assert key(six) == key(six.model_copy(update={"cron": "0 18 * * *"}))  # cron is derived, not identity


def test_who_gets_it_is_part_of_the_identity():
    rule = threshold()
    assert key(rule, by="u1") != key(rule, by="u2")                                # two people's personal alerts
    assert key(rule, "business", by="u1") == key(rule, "business", by="u2")      # one shared business alert
    assert key(rule, "department", "d1") != key(rule, "department", "d2")
    assert key(rule, "personal") != key(rule, "business")
    assert key(rule, business="b1") != key(rule, business="b2")


def test_describe():
    assert describe(threshold(5000, "lt")) == "below 5,000"
    assert describe(threshold(2.5, "gte", unit="kg")) == "at or above 2.5 kg"
    assert describe(threshold(5000, "lt", unit="INR")) == "below 5,000"
    assert describe(advisory(sensitivity="high")) == "high sensitivity, last 7 days, checked nightly"
    assert identity(threshold(5000, "lt")) == {"metric": "sales", "entity": None, "direction": "below"}


# --------------------------------------------------------------------------- #
# Integration: process_alert, LLM faked
# --------------------------------------------------------------------------- #
@pytest.fixture
def alerts_db(seeded_db, monkeypatch):
    from db import get_conn

    def clean():
        with get_conn() as conn:
            conn.execute("DELETE FROM alerts WHERE source_text LIKE %s", (TAG + "%",))

    def says(rule, audience="me", domain="finance"):
        monkeypatch.setattr(extractor, "extract_alert", lambda text: AlertExtraction(
            is_alert=True, domain=domain, audience=audience, rule=rule))

    def rows():
        with get_conn() as conn:
            return conn.execute("SELECT * FROM alerts WHERE source_text LIKE %s ORDER BY created_at",
                                (TAG + "%",)).fetchall()

    clean()
    yield says, rows
    clean()


def ask(text, phone=MEGA_FIN_MANAGER):
    return process_alert(TAG + text, phone=phone)


@pytest.mark.integration
def test_same_alert_twice_is_found_not_duplicated(alerts_db):
    says, rows = alerts_db
    says(threshold())
    first, second = ask("sales above 987654"), ask("tell me if sales cross 987654")
    assert (first.status, second.status) == ("created", "exists")
    assert second.alert_id == first.alert_id
    assert "already have this threshold alert just for you" in second.message
    assert len(rows()) == 1


@pytest.mark.integration
def test_new_value_updates_the_alert(alerts_db):
    from db import get_conn
    says, rows = alerts_db
    says(threshold(987654))
    first = ask("sales above 987654")
    with get_conn() as conn:
        conn.execute("UPDATE alerts SET last_fired_at = now() WHERE alert_id = %s", (first.alert_id,))
    says(threshold(990000, "gte"))
    second = ask("make it 990000 or more")
    assert second.status == "updated" and second.alert_id == first.alert_id
    assert second.message == ("Updated your sales alert just for you: now at or above 990,000 "
                              "(was above 987,654). No second alert was added.")
    [row] = rows()
    assert (row["rule"]["value"], row["rule"]["operator"], row["last_fired_at"]) == (990000, "gte", None)
    assert row["source_text"] == TAG + "make it 990000 or more"


@pytest.mark.integration
def test_other_direction_is_a_second_alert(alerts_db):
    says, rows = alerts_db
    says(threshold(987654, "gt"))
    ask("sales above 987654")
    says(threshold(100, "lt"))
    assert ask("sales below 100").status == "created"
    assert len(rows()) == 2


@pytest.mark.integration
def test_stopped_alert_is_created_again(alerts_db):
    from db import get_conn
    says, rows = alerts_db
    says(threshold())
    first = ask("sales above 987654")
    with get_conn() as conn:
        conn.execute("UPDATE alerts SET is_active = FALSE WHERE alert_id = %s", (first.alert_id,))
    assert ask("sales above 987654").status == "created"
    assert [r["is_active"] for r in rows()] == [False, True]


@pytest.mark.integration
def test_shared_alert_isnt_duplicated_by_someone_else_asking(alerts_db):
    says, rows = alerts_db
    says(threshold(), audience="everyone")
    first = ask("tell everyone if sales cross 987654", phone=MEGA_OWNER)
    second = ask("let everyone know when sales are above 987654", phone=MEGA_OWNER)
    assert (first.status, second.status) == ("created", "exists")
    assert len(rows()) == 1


@pytest.mark.integration
def test_two_identical_messages_at_once_save_one_alert(alerts_db):
    says, rows = alerts_db
    says(threshold())
    start, statuses = threading.Barrier(4), []

    def send():
        start.wait()
        statuses.append(ask("sales above 987654").status)

    threads = [threading.Thread(target=send) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == ["created", "exists", "exists", "exists"]
    assert len(rows()) == 1
