"""Splits one message into tasks, one per thing the user asked for, each for one tool.

    plan("aaj ki sale kitni hai aur 5000 se kam ho to alert karo")
    -> [Task(tool="sales_query", request="aaj ki sale kitni hai"),
        Task(tool="create_alert", request="sale 5000 se kam ho to alert karo")]

The LLM (Sarvam, via llm.chat_json) picks the parts. If it fails or answers nonsense, the old one-category
classifier (orchestrator.classify) routes the whole message to one tool instead, so a planner outage never
leaves anyone without a reply.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping, Optional

from pydantic import BaseModel, ValidationError

from agent.state import Task
from agent.tools import CREATE_ALERT, HELP, RECORD_SALE, SALES_QUERY, STOCK_QUERY, TOOLS, Tool

log = logging.getLogger(__name__)

MAX_TASKS = 4  # more than this in one WhatsApp message is almost certainly a misread
CATEGORY_TOOLS = {  # the fallback classifier's categories
    "Financial-workflow": SALES_QUERY,
    "Inventory-workflow": STOCK_QUERY,
    "Alerts-workflow": CREATE_ALERT,
}

SYSTEM_PROMPT = """You route WhatsApp messages from Indian shop owners and their staff to tools.
Messages may be in English, Hindi, Tamil, Tanglish or a mix.

Tools:
{tools}

Split the message into the separate things the user wants done, and give each one to ONE tool.
Rules:
- Most messages are one thing: then return one task with the whole message as the request.
- Write each request in the user's own words and language. Only add words a part needs to stand alone
  (e.g. replace "it" with what it means). Never change or add numbers, names, items, dates or times.
- Never split one request into pieces that only make sense together.
- At most {max_tasks} tasks.

Example: "aaj ki sale kitni hai aur 5000 se kam ho to alert karo" ->
{{"tasks": [{{"tool": "sales_query", "request": "aaj ki sale kitni hai"}},
            {{"tool": "create_alert", "request": "sale 5000 se kam ho to alert karo"}}]}}
("sale" is added to the alert so it says what to watch.)

Answer with JSON only: {{"tasks": [{{"tool": "<tool name>", "request": "<that part of the message>"}}]}}"""


class PlanOutput(BaseModel):
    tasks: list[Task]


class PlanError(ValueError):
    """The planner's answer can't be used."""


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[Decimal]:
    found = set()
    for n in _NUMBER.findall(text):
        try:
            found.add(Decimal(n.replace(",", "")))
        except InvalidOperation:
            pass
    return found


def system_prompt(tools: Mapping[str, Tool] = TOOLS) -> str:
    listed = "\n".join(f"- {t.name}: {t.description}" for t in tools.values())
    return SYSTEM_PROMPT.format(tools=listed, max_tasks=MAX_TASKS)


def parse_plan(raw: str, text: str, tool_names: set[str]) -> list[Task]:
    """The planner's JSON -> tasks. Unknown tools become help, duplicates and empty parts are dropped, and a
    part with a number that isn't in the message gets the whole message instead (numbers are never invented)."""
    try:
        out = PlanOutput.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as e:
        raise PlanError(f"unusable plan: {raw[:200]!r}") from e
    written = _numbers(text)
    tasks: list[Task] = []
    for t in out.tasks:
        request = t.request.strip()
        if not request:
            continue
        if not _numbers(request) <= written:
            log.warning("planner changed a number (%r from %r); using the whole message", request, text)
            request = text
        task = Task(tool=t.tool if t.tool in tool_names else HELP, request=request)
        if task not in tasks:
            tasks.append(task)
    if not tasks:
        raise PlanError(f"empty plan: {raw[:200]!r}")
    if len(tasks) > MAX_TASKS:
        log.warning("planner gave %d tasks; keeping the first %d", len(tasks), MAX_TASKS)
    return tasks[:MAX_TASKS]


def classify_fallback(text: str, classify: Optional[Callable[[str], str]] = None) -> list[Task]:
    """The whole message as one task, routed like before the agent: a reported sale, else the classifier."""
    from workflows.shop import looks_like_a_sale
    if looks_like_a_sale(text):
        return [Task(tool=RECORD_SALE, request=text)]
    if classify is None:
        from orchestrator import classify
    return [Task(tool=CATEGORY_TOOLS.get(classify(text), HELP), request=text)]


def plan(text: str, tools: Mapping[str, Tool] = TOOLS, chat: Optional[Callable[[list[dict]], str]] = None,
         fallback: Callable[[str], list[Task]] = classify_fallback) -> list[Task]:
    if chat is None:
        from llm import chat_json as chat
    messages = [{"role": "system", "content": system_prompt(tools)}, {"role": "user", "content": text}]
    try:
        return parse_plan(chat(messages), text, set(tools))
    except Exception as e:  # LLM down, rate limited or nonsense: route the old way
        log.warning("planner failed (%r); falling back to the classifier", e)
        return fallback(text)
