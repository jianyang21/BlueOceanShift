"""Shop-floor message -> ShopMessage, with Groq in JSON mode (same pattern as the other extractors:
schema in the system prompt, one repair retry). Short on purpose: Groq allows 8,000 tokens a minute."""
from __future__ import annotations

import json
import os
from typing import Optional

from dotenv import load_dotenv
from groq import Groq
from pydantic import ValidationError

from workflows.shop.models import ShopMessage

load_dotenv()

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
MAX_ATTEMPTS = 2

SYSTEM_PROMPT = """You read one WhatsApp message from a shop owner or their staff about the shop's stock or a sale.
English, Tamil or Tanglish. Useful words: evlo/evvalavu = how much, irukku = is there/left, kammiya = low,
theerndhu pochu / illa = run out, vilai/rate = price, vaangunanga/vaanginaanga/vaangittu ponaanga = (a customer)
bought, vithen/kuduthen = I sold/gave, kadan/khata/udhaar = on credit, kaasu/cash = cash, GPay/Paytm/PhonePe = upi.
Rules:
- Output ONLY a JSON object matching the schema below.
- A QUESTION about stock or price is item_stock / low_stock / out_of_stock / overview / price.
- A STATEMENT that someone bought something (e.g. "Suganya 5 hamam soap vaangunanga for 150") is record_sale.
  Questions about past sales or money ("how much did I sell today?") are NOT record_sale: use null.
- Copy items, names and numbers exactly as written. Never invent a quantity, price or name.
JSON Schema: {schema}"""


def extract_shop_message(text: str, client: Optional[Groq] = None) -> ShopMessage:
    client = client or Groq(api_key=os.environ["GROQ_API_KEY"])
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(schema=json.dumps(ShopMessage.model_json_schema()))},
                {"role": "user", "content": text}]
    last_err: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        resp = client.chat.completions.create(model=GROQ_MODEL, messages=messages,
                                              response_format={"type": "json_object"}, temperature=0)
        raw = resp.choices[0].message.content or ""
        try:
            return ShopMessage.model_validate_json(raw)
        except ValidationError as e:
            last_err = e
            messages += [{"role": "assistant", "content": raw},
                         {"role": "user", "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON only."}]
    raise ValueError(f"LLM did not return a valid shop message after {MAX_ATTEMPTS} attempts: {last_err}")
