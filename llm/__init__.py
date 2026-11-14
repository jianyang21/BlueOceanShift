"""
The one chat LLM every workflow uses: Sarvam's Chat Completions API (OpenAI-compatible, so the `openai`
package talks to it). Each extractor builds its own prompt and calls `chat_json(messages)`.

    SARVAM_API_KEY          required (the same key as voice notes)
    SARVAM_LLM_MODEL        default sarvam-105b-conversations
    SARVAM_LLM_REASONING    off (default), low, medium or high. Thinking makes replies slower and more
                            expensive (it is billed as output), and short extractions don't need it.
    LLM_RATE_LIMIT / LLM_RATE_WINDOW   calls per window (seconds), shared by every process via Redis

Model choice: Sarvam's models (built for Indian languages, so Tamil and Tanglish) on the paid key.
sarvam-105b-conversations is the low-latency variant of sarvam-105b, meant for chat and voice agents:
about 0.15 s per extraction against 4-5 s for sarvam-105b with its default reasoning.
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

from dotenv import load_dotenv
from openai import OpenAI

from rate_limiter import env_limiter

load_dotenv()

BASE_URL = os.getenv("SARVAM_LLM_URL", "https://api.sarvam.ai/v1")
MODEL = os.getenv("SARVAM_LLM_MODEL", "sarvam-105b-conversations")
REASONING = os.getenv("SARVAM_LLM_REASONING", "off").strip().lower()
LIMITER = env_limiter("sarvam:llm", "LLM", limit=120, window_seconds=60)
WAIT_SECONDS = 20  # someone is waiting on WhatsApp; don't hold them longer than this
TIMEOUT_SECONDS = 30


@lru_cache(maxsize=1)
def client() -> OpenAI:
    # 2 retries (429s, 5xx, timeouts) at most: a WhatsApp reply waits on this, and an extraction can make 2 calls.
    return OpenAI(api_key=os.environ["SARVAM_API_KEY"], base_url=BASE_URL, timeout=TIMEOUT_SECONDS, max_retries=2)


def _reasoning(level: Optional[str] = None) -> dict:
    # Sarvam turns thinking off with reasoning_effort=null (it rejects "none"); the openai package would
    # drop a None argument, so it goes in the raw body.
    level = (level or REASONING).strip().lower()
    if level in ("", "off", "none", "null"):
        return {"extra_body": {"reasoning_effort": None}}
    return {"reasoning_effort": level}


def chat_json(messages: list[dict], client_: Optional[OpenAI] = None, model: Optional[str] = None,
              reasoning: Optional[str] = None, max_tokens: Optional[int] = None,
              timeout: Optional[float] = None) -> str:
    """One JSON-mode completion at temperature 0; returns the message text ("" if empty).
    `model`, `reasoning`, `max_tokens` and `timeout` (seconds) override the defaults for this call (the evals'
    judge thinks first: thinking needs room, since it counts toward max_tokens, and time)."""
    LIMITER.acquire(timeout=WAIT_SECONDS)
    extra = {"max_tokens": max_tokens} if max_tokens else {}
    c = client_ or client()
    if timeout:
        c = c.with_options(timeout=timeout)
    resp = c.chat.completions.create(
        model=model or MODEL, messages=messages, response_format={"type": "json_object"}, temperature=0,
        **_reasoning(reasoning), **extra)
    return resp.choices[0].message.content or ""


__all__ = ["MODEL", "chat_json", "client"]
