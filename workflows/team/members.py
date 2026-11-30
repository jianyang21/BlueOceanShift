"""
Add, remove and list team members over WhatsApp (bug 10).

    propose(text, principal)                  -> reply | None   a team message: check it, then ask "Reply YES"
    confirm(text, principal, pending, send)   -> reply | None   the next message after that question
    list_team(principal, business_id)         -> reply           "list my team"

Messages: "add Ravi 98000 00201 to Stock as staff", "make Meena manager of Accounts", "remove Ravi",
"list my team"; Tanglish works too ("Ravi-a remove pannu").

Who may do what is decided by rbac.authorize, which writes every decision to audit_log:
    MEMBERS_MANAGE   staff changes and listing: owners, and managers for their own department
    MANAGERS_MANAGE  anything that creates, removes or changes a manager: owners only
Owners themselves are never added, removed or changed here (that stays in db/seed.py).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Callable, Optional

from db import get_conn
from rbac import Decision, Domain, Permission, Principal, Role, authorize, invalidate_user, normalize_phone
from workflows.team import state
from workflows.team.extractor import extract_member_command
from workflows.team.models import MemberCommand

LIST_RE = re.compile(r"\b(my team|list (my )?(team|staff|members)|team list|who (all )?works)\b")
ADD_RE = re.compile(r"\badd\b")
MAKE_RE = re.compile(r"\b(make|promote|demote)\b")
REMOVE_RE = re.compile(r"\b(remove|delete|fire)\b")
ROLE_WORD_RE = re.compile(r"\b(manager|staff)\b")
PHONE_RE = re.compile(r"\+?\d[\d\s-]{8,14}\d")

YES_WORDS = {"yes", "y", "yeah", "yep", "ok", "okay", "confirm", "sure", "aama", "aamaa", "sari", "seri", "haan", "ha"}
NO_WORDS = {"no", "n", "nope", "cancel", "venda", "vendam", "illa", "illai", "nahi", "nahin"}
# Words a spoken (or typed) answer may add after its YES / NO: voice notes come back as "Yes, save it." or
# "Yes, put it." ("aama, podu" translated). Anything else means it is a new message, not an answer.
CONFIRM_FILLER = {"please", "pls", "save", "it", "that", "this", "go", "ahead", "do", "done", "put", "add", "record",
                  "confirm", "confirmed", "correct", "right", "fine", "good", "thanks", "thank", "you", "sir", "podu",
                  "pannu", "yes", "ok", "okay", "sure"}
CANCEL_FILLER = {"please", "pls", "dont", "don", "t", "do", "not", "save", "it", "that", "this", "cancel", "leave",
                 "skip", "thanks", "thank", "you", "sir", "wrong", "no", "venda", "vendam"}
ROLE_TEXT = {"dept_manager": "manager", "staff": "staff"}
EXAMPLE = 'e.g. "add Ravi 98000 00201 to Stock as staff"'


# --------------------------------------------------------------------------- #
# Small text helpers (no LLM)
# --------------------------------------------------------------------------- #
def phones_in(text: str) -> list[str]:
    """Indian WhatsApp numbers written in the text, normalised: '+91 98000 00201' -> '919800000201'."""
    found = (normalize_phone(raw) for raw in PHONE_RE.findall(text))
    return [p for p in found if len(p) == 12 and p.startswith("91")]


def format_phone(phone: str) -> str:
    return f"+{phone[:2]} {phone[2:7]} {phone[7:]}" if len(phone) == 12 else f"+{phone}"


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def _first_name(name: str) -> str:
    return name.lower().split()[0] if name.split() else ""


def looks_like_team_command(text: str, member_names: list[str], department_names: list[str] = ()) -> bool:
    """Cheap check before calling the LLM: "add" + a number or a department name, "make ... manager/staff",
    or a team member's name together with remove/manager/staff. The LLM then decides for sure
    (e.g. "add 50 kg rice to stock" in a shop with a Stock department: noticed here, rejected by the LLM)."""
    t = text.lower()
    if ADD_RE.search(t) and (phones_in(text) or any(d.lower() in t for d in department_names)):
        return True
    if MAKE_RE.search(t) and ROLE_WORD_RE.search(t):
        return True
    named = any(_first_name(n) in _words(t) for n in member_names if n.strip())
    return named and bool(REMOVE_RE.search(t) or ROLE_WORD_RE.search(t))


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())


def _answers(text: str, words: set[str], filler: set[str]) -> bool:
    """"yes" / "Yes, save it." / "aama": starts with one of `words`, and the rest is only filler."""
    w = _words(text)
    return bool(w) and w[0] in words and all(x in filler for x in w[1:])


def is_yes(text: str) -> bool:
    return _answers(text, YES_WORDS, CONFIRM_FILLER)


def is_no(text: str) -> bool:
    return _answers(text, NO_WORDS | {"don", "dont"}, CANCEL_FILLER)   # "Don't save it."


# --------------------------------------------------------------------------- #
# A checked change, waiting for YES (stored as JSON in Redis)
# --------------------------------------------------------------------------- #
@dataclass
class Change:
    action: str           # "add" | "remove" | "set_role"
    business_id: str
    business_name: str
    department_id: str
    department_name: str
    domain: str
    phone: str            # the person being changed
    name: str
    role: str             # the role they end up with (for "remove": the role they had)
    permission: str

    def describe(self, past: bool = False) -> str:
        who = f"{self.name} ({format_phone(self.phone)})"
        if self.action == "add":
            return f"{'added' if past else 'add'} {who} to {self.department_name} as {ROLE_TEXT[self.role]}"
        if self.action == "remove":
            return f"{'removed' if past else 'remove'} {who} from {self.department_name}"
        where = "manager of" if self.role == "dept_manager" else "staff in"
        return f"{'made' if past else 'make'} {who} {where} {self.department_name}"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


# --------------------------------------------------------------------------- #
# Database (fixed queries)
# --------------------------------------------------------------------------- #
_MEMBERS_SQL = """
SELECT u.user_id, u.phone, u.name, m.role, m.department_id, d.name AS department_name, d.domain
FROM memberships m
JOIN users u ON u.user_id = m.user_id
LEFT JOIN departments d ON d.department_id = m.department_id
WHERE m.business_id = %s AND m.is_active AND u.is_active AND (m.valid_until IS NULL OR m.valid_until > NOW())
ORDER BY d.name NULLS FIRST, m.role, u.name
"""


def _members(business_id: str) -> list[dict]:
    with get_conn() as conn:
        return list(conn.execute(_MEMBERS_SQL, (business_id,)).fetchall())


def _departments(business_id: str) -> list[dict]:
    with get_conn() as conn:
        return list(conn.execute(
            "SELECT department_id, name, domain FROM departments WHERE business_id = %s ORDER BY name",
            (business_id,)).fetchall())


def _user_by_phone(phone: str) -> Optional[dict]:
    with get_conn() as conn:
        return conn.execute("SELECT user_id, name FROM users WHERE phone = %s", (phone,)).fetchone()


def _apply(change: Change, principal: Principal) -> None:
    """Make the change and record it in audit_log, in one transaction."""
    with get_conn() as conn:
        if change.action == "remove":
            conn.execute(
                """UPDATE memberships SET is_active = FALSE
                   WHERE business_id = %s AND department_id = %s
                     AND user_id = (SELECT user_id FROM users WHERE phone = %s)""",
                (change.business_id, change.department_id, change.phone))
        else:
            user_id = conn.execute(
                """INSERT INTO users (phone, name) VALUES (%s, %s)
                   ON CONFLICT (phone) DO UPDATE SET is_active = TRUE
                   RETURNING user_id""",
                (change.phone, change.name)).fetchone()["user_id"]
            conn.execute(
                """INSERT INTO memberships (user_id, business_id, role, department_id) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (user_id, business_id, (COALESCE(department_id, '')))
                   DO UPDATE SET role = EXCLUDED.role, is_active = TRUE, valid_until = NULL""",
                (user_id, change.business_id, change.role, change.department_id))
        conn.execute(
            """INSERT INTO audit_log (phone, user_id, business_id, permission, domain, allowed, reason)
               VALUES (%s, %s, %s, %s, %s, TRUE, %s)""",
            (principal.phone, principal.user_id, change.business_id, change.permission, change.domain,
             change.describe(past=True)))


# --------------------------------------------------------------------------- #
# Checking what the LLM read against the message and the database
# --------------------------------------------------------------------------- #
def _match_department(departments: list[dict], wanted: Optional[str], text: str) -> Optional[dict]:
    """The department the message names, or None (missing, unclear, or not actually in the message)."""
    if not wanted:
        return None
    w = wanted.lower()
    found = [d for d in departments if d["name"].lower() == w] or [d for d in departments if w in d["name"].lower()]
    if len(found) != 1:
        return None
    named_in_text = found[0]["name"].lower() in text.lower() or w in text.lower()
    return found[0] if named_in_text else None


def _find_people(members: list[dict], name: Optional[str], phone: Optional[str]) -> list[dict]:
    """Membership rows of the person meant, by phone if given, else by name (exact, then first name)."""
    if phone:
        return [m for m in members if m["phone"] == phone]
    if not name:
        return []
    exact = [m for m in members if m["name"].lower() == name.lower()]
    return exact or [m for m in members if _first_name(name) in m["name"].lower().split()]


def _resolve(cmd: MemberCommand, text: str, principal: Principal, business_id: str,
             members: list[dict], departments: list[dict]) -> Change | str:
    """Turn the LLM's reading into a Change, or return the question/refusal to send instead."""
    phone = normalize_phone(cmd.phone) if cmd.phone else None
    if phone not in phones_in(text):
        phone = None  # never use a number that isn't in the message
    name = cmd.name if cmd.name and _first_name(cmd.name) in _words(text) else None
    department = _match_department(departments, cmd.department, text)
    which_department = (f"Which department: {' or '.join(d['name'] for d in departments)}? "
                        f"Please send the whole message again, {EXAMPLE}.")
    business_name = dict(principal.business_choices())[business_id]

    def change(action: str, dept: dict, person_phone: str, person_name: str, role: str, old_role: Optional[str]):
        manager_involved = "dept_manager" in (role, old_role)
        perm = Permission.MANAGERS_MANAGE if manager_involved else Permission.MEMBERS_MANAGE
        return Change(action, business_id, business_name, dept["department_id"], dept["name"], dept["domain"],
                      person_phone, person_name, role, perm.value)

    if cmd.action == "add":
        if not phone:
            return f"What's their WhatsApp number? Please send the whole message again, {EXAMPLE}."
        existing = _user_by_phone(phone)
        name = existing["name"] if existing else name
        if not name:
            return f"What's their name? Please send the whole message again, {EXAMPLE}."
        if department is None:
            return which_department
        rows = [m for m in members if m["phone"] == phone]
        role = cmd.role or "staff"
    else:  # remove / set_role: the person must already be in this business
        rows = _find_people(members, name, phone)
        if not rows:
            who = name or (format_phone(phone) if phone else None)
            return (f"I couldn't find {who} in your team." if who
                    else 'Who do you mean? Please send their name, e.g. "remove Ravi".')
        people = {m["user_id"]: m for m in rows}
        if len(people) > 1:
            options = ", ".join(f"{m['name']} (number ending {m['phone'][-4:]})" for m in people.values())
            return f"There's more than one {name}: {options}. Please send their number too."
        phone, name = rows[0]["phone"], rows[0]["name"]
        role = cmd.role

    if any(m["role"] == "owner" for m in rows):
        return f"{name} is an owner. Owners can't be added, removed or changed over WhatsApp."
    if rows and rows[0]["user_id"] == principal.user_id:
        return "You can't change or remove yourself."

    if cmd.action == "add":
        here = next((m for m in rows if m["department_id"] == department["department_id"]), None)
        if here and here["role"] == role:
            return f"{name} is already {ROLE_TEXT[role]} in {department['name']}."
        return change("add" if here is None else "set_role", department, phone, name, role,
                      here["role"] if here else None)

    if department is None:
        if len(rows) > 1:
            return f"{name} is in {' and '.join(m['department_name'] for m in rows)}. {which_department}"
        department = next(d for d in departments if d["department_id"] == rows[0]["department_id"])
    here = next((m for m in rows if m["department_id"] == department["department_id"]), None)

    if cmd.action == "remove":
        if here is None:
            return f"{name} isn't in {department['name']}."
        return change("remove", department, phone, name, here["role"], here["role"])

    if role is None:  # set_role
        return f"Should {name} be a manager or staff in {department['name']}?"
    if here and here["role"] == role:
        return f"{name} is already {ROLE_TEXT[role]} in {department['name']}."
    return change("set_role" if here else "add", department, phone, name, role, here["role"] if here else None)


