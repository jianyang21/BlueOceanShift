"""What the LLM fills from a team message. Never trusted alone: members.py checks it against the text."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class MemberCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    is_team_command: bool = Field(description="false if the message isn't about adding, removing or changing a team member")
    action: Optional[Literal["add", "remove", "set_role"]] = None
    name: Optional[str] = Field(None, description="The person's name exactly as written, or null")
    phone: Optional[str] = Field(None, description="The person's phone number exactly as written, or null")
    department: Optional[str] = Field(None, description="One of the given department names, or null if not said")
    role: Optional[Literal["dept_manager", "staff"]] = Field(None, description="dept_manager = manager; null if not said")
    clarification: Optional[str] = Field(None, description="One short question if something needed is missing")
