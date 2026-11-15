"""
RBAC gate - every workflow must go through this before acting.

Usage
-----
    from rbac import authorize, Permission, Domain, Audience

    # Financial / Inventory workflows: the domain comes from the permission.
    d = authorize(sender_phone, Permission.INVENTORY_WRITE)
    if not d:
        reply(d.reason)          # human-readable, safe to send on WhatsApp
        return
    # ... do the work for d.business_id; d.role / d.department_ids say where they work

    # Alerts: pass the alert's domain and what the user asked for.
    d = authorize(sender_phone, Permission.ALERTS_CREATE,
                  domain=Domain.INVENTORY, audience=Audience.EVERYONE)
    # d.scope is what they actually get: PERSONAL / DEPARTMENT / BUSINESS
    # d.note explains when it was narrowed ("Only managers and owners can alert everyone...")

    # Acting on one department (team changes): managers must be in that department itself.
    d = authorize(sender_phone, Permission.MEMBERS_MANAGE,
                  domain=Domain.INVENTORY, department_id="dep_mega_inv")

    # Who receives something with a given scope (resolved live, so joiners/leavers are handled):
    from rbac import audience
    people = audience(d.scope, business_id=d.business_id,
                      creator_user_id=d.user_id, department_id=d.department_id)

After changing a user's rows in users / memberships, call:
    from rbac import invalidate_user
    invalidate_user(phone)       # otherwise Redis serves the old roles for up to RBAC_CACHE_TTL

Adding a permission: add it to rbac/permissions.py (Permission + ROLE_PERMISSIONS), then check it here.
"""
from rbac.gate import audience, authorize, can
from rbac.models import Audience, Decision, Domain, Membership, Principal, Role, Scope
from rbac.permissions import BROADCAST_SCOPE, ROLE_PERMISSIONS, Permission
from rbac.store import get_principal, invalidate_user, invalidate_users, normalize_phone

__all__ = [
    "authorize", "can", "audience", "get_principal", "invalidate_user", "invalidate_users", "normalize_phone",
    "Permission", "Role", "Domain", "Scope", "Audience", "Decision", "Principal", "Membership",
    "ROLE_PERMISSIONS", "BROADCAST_SCOPE",
]
