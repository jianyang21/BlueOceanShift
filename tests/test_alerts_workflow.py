"""Live: real Sarvam LLM extraction + RBAC gate + DB insert, as different seeded roles."""
import pytest

from db import get_conn
from tests.conftest import (
    KIRANA_STAFF_INV,
    MEGA_FIN_MANAGER,
    MEGA_INV_MANAGER,
    MEGA_INV_STAFF,
    MEGA_OWNER,
    UNKNOWN,
)
from workflows.alerts import process_alert

pytestmark = [pytest.mark.llm, pytest.mark.integration, pytest.mark.usefixtures("seeded_db", "llm_key")]


def _row(alert_id):
    with get_conn() as conn:
        return conn.execute("SELECT * FROM alerts WHERE alert_id = %s", (alert_id,)).fetchone()


@pytest.mark.parametrize(
    "phone, text, alert_type, domain, scope",
    [
        (MEGA_INV_MANAGER, "alert my whole team when Maggi stock goes below 20", "threshold", "inventory", "department"),
        (MEGA_INV_STAFF, "notify everyone when Maggi stock goes below 20", "threshold", "inventory", "personal"),
        (MEGA_OWNER, "send everyone the sales report every day at 10 PM", "scheduled", "finance", "business"),
        (MEGA_FIN_MANAGER, "warn me if sales are slipping", "advisory", "finance", "personal"),
        (KIRANA_STAFF_INV, "remind me to call my mother at 6pm today", "scheduled", "general", "personal"),
    ],
)
def test_created(phone, text, alert_type, domain, scope):
    r = process_alert(text, phone=phone)
    assert r.status == "created", r.message
    row = _row(r.alert_id)
    assert (row["alert_type"], row["domain"], row["scope"]) == (alert_type, domain, scope)
    assert row["rule"]["alert_type"] == alert_type


def test_threshold_rule_content():
    r = process_alert("tell me when Maggi stock goes below 20", phone=MEGA_INV_STAFF)
    rule = _row(r.alert_id)["rule"]
    assert (rule["metric"], rule["entity"], rule["operator"], rule["value"]) == ("stock", "maggi", "lt", 20)


def test_other_domain_denied_and_not_saved():
    r = process_alert("send me sales every day at 10 PM", phone=MEGA_INV_STAFF)
    assert r.status == "denied" and r.alert_id is None
    assert "finance" in r.message


def test_unknown_number_denied():
    assert process_alert("tell me when Maggi stock goes below 20", phone=UNKNOWN).status == "denied"


def test_not_an_alert():
    assert process_alert("what is my balance", phone=MEGA_OWNER).status == "not_alert"
