"""Live: the team extractor on real Groq calls (about 8 calls, so it's slow under Groq's token limit)."""
import pytest

from rbac import normalize_phone
from workflows.team.extractor import extract_member_command

pytestmark = [pytest.mark.llm, pytest.mark.usefixtures("groq_key")]

DEPARTMENTS = ["Accounts", "Warehouse"]


@pytest.mark.parametrize(
    "text, action, name, phone, department, role",
    [
        ("add Ravi K 98000 00201 to Warehouse as staff", "add", "Ravi", "919800000201", "Warehouse", "staff"),
        ("Selvi 98000 00202 ah Accounts la add pannu", "add", "Selvi", "919800000202", "Accounts", None),
        ("make Meena manager of Accounts", "set_role", "Meena", None, "Accounts", "dept_manager"),
        ("remove Ravi", "remove", "Ravi", None, None, None),
        ("Kiran-a team la irundhu remove pannu", "remove", "Kiran", None, None, None),
    ],
)
def test_reads_team_messages(text, action, name, phone, department, role):
    cmd = extract_member_command(text, DEPARTMENTS)
    assert cmd.is_team_command and cmd.action == action
    assert cmd.name and name.lower() in cmd.name.lower()
    assert (normalize_phone(cmd.phone) if cmd.phone else None) == phone
    assert cmd.department == department
    if role:  # when the role isn't said, the model may leave it out or say staff
        assert cmd.role == role


def test_missing_number_is_not_invented():
    cmd = extract_member_command("add Selvi to Accounts", DEPARTMENTS)
    assert cmd.action == "add" and cmd.phone is None


@pytest.mark.parametrize("text", ["add 50 kg rice to warehouse stock", "make a staff meeting reminder for 5 pm"])
def test_not_team_commands(text):
    assert not extract_member_command(text, DEPARTMENTS).is_team_command
