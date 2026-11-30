"""Team member commands. The LLM extractor is replaced by a stub that returns a given MemberCommand;
see test_team_extractor_llm.py for real Sarvam LLM calls."""
import uuid

import pytest

import workflows.team.members as members
import workflows.team.state as state
from db import get_conn
from rbac import Permission, authorize, get_principal, invalidate_user
from tests.conftest import MEGA_FIN_MANAGER, MEGA_INV_MANAGER, MEGA_INV_STAFF, MEGA_OWNER
from workflows.team import handle_command
from workflows.team.members import Change, is_no, is_yes, looks_like_team_command, phones_in
from workflows.team.models import MemberCommand

NAMES = ["Priya Kulkarni", "Arjun", "Ravi", "Meena", "Kiran"]  # Pune Megamart
DEPARTMENTS = ["Accounts", "Warehouse"]


@pytest.mark.parametrize(
    "text",
    [
        "add Ravi K 98000 00201 to Warehouse as staff",
        "Selvi 9198000-00202 ah Stock la add pannu",
        "add Selvi to Accounts",                         # no number yet: noticed, then asked for it
        "make Meena manager of Accounts",
        "remove Ravi",
        "Ravi-a remove pannu",
        "Meena va Accounts manager ah podu",
    ],
)
def test_team_messages_are_noticed(text):
    assert looks_like_team_command(text, NAMES, DEPARTMENTS)


@pytest.mark.parametrize(
    "text",
    [
        "add 50 kg rice to stock",                       # inventory: no number, no department of this shop
        "remind me at 6 pm to call the supplier",
        "remove the rice alert",                         # no team member named
        "how much did Sunil sell today?",                # not a member here, no team words
    ],
)
def test_other_messages_are_left_alone(text):
    assert not looks_like_team_command(text, NAMES, DEPARTMENTS)


def test_phones_in_text():
    assert phones_in("add Ravi +91 98000 00201 and 98000-00202, call 1800 123") == ["919800000201", "919800000202"]


@pytest.mark.parametrize("text", ["YES", "yes.", " Ok ", "aama", "sari", "haan",
                                  # voice notes, as Sarvam transcribes (and translates) them
                                  "Yes, save it.", "Yes please.", "Okay, go ahead.", "Yes, put it.", "Yes, correct.",
                                  "yes yes", "Sure, thank you."])
def test_yes(text):
    assert is_yes(text) and not is_no(text)


@pytest.mark.parametrize("text", ["no", "Cancel", "venda", "illa",
                                  "No, don't save it.", "No thanks.", "Don't save it.", "Cancel it please."])
def test_no(text):
    assert is_no(text) and not is_yes(text)


@pytest.mark.parametrize("text", ["ok how much rice is left?", "yes and also add 2 kg sugar", "Yes, but make it 200.",
                                  "no stock of rice?", "okay remind me at 6 pm", "", "hmm"])
def test_a_new_message_is_not_an_answer(text):
    # a sale or change waiting for YES must not be saved (or cancelled) by a message that only starts like one
    assert not is_yes(text) and not is_no(text)


def test_change_wording():
    c = Change("add", "b", "Pune Megamart", "d", "Warehouse", "inventory", "919800000201", "Ravi K", "staff",
               Permission.MEMBERS_MANAGE.value)
    assert c.describe() == "add Ravi K (+91 98000 00201) to Warehouse as staff"
    c.action, c.role = "set_role", "dept_manager"
    assert c.describe(past=True) == "made Ravi K (+91 98000 00201) manager of Warehouse"


# --------------------------------------------------------------------------- #
# Integration: real Postgres/Redis with the dev seed; the extractor is stubbed
# --------------------------------------------------------------------------- #
NEW, NEW2 = "919800000201", "919800000202"  # fake numbers, deleted after each test


class Bot:
    def __init__(self, monkeypatch):
        self.sent: list[tuple[str, str]] = []
        self.monkeypatch = monkeypatch

    def say(self, sender, text, **command):
        """Send `text` as `sender`; `command` is what the stubbed LLM reads from it."""
        cmd = MemberCommand(is_team_command=True, **command) if command else MemberCommand(is_team_command=False)
        self.monkeypatch.setattr(members, "extract_member_command", lambda text, departments: cmd)
        return handle_command(text, get_principal(sender), send=lambda to, t: self.sent.append((to, t)) or True)


