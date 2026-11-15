"""
The RBAC gate. Every workflow calls authorize() before doing anything.

Rules (v1):
  * Unknown / deactivated / expired users are denied.
  * What each role may do at all is ROLE_PERMISSIONS (rbac/permissions.py); e.g. staff can't FINANCE_WRITE.
  * Owner         -> every domain in their business. "everyone" = whole business.
  * Dept manager  -> only their department's domain. "everyone" = their department.
  * Staff         -> only their department's domain. "everyone" is narrowed to personal (with a note).
  * department_id given (acting on one department, e.g. adding staff to it): managers/staff must be in it.
  * General-domain alerts (not finance/inventory): any member may create a personal one;
    only owners may send them to everyone.
  * Every decision is written to audit_log.
"""
from __future__ import annotations

import logging
from typing import Optional

from db import get_conn
from rbac.models import Audience, Decision, Domain, Membership, Principal, Role, Scope
from rbac.permissions import BROADCAST_SCOPE, ROLE_PERMISSIONS, Permission
from rbac.store import get_principal, normalize_phone

log = logging.getLogger(__name__)

_ACTION_TEXT = {
    Permission.FINANCE_VIEW: "view finance data",
    Permission.FINANCE_WRITE: "make finance entries",
    Permission.FINANCE_PRIVATE: "see the bank balance or customer names",
    Permission.INVENTORY_VIEW: "view inventory data",
    Permission.INVENTORY_WRITE: "make inventory changes",
    Permission.INVENTORY_PRICE: "change prices",
    Permission.MEMBERS_MANAGE: "manage staff",
    Permission.MANAGERS_MANAGE: "add, remove or change managers",
}


def _action_text(perm: Permission, domain: Domain) -> str:
    return _ACTION_TEXT.get(perm) or f"create {domain.value} alerts"


def _only_who(perm: Permission) -> str:
    """'managers and owners' or 'the owner': who holds a permission this person's role lacks."""
    return "managers and owners" if perm in ROLE_PERMISSIONS[Role.DEPT_MANAGER] else "the owner"


def can(principal: Optional[Principal], permission: Permission | str, business_id: str,
        domain: Domain | str | None = None) -> bool:
    """Would this person be allowed `permission` in this business? The same rules as authorize(), but
    nothing is written to audit_log: for filtering many people at once (e.g. who may receive an alert)."""
    perm = Permission(permission)
    dom = perm.domain or Domain(domain or Domain.GENERAL)
    return _decide(principal, perm, dom, Audience.ME, business_id).allowed


def authorize(
    phone: str,
    permission: Permission | str,
    *,
    domain: Domain | str | None = None,
    audience: Audience | str = Audience.ME,
    business_id: Optional[str] = None,
    department_id: Optional[str] = None,
) -> Decision:
    """
    Check whether `phone` may perform `permission`.

    domain        - required for permissions that don't imply one (ALERTS_CREATE, MEMBERS_MANAGE).
    audience      - what the user asked for (ME / EVERYONE). The granted scope is in Decision.scope.
    business_id   - only needed when a user belongs to more than one business.
    department_id - the department being acted on (e.g. adding staff to it). Managers and staff must
                    belong to that department itself, not just to one in the same domain.
    """
    perm = Permission(permission)
    dom = perm.domain or (Domain(domain) if domain else None)
    if dom is None:
        raise ValueError(f"{perm.value} needs an explicit domain=")
    aud = Audience(audience)
    phone = normalize_phone(phone)

    principal = get_principal(phone)
    decision = _decide(principal, perm, dom, aud, business_id, department_id)
    _audit(phone, decision, aud)
    return decision


def _deny(perm: Permission, reason: str, principal: Optional[Principal] = None, **kw) -> Decision:
    return Decision(
        allowed=False, reason=reason, permission=perm.value,
        user_id=principal.user_id if principal else None, **kw,
    )


