"""The data that moves through the agent graph."""
from __future__ import annotations

import operator
from dataclasses import dataclass, field
from typing import Annotated, Optional, TypedDict

from pydantic import BaseModel, Field

from rbac import Principal


class Task(BaseModel):
    """One part of a message, for one tool: `request` is that part in the user's own words."""

    tool: str
    request: str = Field(min_length=1)


@dataclass(frozen=True)
class TaskResult:
    index: int                     # the task's place in the plan, so replies keep the message's order
    tool: str
    request: str
    reply: Optional[str] = None    # None: the tool had nothing to say (e.g. "that isn't an alert")
    error: Optional[str] = None    # repr of the exception, for the logs only: never sent to the user


def _merge(left: dict, right: dict) -> dict:
    return {**left, **right}


class AgentState(TypedDict, total=False):
    phone: str
    text: str
    principal: Optional[Principal]
    category: str                                       # for the logs: "STOP", "Team", "plan: a + b", ...
    tasks: list[Task]
    results: Annotated[list[TaskResult], operator.add]  # parallel tasks each add theirs
    reply: Optional[str]
    error: Optional[str]
    ms: Annotated[dict[str, int], _merge]               # time per step, parallel tasks included


class TaskInput(TypedDict):
    """What one parallel run_task branch gets (sent with langgraph's Send)."""

    phone: str
    index: int
    task: Task


@dataclass
class AgentResult:
    """What the graph did with one message."""

    category: str
    reply: Optional[str] = None
    error: Optional[str] = None
    tasks: list[Task] = field(default_factory=list)
    ms: dict[str, int] = field(default_factory=dict)