@pytest.fixture
def bot(seeded_db, monkeypatch):
    monkeypatch.setattr(state, "KEY_PREFIX", f"test:{uuid.uuid4().hex[:8]}:")
    yield Bot(monkeypatch)
    with get_conn() as conn:
        conn.execute("DELETE FROM users WHERE phone = ANY(%s)", ([NEW, NEW2],))  # memberships cascade
    for phone in (NEW, NEW2):
        invalidate_user(phone)


def membership(phone):
    with get_conn() as conn:
        return conn.execute(
            """SELECT m.business_id, m.department_id, m.role, m.is_active FROM memberships m
               JOIN users u USING (user_id) WHERE u.phone = %s ORDER BY m.department_id""", (phone,)).fetchall()


def audit_rows(actor, permission):
    with get_conn() as conn:
        return conn.execute(
            "SELECT allowed, reason FROM audit_log WHERE phone = %s AND permission = %s ORDER BY audit_id",
            (actor, permission)).fetchall()


ADD_RAVI = dict(action="add", name="Ravi K", phone="98000 00201", department="Warehouse", role="staff")


@pytest.mark.integration
def test_owner_adds_staff_after_yes(bot):
    reply = bot.say(MEGA_OWNER, "add Ravi K 98000 00201 to Warehouse as staff", **ADD_RAVI)
    assert reply == "Add Ravi K (+91 98000 00201) to Warehouse as staff? Reply YES to confirm."
    assert membership(NEW) == []                                   # nothing written before YES
    assert bot.say(MEGA_OWNER, "YES") == "Done: added Ravi K (+91 98000 00201) to Warehouse as staff."
    assert [tuple(r.values()) for r in membership(NEW)] == [("biz_megamart", "dep_mega_inv", "staff", True)]
    assert bot.sent[0][0] == NEW and "Priya Kulkarni added you to Pune Megamart (Warehouse)" in bot.sent[0][1]
    assert authorize(NEW, Permission.INVENTORY_WRITE).allowed       # the new person can work straight away
    rows = audit_rows(MEGA_OWNER, "members.manage")
    assert [r["allowed"] for r in rows[-3:]] == [True, True, True]  # proposed, confirmed, change itself
    assert rows[-1]["reason"].startswith("added Ravi K")


@pytest.mark.integration
def test_manager_adds_staff_to_their_own_department(bot):
    bot.say(MEGA_INV_MANAGER, "add Ravi K 98000 00201 to Warehouse as staff", **ADD_RAVI)
    assert bot.say(MEGA_INV_MANAGER, "yes").startswith("Done: added")


@pytest.mark.integration
def test_manager_cant_add_to_another_department(bot):
    reply = bot.say(MEGA_INV_MANAGER, "add Ravi K 98000 00201 to Accounts", **{**ADD_RAVI, "department": "Accounts"})
    assert reply == "You don't work in finance, so you can't manage staff."
    assert bot.say(MEGA_INV_MANAGER, "YES") is None                 # nothing was pending
    assert membership(NEW) == []
    assert audit_rows(MEGA_INV_MANAGER, "members.manage")[-1]["allowed"] is False


@pytest.mark.integration
def test_manager_cant_make_a_manager(bot):
    reply = bot.say(MEGA_FIN_MANAGER, "add Ravi K 98000 00201 to Accounts as manager",
                    **{**ADD_RAVI, "department": "Accounts", "role": "dept_manager"})
    assert reply == "Only the owner can add, remove or change managers."
    assert audit_rows(MEGA_FIN_MANAGER, "members.manage_managers")[-1]["allowed"] is False


@pytest.mark.integration
def test_staff_cant_manage_the_team(bot):
    assert bot.say(MEGA_INV_STAFF, "add Ravi K 98000 00201 to Warehouse", **ADD_RAVI) == \
        "Only managers and owners can manage staff."
    assert bot.say(MEGA_INV_STAFF, "list my team") == "Only managers and owners can manage staff."
    assert audit_rows(MEGA_INV_STAFF, "members.manage")[-1]["allowed"] is False


