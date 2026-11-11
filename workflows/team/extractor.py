"""
Team message -> MemberCommand, with Groq in JSON mode (same pattern as workflows/alerts/extractor.py).

The prompt is kept short on purpose: Groq's limit is 8,000 tokens a minute, and an alert extraction
already uses about 2,800. Everything the model returns is checked again in members.py.
"""
from __future__ import annotations

import json
import os
from typing import Optional

from dotenv import load_dotenv
from groq import Groq
from pydantic import ValidationError

from workflows.team.models import MemberCommand

load_dotenv()

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
MAX_ATTEMPTS = 2  # first try + one repair round with the validation error

SYSTEM_PROMPT = """You read one WhatsApp message from a shop owner or manager about their team.
Actions: "add" a person (needs their phone number), "remove" a person, "set_role" (make someone manager or staff).
Departments in this business: {departments}.
Rules:
- Output ONLY a JSON object matching the schema below.
- Copy the name and phone number exactly as written. Never invent a name, number or department.
- department: one of the department names above, or null if the message doesn't say.
- role: "dept_manager" for manager, "staff" for staff/helper/worker, null if not said.
- If the message isn't about adding, removing or changing a team member, set is_team_command=false.
- If something needed is missing, put one short question in "clarification".
The message may be in English, Tamil or Tanglish.
JSON Schema: {schema}"""


def extract_member_command(text: str, departments: list[str], client: Optional[Groq] = None) -> MemberCommand:
    """Ask Groq for a MemberCommand and validate it, retrying once with the error."""
    client = client or Groq(api_key=os.environ["GROQ_API_KEY"])
    system = SYSTEM_PROMPT.format(departments=", ".join(departments) or "(none)",
                                  schema=json.dumps(MemberCommand.model_json_schema()))
    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]

    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        resp = client.chat.completions.create(model=GROQ_MODEL, messages=messages,
                                              response_format={"type": "json_object"}, temperature=0)
        raw = resp.choices[0].message.content or ""
        try:
            return MemberCommand.model_validate_json(raw)
        except ValidationError as e:
            last_err = e
            messages += [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON object only."},
            ]
    raise ValueError(f"LLM did not return a valid team command after {MAX_ATTEMPTS} attempts: {last_err}")
