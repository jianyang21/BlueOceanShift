"""
Choosing a business, for people who work in more than one (bug 8).

    handle_business(text, principal) -> reply, or None to carry on with the message

  * In several businesses and none chosen -> numbered list ("Reply 1 for Pune Megamart, 2 for ...");
    the message itself isn't handled (the user sends it again after choosing).
  * "1" / "2" right after that list (state in Redis, 10 minutes) -> sets users.active_business_id.
  * "switch to <name>" (part of the name is enough) or just "switch" -> works any time.
"""
from __future__ import annotations

import re
from typing import Optional

from db import get_conn
from rbac import Principal, invalidate_user
from workflows.team import state

# "switch", "switch business", "switch to <name>", "switch business to <name>". The "to" is required before
# a name, so ordinary messages that start with "switch" ("switch off the lights alert") aren't caught.
SWITCH_RE = re.compile(r"^switch(?:\s+business)?(?:\s+to\s+(?P<name>.+?))?[.!]?$")


def handle_business(text: str, principal: Principal) -> Optional[str]:
    choices = principal.business_choices()
    if len(choices) < 2:
        return None
    t = text.strip().lower()

    shown = state.take("choose", principal.phone)  # the list we sent last time, if any
    if shown and t.isdigit() and 1 <= int(t) <= len(shown):
        business_id, name = shown[int(t) - 1]
        if business_id in dict(choices):
            return _switch(principal, business_id, name) + " Please send your message again."

    switch = SWITCH_RE.match(t)
    if switch and switch.group("name"):
        matches = [(b, n) for b, n in choices if switch.group("name") in n.lower()]
        if len(matches) == 1:
            return _switch(principal, *matches[0])

    if switch or principal.acting_business_id() is None:
        return _ask(principal, choices)
    return None


def _ask(principal: Principal, choices: list[tuple[str, str]]) -> str:
    prompt = principal.choose_business_prompt()
    if not state.put("choose", principal.phone, choices):
        names = " or ".join(f'"switch to {name}"' for _, name in choices)
        prompt += f" (Or say {names}.)"  # numbers can't be remembered without Redis
    return prompt


def _switch(principal: Principal, business_id: str, name: str) -> str:
    with get_conn() as conn:
        conn.execute("UPDATE users SET active_business_id = %s WHERE user_id = %s", (business_id, principal.user_id))
    invalidate_user(principal.phone)
    return f"Done, you're now using {name}."