@pytest.mark.integration
def test_no_cancels_and_another_message_drops_the_change(bot):
    bot.say(MEGA_OWNER, "add Ravi K 98000 00201 to Warehouse", **ADD_RAVI)
    assert bot.say(MEGA_OWNER, "no") == "OK, cancelled. Nothing was changed."
    bot.say(MEGA_OWNER, "add Ravi K 98000 00201 to Warehouse", **ADD_RAVI)
    assert bot.say(MEGA_OWNER, "what's the weather?") is None       # moved on: not a team command
    assert bot.say(MEGA_OWNER, "YES") is None                       # the old change is gone
    assert membership(NEW) == []


@pytest.mark.integration
def test_remove_takes_access_away(bot):
    bot.say(MEGA_OWNER, "add Ravi K 98000 00201 to Warehouse", **ADD_RAVI)
    bot.say(MEGA_OWNER, "YES")
    assert bot.say(MEGA_OWNER, "remove Ravi K", action="remove", name="Ravi K") == \
        "Remove Ravi K (+91 98000 00201) from Warehouse? Reply YES to confirm."
    assert bot.say(MEGA_OWNER, "YES") == "Done: removed Ravi K (+91 98000 00201) from Warehouse."
    assert membership(NEW)[0]["is_active"] is False
    assert not authorize(NEW, Permission.INVENTORY_VIEW).allowed


@pytest.mark.integration
def test_owner_makes_staff_a_manager(bot):
    bot.say(MEGA_OWNER, "add Selvi 98000 00202 to Accounts", action="add", name="Selvi", phone="98000 00202",
            department="Accounts")
    bot.say(MEGA_OWNER, "YES")
    assert bot.say(MEGA_OWNER, "make Selvi manager of Accounts", action="set_role", name="Selvi",
                   department="Accounts", role="dept_manager") == \
        "Make Selvi (+91 98000 00202) manager of Accounts? Reply YES to confirm."
    bot.say(MEGA_OWNER, "YES")
    assert membership(NEW2)[0]["role"] == "dept_manager"


@pytest.mark.integration
def test_list_my_team(bot):
    owner_view = bot.say(MEGA_OWNER, "list my team")
    assert owner_view.splitlines()[:2] == ["Your team at Pune Megamart:", "Owner: Priya Kulkarni"]
    assert "Warehouse: Arjun (manager), Ravi" in owner_view and "Deepak" not in owner_view  # expired helper
    manager_view = bot.say(MEGA_INV_MANAGER, "who works here? list my team")
    assert "Warehouse: Arjun (manager), Ravi" in manager_view and "Accounts" not in manager_view
    assert "9198" not in owner_view                                 # names and roles only, no numbers


@pytest.mark.integration
@pytest.mark.parametrize(
    "text, command, reply_start",
    [
        # the model "read" a number that isn't in the message: never used
        ("add Ravi K to Warehouse", {**ADD_RAVI, "phone": "98000 00299"}, "What's their WhatsApp number?"),
        ("add Ravi K 98000 00201", {**ADD_RAVI, "department": None}, "Which department: Accounts or Warehouse?"),
        ("add Ravi K 98000 00201 to Warehouse", {**ADD_RAVI, "name": "Suresh"}, "What's their name?"),
        ("remove Priya", {"action": "remove", "name": "Priya"}, "Priya Kulkarni is an owner."),
        ("remove Arjun", {"action": "remove", "name": "Arjun"}, "Remove Arjun"),     # owner may remove a manager
        ("remove Ravi Kumar 98000 00299", {"action": "remove", "phone": "98000 00299"}, "I couldn't find +91 98000 00299"),
    ],
)
def test_checks_before_anything_is_proposed(bot, text, command, reply_start):
    assert bot.say(MEGA_OWNER, text, **command).startswith(reply_start)


@pytest.mark.integration
def test_cant_remove_yourself(bot):
    assert bot.say(MEGA_INV_MANAGER, "remove Arjun", action="remove", name="Arjun") == \
        "You can't change or remove yourself."


@pytest.mark.integration
def test_not_a_team_command_goes_on_to_the_classifier(bot):
    assert bot.say(MEGA_OWNER, "make a staff meeting reminder for 5 pm") is None   # the LLM said no
    # "remove" + a name nobody in the team has isn't noticed at all (keeps "remove the rice alert" away
    # from the team LLM); it goes to the classifier like any other message.
    assert bot.say(MEGA_OWNER, "remove Gopal", action="remove", name="Gopal") is None
