"""Evals vs Sarvam rate limits: a 429 is waited out and retried, and a case that still errors is counted under
"LLM call" only (never as an access, privacy, routing or RBAC failure). Offline: no LLM, no database."""
import httpx
import pytest
from openai import RateLimitError

from evals.alerts_eval import scoring as alerts
from evals.finance_eval import scoring as finance
from evals.retry import WAITS_S, on_rate_limit


def rate_limited() -> RateLimitError:
    req = httpx.Request("POST", "https://api.sarvam.ai/v1/chat/completions")
    return RateLimitError("Rate limit exceeded", response=httpx.Response(429, request=req), body=None)


def test_a_429_is_waited_out():
    calls, waits = [], []

    def flaky(x):
        calls.append(x)
        if len(calls) < 3:
            raise rate_limited()
        return "ok"

    assert on_rate_limit(flaky, "q", sleep=waits.append) == "ok"
    assert len(calls) == 3 and waits == WAITS_S[:2]


def test_still_limited_after_the_last_wait_raises():
    waits = []
    with pytest.raises(RateLimitError):
        on_rate_limit(lambda: (_ for _ in ()).throw(rate_limited()), sleep=waits.append)
    assert waits == WAITS_S


def test_other_errors_are_not_retried():
    waits = []
    with pytest.raises(ValueError):
        on_rate_limit(lambda: (_ for _ in ()).throw(ValueError("bad JSON")), sleep=waits.append)
    assert waits == []


def test_finance_errored_case_counts_only_under_llm_call():
    r = finance.CaseResult("c", "privacy", "t", "ta", "staff_private", error="RateLimitError(429)")
    r.checks = finance.check({"metric": "balance", "outcome": "denied"}, {})          # nothing came back
    r.checks.append(finance.Check("provider.shop_data", "provider", [], [], True))
    assert r.broken_at == "error"
    assert [s for s in finance.STAGES if r.stage_ok(s) is not None] == ["error"]
    s = finance.summarize([r], {})
    assert s["stages"]["access"]["total"] == 0 and s["stages"]["provider"]["total"] == 0
    assert s["stages"]["error"] == {"passed": 0, "total": 1, "rate": 0.0}
    assert s["fields"] == {} and [f["stage"] for f in s["failures"]] == ["error"]


def test_alerts_errored_case_counts_only_under_llm_call():
    r = alerts.CaseResult("c", "e2e", "t", "en", "e2e", error="RateLimitError(429)")
    r.checks = alerts.check({"status": "created", "scope": "personal"}, {})
    assert r.broken_at == "error"
    assert [s for s in alerts.STAGES if r.stage_ok(s) is not None] == ["error"]
    s = alerts.summarize([r], {})
    assert s["stages"]["outcome"]["total"] == 0 and s["fields"] == {}