def _authorize(principal: Principal, c: Change) -> Decision:
    return authorize(principal.phone, c.permission, domain=c.domain, business_id=c.business_id,
                     department_id=c.department_id)


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
def propose(text: str, principal: Principal) -> Optional[str]:
    """Reply to a team message, or None if it isn't one (the classifier then handles it)."""
    business_id = principal.acting_business_id()
    if business_id is None:
        return None  # business.py asks which business first
    if LIST_RE.search(text.lower()):
        return list_team(principal, business_id)

    members, departments = _members(business_id), _departments(business_id)
    if not looks_like_team_command(text, [m["name"] for m in members], [d["name"] for d in departments]):
        return None
    cmd = extract_member_command(text, [d["name"] for d in departments])
    if not cmd.is_team_command:
        return None
    if cmd.action is None:
        return cmd.clarification or f"What should I do? For example: {EXAMPLE}."

    result = _resolve(cmd, text, principal, business_id, members, departments)
    if isinstance(result, str):
        return result
    decision = _authorize(principal, result)  # audited, allowed or not
    if not decision:
        return decision.reason
    if not state.put("pending", principal.phone, asdict(result)):
        return "Sorry, I couldn't save that just now. Please try again in a minute."
    return f"{_sentence(result.describe())}? Reply YES to confirm."


