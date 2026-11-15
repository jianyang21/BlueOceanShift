"""
Money question -> FinanceQuery, with the LLM (Sarvam, see llm/) in JSON mode (same pattern as
workflows/alerts/extractor.py: schema in the system prompt, the current time and timezone, one repair retry).
Handles English, Tamil and Tanglish ("innaiku sales evlo?"). Kept short: every prompt token is paid for.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from openai import OpenAI
from pydantic import ValidationError

from llm import chat_json
from workflows.finance.models import FinanceQuery

load_dotenv()

TZ_NAME = os.getenv("ALERT_TZ", "Asia/Kolkata")
MAX_ATTEMPTS = 2

SYSTEM_PROMPT = """You turn a shop owner's WhatsApp question about their money into a JSON query.
The message may be English, Tamil or Tanglish. Useful words: innaiku/indru = today, nethu/neththu = yesterday,
indha vaaram = this week, pona vaaram = last week, indha maasam = this month, pona maasam = last month,
evlo/evvalavu = how much, vandhuchu/vandhruku/galla = came in (collections), balance = how much I have.
Rules:
- Output ONLY a JSON object matching the schema below.
- period is "today" when no time is said. Use "custom" with start/end only for specific dates.
- "X vs Y" or "compared to" = compare. Compare this week with last week = compare, this_week, previous_period.
  Compare with the same day last week = compare_to same_day_last_week.
  The period is the newer side: "today vs yesterday" (innaiku vs nethu) = compare, today, previous_period;
  "last month vs this month" (pona maasam vs indha maasam) = compare, this_month, previous_period.
- If the message points at a time you can't know ("that day", "then", "the day before that"), set metric to
  null and put one short question in clarification, e.g. "Which day do you mean?". You can't see earlier messages.
- Never invent dates or numbers. If the question isn't about the shop's money, set metric to null.
JSON Schema: {schema}"""


def extract_finance_query(text: str, now: Optional[datetime] = None, client: Optional[OpenAI] = None) -> FinanceQuery:
    now = now or datetime.now(ZoneInfo(TZ_NAME))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(schema=json.dumps(FinanceQuery.model_json_schema()))},
        {"role": "user", "content": f"Now: {now:%A %Y-%m-%d %H:%M} ({TZ_NAME}).\nMessage: {text}"},
    ]
    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        raw = chat_json(messages, client)
        try:
            return FinanceQuery.model_validate_json(raw)
        except ValidationError as e:
            last_err = e
            messages += [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON object only."},
            ]
    raise ValueError(f"LLM did not return a valid finance query after {MAX_ATTEMPTS} attempts: {last_err}")
