"""Offline: gate decision logic, using in-memory principals (no DB / Redis)."""
from datetime import datetime, timedelta, timezone

import pytest

from rbac import Audience as A
from rbac import Domain as D
from rbac import Membership, Principal, Role, Scope, normalize_phone
from rbac import Permission as P
from rbac.gate import _decide

PAST = datetime.now(timezone.utc) - timedelta(days=1)
FUTURE = datetime.now(timezone.utc) + timedelta(days=30)


def m(role, domain=None, dept=None, biz="b1", valid_until=None):
    return Membership(business_id=biz, business_name=biz.upper(), role=role, department_id=dept,
                      department_name=dept, domain=domain, valid_until=valid_until)


def person(*memberships, active=True):
    return Principal(user_id="u1", phone="919800000000", name="Test", is_active=active,
                     memberships=list(memberships))


OWNER = person(m(Role.OWNER))
INV_MANAGER = person(m(Role.DEPT_MANAGER, D.INVENTORY, "inv"))
INV_STAFF = person(m(Role.STAFF, D.INVENTORY, "inv"))
FIN_STAFF = person(m(Role.STAFF, D.FINANCE, "fin"))


def decide(principal, perm, domain=None, audience=A.ME, business_id=None, department_id=None):
    dom = P(perm).domain or domain
    return _decide(principal, P(perm), dom, audience, business_id, department_id)


# ---- the permission matrix (rbac/permissions.py) ------------------------------ #
# Each role acts inside a department of the permission's own domain (finance for the
# permissions that take an explicit domain), so only the role decides the outcome.
MATRIX = [  # permission, owner, dept manager, staff
    (P.FINANCE_VIEW, True, True, True),
    (P.FINANCE_WRITE, True, True, False),
    (P.INVENTORY_VIEW, True, True, True),
    (P.INVENTORY_WRITE, True, True, True),
    (P.ALERTS_CREATE, True, True, True),
    (P.MEMBERS_MANAGE, True, True, False),
    (P.MANAGERS_MANAGE, True, False, False),
    (P.FINANCE_PRIVATE, True, True, False),
    (P.INVENTORY_PRICE, True, True, False),
]


def test_matrix_lists_every_permission():
    assert {row[0] for row in MATRIX} == set(P)


@pytest.mark.parametrize("perm, owner, manager, staff", MATRIX)
def test_permission_matrix(perm, owner, manager, staff):
    dom = perm.domain or D.FINANCE
    for who, expected in [(OWNER, owner), (person(m(Role.DEPT_MANAGER, dom, "dep")), manager),
                          (person(m(Role.STAFF, dom, "dep")), staff)]:
        assert decide(who, perm, dom).allowed is expected, (perm, who.memberships[0].role)


def test_missing_permission_says_who_has_it():
    assert "Only managers and owners can make finance entries" in decide(FIN_STAFF, P.FINANCE_WRITE).reason
    fin_manager = person(m(Role.DEPT_MANAGER, D.FINANCE, "fin"))
    assert "Only the owner can" in decide(fin_manager, P.MANAGERS_MANAGE, D.FINANCE).reason
    assert "Only managers and owners" in decide(INV_STAFF, P.MEMBERS_MANAGE, D.GENERAL).reason


# ---- acting on one department (department_id=) ------------------------------- #
def test_manager_acts_only_on_their_own_department():
    who = person(m(Role.DEPT_MANAGER, D.INVENTORY, "inv1"))
    assert decide(who, P.MEMBERS_MANAGE, D.INVENTORY, department_id="inv1").allowed
    d = decide(who, P.MEMBERS_MANAGE, D.INVENTORY, department_id="inv2")
    assert not d.allowed and "your own department" in d.reason


def test_staff_role_in_one_department_doesnt_count_for_managing():
    # manager of inv1, only staff in inv2: can manage inv1, not inv2
    who = person(m(Role.DEPT_MANAGER, D.INVENTORY, "inv1"), m(Role.STAFF, D.INVENTORY, "inv2"))
    assert decide(who, P.MEMBERS_MANAGE, D.INVENTORY, department_id="inv1").allowed
    assert not decide(who, P.MEMBERS_MANAGE, D.INVENTORY, department_id="inv2").allowed


def test_owner_acts_on_any_department():
    assert decide(OWNER, P.MANAGERS_MANAGE, D.FINANCE, department_id="anything").allowed


def test_listing_the_team_is_for_managers_and_owners():
    assert decide(OWNER, P.MEMBERS_MANAGE, D.GENERAL).allowed
    assert decide(INV_MANAGER, P.MEMBERS_MANAGE, D.GENERAL).allowed
    assert not decide(INV_STAFF, P.MEMBERS_MANAGE, D.GENERAL).allowed


# ---- alert audience by role ------------------------------------------------ #
@pytest.mark.parametrize(
    "who, domain, audience, scope, has_note",
    [
        (OWNER, D.INVENTORY, A.EVERYONE, Scope.BUSINESS, False),
        (OWNER, D.FINANCE, A.ME, Scope.PERSONAL, False),
        (OWNER, D.GENERAL, A.EVERYONE, Scope.BUSINESS, False),
        (INV_MANAGER, D.INVENTORY, A.EVERYONE, Scope.DEPARTMENT, False),
        (INV_MANAGER, D.INVENTORY, A.ME, Scope.PERSONAL, False),
        (INV_MANAGER, D.GENERAL, A.EVERYONE, Scope.PERSONAL, True),
        (INV_STAFF, D.INVENTORY, A.EVERYONE, Scope.PERSONAL, True),
        (INV_STAFF, D.INVENTORY, A.ME, Scope.PERSONAL, False),
        (INV_STAFF, D.GENERAL, A.ME, Scope.PERSONAL, False),
    ],
)
def test_alert_scope(who, domain, audience, scope, has_note):
    d = decide(who, P.ALERTS_CREATE, domain, audience)
    assert d.allowed
    assert d.scope is scope
    assert bool(d.note) is has_note


