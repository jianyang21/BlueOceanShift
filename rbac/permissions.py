"""
Permission catalog and role -> permission mapping.

This file is the single place where "who can do what" is defined.
Add a permission here first, then check it with rbac.authorize(...).
Changes to this file should go through code review.
"""
from __future__ import annotations

from enum import Enum

from rbac.models import Domain, Role, Scope


class Permission(str, Enum):
    # Financial workflow
    FINANCE_VIEW = "finance.view"
    FINANCE_WRITE = "finance.write"
    FINANCE_PRIVATE = "finance.private"  # the bank balance and customer names: owners and managers only
    # Inventory workflow
    INVENTORY_VIEW = "inventory.view"
    INVENTORY_WRITE = "inventory.write"
    INVENTORY_PRICE = "inventory.price"  # change an item's selling price: owners and managers only
    # Alerts workflow (domain is passed separately, since an alert can be about any domain)
    ALERTS_CREATE = "alerts.create"
    # Team workflow (domain = the department's domain, plus department_id=; GENERAL for "list my team")
    MEMBERS_MANAGE = "members.manage"            # add / remove / list staff
    MANAGERS_MANAGE = "members.manage_managers"  # add / remove / change a dept manager

    @property
    def domain(self) -> Domain | None:
        """Domain implied by the permission name, or None if the caller must pass one."""
        prefix = self.value.split(".", 1)[0]
        return Domain(prefix) if prefix in (Domain.FINANCE.value, Domain.INVENTORY.value) else None


_ALL = frozenset(Permission)

# Deny by default: anything not listed here is refused.
# Owners get everything in every domain. Managers and staff get these
# only inside the domain of a department they belong to.
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OWNER: _ALL,
    Role.DEPT_MANAGER: _ALL - {Permission.MANAGERS_MANAGE},  # they manage staff, not other managers
    Role.STAFF: frozenset({
        Permission.FINANCE_VIEW,
        Permission.INVENTORY_VIEW,
        Permission.INVENTORY_WRITE,   # e.g. a stock clerk entering a delivery
        Permission.ALERTS_CREATE,
    }),
}

# Widest audience each role may target when they ask for "everyone".
BROADCAST_SCOPE: dict[Role, Scope] = {
    Role.OWNER: Scope.BUSINESS,
    Role.DEPT_MANAGER: Scope.DEPARTMENT,
    Role.STAFF: Scope.PERSONAL,
}
