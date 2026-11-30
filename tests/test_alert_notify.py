"""Alert delivery + STOP handling. WhatsApp sending is replaced by a fake that records messages."""
import uuid

import pytest

from tests.conftest import KIRANA_OWNER, KIRANA_STAFF_INV, MEGA_INV_MANAGER, MEGA_INV_STAFF
from workflows.alerts.notify import STOP_HINT, fire_alert, is_stop, stop_latest


@pytest.mark.parametrize("text", ["STOP", "stop", "Stop", "  stop  ", "Stop.", "STOP!",
                                  "Stop it.", "Stop this alert please.", "Stop these messages."])  # voice notes
def test_is_stop_accepts_variants(text):
    assert is_stop(text)


@pytest.mark.parametrize("text", ["stop the rice alert", "don't stop", "stopp", "", "hi",
                                  "stop sending sales reports at 6", "stop it and remind me tomorrow"])
def test_is_stop_rejects_other_text(text):
    assert not is_stop(text)


# --------------------------------------------------------------------------- #
# Integration: real Postgres/Redis with the dev seed
# --------------------------------------------------------------------------- #
class FakeSender:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def __call__(self, to: str, text: str) -> bool:
        self.sent.append((to, text))
        return True

    def phones(self) -> set[str]:
        return {to for to, _ in self.sent}


def _make_alert(created_by: str, business_id: str, scope: str, department_id=None, text="test alert") -> str:
    from db import get_conn

    alert_id = f"test-{uuid.uuid4()}"
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope, department_id,
                                   rule, source_text)
               VALUES (%s, %s, %s, 'threshold', 'inventory', %s, %s,
                       '{"alert_type":"threshold","metric":"stock","entity":"rice","operator":"lt","value":20}',
                       %s)""",
            (alert_id, business_id, created_by, scope, department_id, text),
        )
    return alert_id


def _is_active(alert_id: str) -> bool:
    from db import get_conn

    with get_conn() as conn:
        return conn.execute("SELECT is_active FROM alerts WHERE alert_id = %s", (alert_id,)).fetchone()["is_active"]


@pytest.mark.integration
def test_personal_alert_fires_with_stop_hint_and_stop_removes_it(seeded_db):
    alert_id = _make_alert("u_sunil", "biz_sharma", "personal", text="rice below 20 kg")
    send = FakeSender()

    assert fire_alert(alert_id, "Rice stock is 15 kg", send=send) == 1
    assert send.sent[0][0] == KIRANA_STAFF_INV
    assert STOP_HINT in send.sent[0][1]

    reply = stop_latest(KIRANA_STAFF_INV)
    assert "removed" in reply
    assert not _is_active(alert_id)
    assert fire_alert(alert_id, "Rice stock is 10 kg", send=send) == 0  # nobody gets it any more
    assert "already stopped" in stop_latest(KIRANA_STAFF_INV)


@pytest.mark.integration
def test_stop_on_shared_alert_only_unsubscribes_that_person(seeded_db):
    alert_id = _make_alert("u_arjun", "biz_megamart", "department", department_id="dep_mega_inv")
    send = FakeSender()
    fire_alert(alert_id, "Maggi stock low", send=send)
    assert {MEGA_INV_MANAGER, MEGA_INV_STAFF} <= send.phones()

    assert "unsubscribed" in stop_latest(MEGA_INV_STAFF)
    assert _is_active(alert_id)

    send2 = FakeSender()
    fire_alert(alert_id, "Maggi stock still low", send=send2)
    assert MEGA_INV_STAFF not in send2.phones()
    assert MEGA_INV_MANAGER in send2.phones()


@pytest.mark.integration
def test_creator_stop_on_shared_alert_removes_it_for_everyone(seeded_db):
    alert_id = _make_alert("u_arjun", "biz_megamart", "department", department_id="dep_mega_inv")
    fire_alert(alert_id, "Maggi stock low", send=FakeSender())

    assert "removed" in stop_latest(MEGA_INV_MANAGER)
    assert not _is_active(alert_id)


@pytest.mark.integration
def test_stop_targets_most_recent_alert(seeded_db):
    older = _make_alert("u_ramesh", "biz_sharma", "personal", text="older")
    newer = _make_alert("u_ramesh", "biz_sharma", "personal", text="newer")
    send = FakeSender()
    fire_alert(older, "older fired", send=send)
    fire_alert(newer, "newer fired", send=send)

    assert '"newer"' in stop_latest(KIRANA_OWNER)
    assert _is_active(older) and not _is_active(newer)


@pytest.mark.integration
def test_stop_with_no_deliveries(seeded_db):
    assert "don't have any alerts" in stop_latest("919800000014")
    assert "don't have any alerts" in stop_latest("919999999999")  # unregistered
