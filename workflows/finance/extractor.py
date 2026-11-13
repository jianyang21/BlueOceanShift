"""
Money question -> FinanceQuery, with Groq in JSON mode (same pattern as workflows/alerts/extractor.py:
schema in the system prompt, the current time and timezone, one repair retry). Handles English, Tamil
and Tanglish ("innaiku sales evlo?"). Kept short: Groq's limit is 8,000 tokens a minute.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from groq import Groq
from pydantic import ValidationError

from workflows.finance.models import FinanceQuery

load_dotenv()

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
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
- Never invent dates or numbers. If the question isn't about the shop's money, set metric to null.
JSON Schema: {schema}"""


def extract_finance_query(text: str, now: Optional[datetime] = None, client: Optional[Groq] = None) -> FinanceQuery:
    client = client or Groq(api_key=os.environ["GROQ_API_KEY"])
    now = now or datetime.now(ZoneInfo(TZ_NAME))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(schema=json.dumps(FinanceQuery.model_json_schema()))},
        {"role": "user", "content": f"Now: {now:%A %Y-%m-%d %H:%M} ({TZ_NAME}).\nMessage: {text}"},
    ]
    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        resp = client.chat.completions.create(model=GROQ_MODEL, messages=messages,
                                              response_format={"type": "json_object"}, temperature=0)
        raw = resp.choices[0].message.content or ""
        try:
            return FinanceQuery.model_validate_json(raw)
        except ValidationError as e:
            last_err = e
            messages += [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON object only."},
            ]
    raise ValueError(f"LLM did not return a valid finance query after {MAX_ATTEMPTS} attempts: {last_err}")
