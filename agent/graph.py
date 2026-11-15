"""The LangGraph that handles every WhatsApp message.

    START -> identify -> commands -> plan -> run_task (one per task, in parallel) -> compose -> END
                 |           |         |
                 v           v         v
                END         END       END     (unregistered sender / command answered / planning failed)

identify   who is this? Unregistered or inactive numbers stop here and get no reply (no LLM is called).
commands   replies that need no planning: STOP (an alert notification), team commands and choosing a
           business, YES/NO to a sale waiting for confirmation, and "report" / "dashboard" (the shop report
           and dashboard link, sent straight to the stock tool: no planner tool describes it). The stateful
           ones must see the message first.
plan       splits the message into tasks, one per tool (agent/planner.py).
run_task   runs one task's tool. Tasks run in parallel; one failing never stops the others.
compose    joins the replies in the message's order.

Nothing in the graph raises: each step turns its own errors into a generic reply (never the details) and
records them in `error` for the logs.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable, Mapping, Optional

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from agent.state import AgentResult, AgentState, Task, TaskInput, TaskResult
from agent.tools import HELP, HELP_REPLY, STOCK_QUERY, TOOLS, Tool
from rbac import Principal

log = logging.getLogger(__name__)

ERROR_REPLY = "Sorry, something went wrong on our side. Please try again in a minute."
PART_ERROR_REPLY = 'Sorry, I couldn\'t finish this part: "{request}". Please send it again in a minute.'


def is_report_request(text: str) -> bool:
    """'report', 'dashboard', 'my report please'...: the exact phrases the inventory workflow answers with the
    shop report and dashboard link (workflows/inventory/ask.py)."""
    from workflows.inventory.ask import REPORT
    return bool(REPORT.fullmatch((text or "").strip().lower().strip(" ?!.")))


@dataclass(frozen=True)
class Deps:
    """Everything the graph calls, so tests can build it with fakes."""

    get_principal: Callable[[str], Optional[Principal]]
    is_stop: Callable[[str], bool]
    stop_latest: Callable[[str], str]
    team_command: Callable[[str, Principal], Optional[str]]
    confirm_sale: Callable[[str, Principal], Optional[str]]
    plan: Callable[[str], list[Task]]
    tools: Mapping[str, Tool] = field(default_factory=lambda: TOOLS)
    is_report: Callable[[str], bool] = is_report_request


def default_deps() -> Deps:
    from agent.planner import plan
    from rbac import get_principal
    from workflows.alerts.notify import is_stop, stop_latest
    from workflows.shop import confirm_pending
    from workflows.team import handle_command

    return Deps(get_principal=get_principal, is_stop=is_stop, stop_latest=stop_latest,
                team_command=handle_command, confirm_sale=confirm_pending, plan=plan)


def _ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def build_graph(deps: Deps):
    """The compiled graph. Call .invoke({"phone": ..., "text": ...})."""

    def identify(state: AgentState) -> dict:
        started = time.perf_counter()
        try:
            principal = deps.get_principal(state["phone"])
        except Exception as e:  # Redis/DB down: we can't tell if they're registered, so stay silent
            log.exception("identify +%s failed", state["phone"])
            return {"category": "DENIED: lookup failed", "error": repr(e), "ms": {"identify": _ms(started)}}
        if principal is None or not principal.is_active:
            return {"category": "DENIED: number not registered / inactive", "ms": {"identify": _ms(started)}}
        return {"principal": principal, "ms": {"identify": _ms(started)}}

    def commands(state: AgentState) -> dict:
        started = time.perf_counter()
        text, principal = state["text"], state["principal"]
        try:
            if deps.is_stop(text):  # a reply to an alert notification
                category, reply = "STOP", deps.stop_latest(state["phone"])
            elif (reply := deps.team_command(text, principal)) is not None:
                category = "Team"
            elif (reply := deps.confirm_sale(text, principal)) is not None:
                category = "Shop"
            elif deps.is_report(text):
                category, reply = "Report", deps.tools[STOCK_QUERY].run(text, state["phone"])
            else:
                return {"ms": {"commands": _ms(started)}}
        except Exception as e:
            log.exception("command step failed for +%s", state["phone"])
            category, reply = "ERROR: commands", ERROR_REPLY
            return {"category": category, "reply": reply, "error": repr(e), "ms": {"commands": _ms(started)}}
        return {"category": category, "reply": reply or HELP_REPLY, "ms": {"commands": _ms(started)}}

    def plan(state: AgentState) -> dict:
        started = time.perf_counter()
        try:
            tasks = deps.plan(state["text"])
        except Exception as e:
            log.exception("planning failed for +%s", state["phone"])
            return {"category": "ERROR: plan", "reply": ERROR_REPLY, "error": repr(e),
                    "ms": {"plan": _ms(started)}}
        category = "plan: " + " + ".join(t.tool for t in tasks)
        return {"tasks": tasks, "category": category, "ms": {"plan": _ms(started)}}

    def run_task(inp: TaskInput) -> dict:
        started = time.perf_counter()
        task, index = inp["task"], inp["index"]
        tool = deps.tools.get(task.tool) or deps.tools[HELP]
        try:
            result = TaskResult(index, tool.name, task.request, reply=tool.run(task.request, inp["phone"]))
        except Exception as e:  # this part fails; the other parts still answer
            log.exception("tool %s failed for +%s", tool.name, inp["phone"])
            result = TaskResult(index, tool.name, task.request, error=repr(e))
        return {"results": [result], "ms": {f"task{index}:{tool.name}": _ms(started)}}

    def compose(state: AgentState) -> dict:
        reply, error = compose_reply(state.get("results", []))
        return {"reply": reply, "error": error}

    def after_identify(state: AgentState) -> str:
        return "commands" if state.get("principal") else END

    def after_commands(state: AgentState) -> str:
        return END if state.get("reply") is not None else "plan"

    def fan_out(state: AgentState):
        if state.get("reply") is not None:  # planning failed
            return END
        return [Send("run_task", TaskInput(phone=state["phone"], index=i, task=t))
                for i, t in enumerate(state["tasks"])]

    g = StateGraph(AgentState)
    g.add_node("identify", identify)
    g.add_node("commands", commands)
    g.add_node("plan", plan)
    g.add_node("run_task", run_task)
    g.add_node("compose", compose)
    g.add_edge(START, "identify")
    g.add_conditional_edges("identify", after_identify, ["commands", END])
    g.add_conditional_edges("commands", after_commands, ["plan", END])
    g.add_conditional_edges("plan", fan_out, ["run_task", END])
    g.add_edge("run_task", "compose")
    g.add_edge("compose", END)
    return g.compile()


def compose_reply(results: list[TaskResult]) -> tuple[str, Optional[str]]:
    """(reply, error for the logs). Parts keep the message's order; a failed part gets its own short apology;
    the help text is only used when no other part had anything to say."""
    results = sorted(results, key=lambda r: r.index)
    errors = "; ".join(f"{r.tool}: {r.error}" for r in results if r.error) or None
    if results and all(r.error for r in results):
        return ERROR_REPLY, errors
    parts = [r for r in results if r.error or r.reply]
    useful = [r for r in parts if r.tool != HELP]
    chosen = useful or parts
    if not chosen:
        return HELP_REPLY, errors
    texts = [PART_ERROR_REPLY.format(request=r.request) if r.error else r.reply for r in chosen]
    return "\n\n".join(dict.fromkeys(texts)), errors  # the same text twice is said once


@lru_cache(maxsize=1)
def default_graph():
    return build_graph(default_deps())


def run(phone: str, text: str, graph=None) -> AgentResult:
    """Handle one message: the reply to send (None = send nothing) and what happened, for the logs."""
    state = (graph or default_graph()).invoke({"phone": phone, "text": text})
    return AgentResult(category=state.get("category", "?"), reply=state.get("reply"), error=state.get("error"),
                       tasks=state.get("tasks", []), ms=state.get("ms", {}))
