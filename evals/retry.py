"""
Retry an eval's LLM call when Sarvam says "slow down" (HTTP 429), so a busy minute isn't scored as a wrong answer.

    from evals.retry import on_rate_limit
    raw = on_rate_limit(chat_json, messages)

The bot itself keeps the client's own short retries (someone is waiting on WhatsApp); the evals can wait longer.
A call that is still rate-limited after the last wait raises as before, and the case is reported under "LLM call".
"""
from __future__ import annotations

import os
import time
from typing import Callable, TypeVar

from openai import RateLimitError

T = TypeVar("T")
WAITS_S = [float(s) for s in (os.getenv("EVAL_RATE_LIMIT_WAITS") or "15,30,60").split(",") if s.strip()]


def on_rate_limit(fn: Callable[..., T], *args, sleep: Callable[[float], None] = time.sleep, **kwargs) -> T:
    for wait in [*WAITS_S, None]:
        try:
            return fn(*args, **kwargs)
        except RateLimitError:
            if wait is None:
                raise
            print(f"\n[eval] Sarvam rate limit (429): waiting {wait:g} s and trying again", flush=True)
            sleep(wait)
    raise AssertionError("unreachable")
