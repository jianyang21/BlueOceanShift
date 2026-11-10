"""Types used by the RBAC gate. Import these instead of using raw strings."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Role(str, Enum):
    OWNER = "owner"
    DEPT_MANAGER = "dept_manager"
    STAFF = "staff"


class Domain(str, Enum):
    FINANCE = "finance"
    INVENTORY = "inventory"
    GENERAL = "general"  # not tied to a department, e.g. "remind me to call the CA"


class Scope(str, Enum):
    """Who an action/alert applies to."""

    PERSONAL = "personal"
    DEPARTMENT = "department"
    BUSINESS = "business"


class Audience(str, Enum):
    """What the user *asked* for. The gate turns this into a Scope based on role."""

    ME = "me"
    EVERYONE = "everyone"


class Membership(BaseModel):
    business_id: str
    business_name: str
    role: Role
    department_id: Optional[str] = None
    department_name: Optional[str] = None
    domain: Optional[Domain] = None  # None for owners (they cover every domain)
    valid_until: Optional[datetime] = None

    def is_current(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return self.valid_until is None or self.valid_until > now


class Principal(BaseModel):
    """A user and all their active memberships - the thing cached in Redis."""

    user_id: str
    phone: str
    name: str
    is_active: bool
    memberships: list[Membership] = Field(default_factory=list)

    def current_memberships(self, business_id: Optional[str] = None) -> list[Membership]:
        now = datetime.now(timezone.utc)
        return [
            m
            for m in self.memberships
            if m.is_current(now) and (business_id is None or m.business_id == business_id)
        ]


class Decision(BaseModel):
    """Result of authorize(). Always check `.allowed` first."""

    allowed: bool
    reason: str = Field(description="Human-readable; safe to send back on WhatsApp.")
    permission: str
    user_id: Optional[str] = None
    business_id: Optional[str] = None
    role: Optional[Role] = None
    domain: Optional[Domain] = None
    scope: Optional[Scope] = Field(None, description="Granted scope (may be narrower than requested).")
    department_id: Optional[str] = Field(None, description="Set when scope is DEPARTMENT.")
    department_ids: list[str] = Field(
        default_factory=list, description="Departments that granted access (empty for owners)."
    )
    note: Optional[str] = Field(None, description="Set when the request was narrowed, e.g. everyone -> personal.")

    def __bool__(self) -> bool:  # `if decision:` reads naturally
        return self.allowed
