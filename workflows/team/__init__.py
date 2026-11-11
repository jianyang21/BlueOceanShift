"""
Team workflow: commands checked before the classifier (no LLM unless needed).

    from workflows.team import handle_command
    reply = handle_command(text, principal)   # None = not a team command, carry on as usual

  * choosing a business, for people in more than one   (business.py)
"""
from __future__ import annotations

from typing import Optional

from rbac import Principal
from workflows.team.business import handle_business


def handle_command(text: str, principal: Principal) -> Optional[str]:
    return handle_business(text, principal)