def confirm(text: str, principal: Principal, pending: dict, send: Callable[[str, str], bool]) -> Optional[str]:
    """The message right after "Reply YES". None = it's about something else (the change is dropped)."""
    if is_no(text):
        return "OK, cancelled. Nothing was changed."
    if not is_yes(text):
        return None
    c = Change(**pending)
    decision = _authorize(principal, c)  # again: roles may have changed in the last 10 minutes
    if not decision:
        return decision.reason
    _apply(c, principal)
    invalidate_user(c.phone)
    if c.action == "add":  # the Vonage sandbox only delivers to numbers that have joined it
        send(c.phone, f"Hi {c.name}! {principal.name} added you to {c.business_name} ({c.department_name}) "
                      f'as {ROLE_TEXT[c.role]} on this WhatsApp assistant. Send "hi" to see what I can do.')
    return f"Done: {c.describe(past=True)}."


def list_team(principal: Principal, business_id: str) -> str:
    """Names and roles only (no phone numbers). Owners see everyone, managers their own departments."""
    decision = authorize(principal.phone, Permission.MEMBERS_MANAGE, domain=Domain.GENERAL, business_id=business_id)
    if not decision:
        return decision.reason
    members = _members(business_id)
    if decision.role is not Role.OWNER:
        managed = {m.department_id for m in principal.current_memberships(business_id) if m.role is Role.DEPT_MANAGER}
        members = [m for m in members if m["department_id"] in managed]

    lines = [f"Your team at {dict(principal.business_choices())[business_id]}:"]
    owners = [m["name"] for m in members if m["role"] == "owner"]
    if owners:
        lines.append("Owner: " + ", ".join(owners))
    by_department: dict[str, list[str]] = {}
    for m in members:
        if m["department_name"]:
            label = m["name"] + (" (manager)" if m["role"] == "dept_manager" else "")
            by_department.setdefault(m["department_name"], []).append(label)
    lines += [f"{dept}: {', '.join(names)}" for dept, names in sorted(by_department.items())]
    return "\n".join(lines)