def _decide(
    principal: Optional[Principal], perm: Permission, dom: Domain, aud: Audience, business_id: Optional[str],
    target_department_id: Optional[str] = None,
) -> Decision:
    if principal is None:
        return _deny(perm, "This number isn't registered. Please ask your store owner to add you.", domain=dom)
    if not principal.is_active:
        return _deny(perm, "Your access has been turned off. Please contact your store owner.", principal, domain=dom)

    mems = principal.current_memberships(business_id)
    if not mems:
        return _deny(perm, "You don't have an active role in any business right now.", principal, domain=dom)

    # More than one business: use the one asked for, else the one they chose ("switch to ...").
    biz = principal.acting_business_id(business_id)
    if biz is None:
        return _deny(perm, principal.choose_business_prompt(), principal, domain=dom)
    mems = [m for m in mems if m.business_id == biz]
    base = dict(permission=perm.value, user_id=principal.user_id, business_id=biz, domain=dom)

    # Owner: everything in the business.
    if any(m.role is Role.OWNER for m in mems) and perm in ROLE_PERMISSIONS[Role.OWNER]:
        scope = BROADCAST_SCOPE[Role.OWNER] if aud is Audience.EVERYONE else Scope.PERSONAL
        return Decision(allowed=True, reason="Allowed (owner).", role=Role.OWNER, scope=scope, **base)

    # General-domain items aren't tied to a department: any member, personal only.
    if dom is Domain.GENERAL:
        role = Role.DEPT_MANAGER if any(m.role is Role.DEPT_MANAGER for m in mems) else Role.STAFF
        if perm not in ROLE_PERMISSIONS[role]:
            return _deny(perm, f"Only {_only_who(perm)} can {_action_text(perm, dom)}.",
                         principal, business_id=biz, domain=dom)
        note = ("(Only the owner can set general alerts for everyone.)"
                if aud is Audience.EVERYONE else None)
        return Decision(allowed=True, reason="Allowed.", role=role, scope=Scope.PERSONAL, note=note, **base)

    # Managers / staff: must belong to a department in this domain, in a role that has the permission.
    in_domain = [m for m in mems if m.domain is dom]
    if not in_domain:
        return _deny(perm, f"You don't work in {dom.value}, so you can't {_action_text(perm, dom)}.",
                     principal, business_id=biz, domain=dom)
    matching: list[Membership] = [m for m in in_domain if perm in ROLE_PERMISSIONS[m.role]]
    if not matching:
        return _deny(perm, f"Only {_only_who(perm)} can {_action_text(perm, dom)}.",
                     principal, business_id=biz, domain=dom)
    if target_department_id is not None:
        matching = [m for m in matching if m.department_id == target_department_id]
        if not matching:
            return _deny(perm, f"You can only {_action_text(perm, dom)} in your own department.",
                         principal, business_id=biz, domain=dom)

    managed = [m for m in matching if m.role is Role.DEPT_MANAGER]
    role = Role.DEPT_MANAGER if managed else Role.STAFF
    dept_ids = [m.department_id for m in matching if m.department_id]

    scope, department_id, note = Scope.PERSONAL, None, None
    if aud is Audience.EVERYONE:
        if BROADCAST_SCOPE[role] is Scope.DEPARTMENT:
            target = managed[0]
            scope, department_id = Scope.DEPARTMENT, target.department_id
            if len(managed) > 1:
                note = f"You manage more than one {dom.value} department; this went to {target.department_name}."
        else:
            note = "(Only managers and owners can set alerts for everyone.)"

    return Decision(
        allowed=True, reason="Allowed.", role=role, scope=scope,
        department_id=department_id, department_ids=dept_ids, note=note, **base,
    )


def _audit(phone: str, d: Decision, aud: Audience) -> None:
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO audit_log (phone, user_id, business_id, permission, domain,
                                          requested_scope, granted_scope, allowed, reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (phone, d.user_id, d.business_id, d.permission, d.domain.value if d.domain else None,
                 aud.value, d.scope.value if d.scope else None, d.allowed, d.note or d.reason),
            )
    except Exception as e:  # auditing must never take the bot down
        log.error("audit_log write failed: %r", e)


# --------------------------------------------------------------------------- #
# Audience resolution (used when an alert fires / a message is broadcast)
# --------------------------------------------------------------------------- #
_AUDIENCE_SQL = {
    Scope.DEPARTMENT: """
        SELECT DISTINCT u.user_id, u.phone, u.name
        FROM memberships m JOIN users u ON u.user_id = m.user_id
        WHERE m.department_id = %(department_id)s AND m.business_id = %(business_id)s
          AND m.is_active AND u.is_active AND (m.valid_until IS NULL OR m.valid_until > NOW())""",
    Scope.BUSINESS: """
        SELECT DISTINCT u.user_id, u.phone, u.name
        FROM memberships m JOIN users u ON u.user_id = m.user_id
        WHERE m.business_id = %(business_id)s
          AND m.is_active AND u.is_active AND (m.valid_until IS NULL OR m.valid_until > NOW())""",
    Scope.PERSONAL: """
        SELECT u.user_id, u.phone, u.name FROM users u
        WHERE u.user_id = %(creator)s AND u.is_active""",
}


def audience(
    scope: Scope | str, *, business_id: str, creator_user_id: str, department_id: Optional[str] = None
) -> list[dict]:
    """Current recipients for a scope: [{user_id, phone, name}]. Resolved live from memberships."""
    scope = Scope(scope)
    if scope is Scope.DEPARTMENT and not department_id:
        raise ValueError("department scope needs department_id")
    with get_conn() as conn:
        rows = conn.execute(
            _AUDIENCE_SQL[scope],
            {"business_id": business_id, "department_id": department_id, "creator": creator_user_id},
        ).fetchall()
    return list(rows)