def test_manager_department_scope_carries_department_id():
    d = decide(INV_MANAGER, P.ALERTS_CREATE, D.INVENTORY, A.EVERYONE)
    assert d.department_id == "inv"


def test_manager_of_two_departments_gets_note():
    who = person(m(Role.DEPT_MANAGER, D.INVENTORY, "inv1"), m(Role.DEPT_MANAGER, D.INVENTORY, "inv2"))
    d = decide(who, P.ALERTS_CREATE, D.INVENTORY, A.EVERYONE)
    assert d.department_id == "inv1" and d.note


# ---- domain check ------------------------------------------------------------ #
@pytest.mark.parametrize(
    "who, perm, domain",
    [
        (INV_STAFF, P.ALERTS_CREATE, D.FINANCE),
        (INV_MANAGER, P.ALERTS_CREATE, D.FINANCE),
        (FIN_STAFF, P.INVENTORY_VIEW, None),
        (FIN_STAFF, P.INVENTORY_WRITE, None),
        (INV_STAFF, P.FINANCE_VIEW, None),
    ],
)
def test_other_domain_denied(who, perm, domain):
    d = decide(who, perm, domain)
    assert not d.allowed
    assert "don't work in" in d.reason


@pytest.mark.parametrize("perm", [P.FINANCE_VIEW, P.FINANCE_WRITE, P.INVENTORY_VIEW, P.INVENTORY_WRITE])
def test_owner_has_every_domain(perm):
    assert decide(OWNER, perm).allowed


def test_staff_in_two_departments_gets_both_domains():
    who = person(m(Role.STAFF, D.INVENTORY, "inv"), m(Role.STAFF, D.FINANCE, "fin"))
    assert decide(who, P.INVENTORY_WRITE).allowed
    assert decide(who, P.FINANCE_VIEW).allowed  # (FINANCE_WRITE is managers and owners only)


# ---- identity / validity ---------------------------------------------------- #
def test_unknown_number_denied():
    d = decide(None, P.FINANCE_VIEW)
    assert not d.allowed and "isn't registered" in d.reason


def test_inactive_user_denied():
    assert not decide(person(m(Role.OWNER), active=False), P.FINANCE_VIEW).allowed


def test_expired_membership_denied():
    who = person(m(Role.STAFF, D.INVENTORY, "inv", valid_until=PAST))
    assert not decide(who, P.INVENTORY_VIEW).allowed


def test_future_expiry_still_allowed():
    who = person(m(Role.STAFF, D.INVENTORY, "inv", valid_until=FUTURE))
    assert decide(who, P.INVENTORY_VIEW).allowed


def test_two_businesses_needs_business_id():
    who = person(m(Role.STAFF, D.FINANCE, "f1", biz="b1"), m(Role.STAFF, D.FINANCE, "f2", biz="b2"))
    d = decide(who, P.FINANCE_VIEW)
    assert not d.allowed and "more than one business" in d.reason
    d = decide(who, P.FINANCE_VIEW, business_id="b2")
    assert d.allowed and d.business_id == "b2"


def two_business_person(active=None, b2_until=None):
    p = person(m(Role.STAFF, D.FINANCE, "f1", biz="b1"),
               m(Role.STAFF, D.INVENTORY, "i2", biz="b2", valid_until=b2_until))
    p.active_business_id = active
    return p


def test_numbered_prompt_is_sorted_by_name():
    d = decide(two_business_person(), P.FINANCE_VIEW)
    assert d.reason == "You work with more than one business. Reply 1 for B1, 2 for B2."


def test_chosen_business_is_used():
    d = decide(two_business_person(active="b2"), P.INVENTORY_VIEW)
    assert d.allowed and d.business_id == "b2"
    # only b2's memberships count: their finance role is in b1
    assert "don't work in finance" in decide(two_business_person(active="b2"), P.FINANCE_VIEW).reason


def test_chosen_business_that_expired_asks_again():
    d = decide(two_business_person(active="b2", b2_until=PAST), P.FINANCE_VIEW)
    assert d.allowed and d.business_id == "b1"  # only one current business left: no question needed
    who = two_business_person(active="gone")
    assert "Reply 1 for B1, 2 for B2" in decide(who, P.FINANCE_VIEW).reason


def test_explicit_business_id_wins_over_the_choice():
    assert decide(two_business_person(active="b2"), P.FINANCE_VIEW, business_id="b1").business_id == "b1"


def test_alerts_permission_requires_domain():
    from rbac import authorize

    with pytest.raises(ValueError):
        authorize("919800000000", P.ALERTS_CREATE)


# ---- phone normalisation ------------------------------------------------------ #
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("+91 98765-43210", "919876543210"),
        ("9876543210", "919876543210"),
        ("919876543210", "919876543210"),
        ("", ""),
    ],
)
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected
