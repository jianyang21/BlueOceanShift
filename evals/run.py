"""
Eval runner: how often the LLM steps read messages correctly, per field.

    python -m evals.run finance       [--limit 10] [--misses]
    python -m evals.run alerts        (slow: Groq's 8,000 tokens a minute allows ~3 alert extractions a minute)
    python -m evals.run classifier
    python -m evals.run alerts --provider sarvam   (alerts only: the same prompt on Sarvam's chat model,
                                                    SARVAM_EVAL_API_KEY / SARVAM_EVAL_MODEL; the bot is unchanged)

Each line of evals/<name>.jsonl is {"text": ..., "expected": {field: value}}. A field can be dotted
("rule.alert_type"), and an expected list means any of those values is right (e.g. sales or collections).
Finance messages are read as if sent on Friday 13 Nov 2026, 15:30 IST, so custom dates are fixed.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 11, 13, 15, 30, tzinfo=ZoneInfo("Asia/Kolkata"))


def _finance(text: str) -> dict:
    from workflows.finance.extractor import extract_finance_query
    return extract_finance_query(text, NOW).model_dump(mode="json")


PROVIDER = "groq"


class _SarvamChat:
    """Just enough of the Groq/OpenAI client for extract_alert(): chat.completions.create(...) on Sarvam."""
    URL = "https://api.sarvam.ai/v1/chat/completions"

    def __init__(self):
        import os
        self.key = os.environ["SARVAM_EVAL_API_KEY"]
        self.model = os.getenv("SARVAM_EVAL_MODEL", "sarvam-105b")
        self.chat = self
        self.completions = self

    def create(self, model, messages, response_format=None, temperature=0, **_):
        import re
        from types import SimpleNamespace
        import requests
        r = requests.post(self.URL, headers={"api-subscription-key": self.key}, timeout=120,
                          json={"model": self.model, "messages": messages, "temperature": temperature})
        if r.status_code == 429:
            raise RuntimeError(f"429 rate limit: {r.text[:200]}")
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"] or ""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()   # reasoning, if the model shows it
        m = re.search(r"\{.*\}", text, flags=re.S)                         # the JSON object, without fences
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=m.group(0) if m else text))])


def _alerts(text: str) -> dict:
    from workflows.alerts.extractor import extract_alert
    client = _SarvamChat() if PROVIDER == "sarvam" else None
    return extract_alert(text, client=client).model_dump(mode="json")


def _classifier(text: str) -> dict:
    from orchestrator import classify
    return {"category": classify(text)}


READERS: dict[str, Callable[[str], dict]] = {"finance": _finance, "alerts": _alerts, "classifier": _classifier}


def field(result: dict, path: str) -> Any:
    for part in path.split("."):
        result = result.get(part) if isinstance(result, dict) else None
    return result


def matches(actual: Any, expected: Any) -> bool:
    return actual in expected if isinstance(expected, list) else actual == expected


def read_with_retry(reader: Callable[[str], dict], text: str) -> dict:
    """Wait out rate limits (Groq allows 8,000 tokens a minute) so they are never scored as wrong answers;
    any other error gets one retry after a pause."""
    for attempt in range(6):
        try:
            return reader(text)
        except Exception as e:
            if "tokens per day" in str(e).lower():   # can't be waited out: a score now would be meaningless
                raise SystemExit(f"\nStopped: the LLM's daily token limit is used up, try later. ({str(e)[:200]})")
            rate_limited = "429" in str(e) or "rate limit" in str(e).lower()
            if attempt == 5 or (attempt >= 1 and not rate_limited):
                raise
            time.sleep(30 if rate_limited else 10)
    raise AssertionError("unreachable")


def run(name: str, limit: int | None = None, show_misses: bool = False) -> dict[str, float]:
    cases = [json.loads(line) for line in (HERE / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if line]
    cases = cases[:limit] if limit else cases
    right: dict[str, int] = {}
    seen: dict[str, int] = {}
    exact, misses = 0, []
    for case in cases:
        try:
            result, error = read_with_retry(READERS[name], case["text"]), None
        except Exception as e:  # counted as wrong on every field
            result, error = {}, repr(e)[:120]
        all_right = True
        for path, want in case["expected"].items():
            got = field(result, path)
            ok = matches(got, want)
            seen[path] = seen.get(path, 0) + 1
            right[path] = right.get(path, 0) + ok
            if not ok:
                all_right = False
                misses.append(f"  {case['text']!r}: {path} = {got!r}, expected {want!r}" + (f" ({error})" if error else ""))
        exact += all_right
        print("." if all_right else "x", end="", flush=True)
    print(f"\n\n{name}: {len(cases)} messages, {exact}/{len(cases)} fully right ({exact / len(cases):.0%})")
    scores = {path: right[path] / seen[path] for path in seen}
    for path, score in scores.items():
        print(f"  {path:<18} {score:6.0%}  ({right[path]}/{seen[path]})")
    if show_misses and misses:
        print("\nMisses:\n" + "\n".join(misses))
    return scores


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Per-field accuracy of an LLM step on its eval set.")
    ap.add_argument("name", choices=sorted(READERS))
    ap.add_argument("--limit", type=int, help="only the first N messages")
    ap.add_argument("--misses", action="store_true", help="list every wrong field")
    ap.add_argument("--provider", choices=["groq", "sarvam"], default="groq",
                    help="alerts only: which LLM reads the messages (default: groq, what the bot uses)")
    args = ap.parse_args(argv)
    global PROVIDER
    PROVIDER = args.provider
    run(args.name, args.limit, args.misses)


if __name__ == "__main__":
    main()
