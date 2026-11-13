"""
Team workflow: commands checked before the classifier (the LLM is only used for add/remove/change).

    from workflows.team import handle_command
    reply = handle_command(text, principal)   # None = not a team command, carry on as usual

In order:
  1. a team change waiting for YES/NO   (members.confirm; any other message drops it)
  2. choosing a business, for people in more than one   (business.py)
  3. "list my team", "add Ravi 98000 00201 to Stock", "make Meena manager of Accounts", "remove Ravi"
                                                          (members.propose)
"""
from __future__ import annotations

from typing import Callable, Optional

from rbac import Principal
from whatsapp.sender import send_text
from workflows.team import state
from workflows.team.business import handle_business
from workflows.team.members import confirm, propose


def handle_command(text: str, principal: Principal, send: Callable[[str, str], bool] = send_text) -> Optional[str]:
    pending = state.take("pending", principal.phone)  # used by this message only, whatever it is
    if pending:
        reply = confirm(text, principal, pending, send)
        if reply is not None:
            return reply
    reply = handle_business(text, principal)
    if reply is not None:
        return reply
    return propose(text, principal)
