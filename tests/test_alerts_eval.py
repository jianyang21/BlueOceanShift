"""Offline: the alert eval's scoring, report and gate (no LLM, no deepeval), and that its case files are sound."""
import json

import pytest

from evals.alerts_eval.__main__ import ROLES, _with_run_at, group_of, load
from evals.alerts_eval.scoring import CaseResult, check, gate, markdown, stage_of, summarize
from workflows.alerts.models import AlertExtraction

THRESHOLDS = {"min_overall": 0.8, "min_stage": {"routing": 0.9}, "max_drop": 0.05, "max_latency_p95_s": 10}


def case(id, expected, actual, error=None, judge=None, kind="extraction"):
    r = CaseResult(id, kind, f"text {id}", "en", "threshold", error=error, judge=judge, latency_s=0.5, llm_calls=1)
    r.actual, r.checks = actual, check(expected, actual)
    return r


def test_fields_belong_to_pipeline_stages():
    assert [stage_of(f) for f in ("is_alert", "domain", "rule", "rule.metric", "status")] == \
           ["intent", "routing", "routing", "rule", "outcome"]


def test_check_reads_dotted_fields_and_any_of_lists():
    actual = {"is_alert": True, "rule": {"operator": "lte", "days_of_week": ["mon"]}}
    checks = check({"rule.operator": ["lt", "lte"], "rule.days_of_week": [["mon"]], "rule.value": 5}, actual)
    assert [c.ok for c in checks] == [True, True, False]


def test_a_case_breaks_at_its_first_failing_stage():
    r = case("x", {"is_alert": True, "domain": "finance", "rule.metric": "sales"},
             {"is_alert": True, "domain": "inventory", "rule": {"metric": "stock"}})
    assert r.broken_at == "routing" and not r.passed
    assert case("e", {"is_alert": True}, {}, error="ValueError").broken_at == "error"
    judged = case("j", {"rule": None}, {"rule": None}, judge={"score": 0.2, "passed": False, "reason": "vague"})
    assert judged.broken_at == "clarification"


def test_summary_counts_stages_fields_and_failures():
    results = [
        case("a", {"is_alert": True, "domain": "finance"}, {"is_alert": True, "domain": "finance"}),
        case("b", {"is_alert": True, "domain": "finance"}, {"is_alert": True, "domain": "general"}),
        case("c", {"is_alert": False}, {"is_alert": False}),
    ]
    s = summarize(results, {"model": "m"})
    assert s["overall"] == {"passed": 2, "total": 3, "rate": 2 / 3}
    assert s["stages"]["routing"]["passed"] == 1 and s["stages"]["routing"]["total"] == 2
    assert s["stages"]["outcome"]["rate"] is None                        # no case checks it
    assert s["breaks_at"] == {"routing": 1}
    assert [(f["id"], f["field"], f["got"]) for f in s["failures"]] == [("b", "domain", "general")]


def test_gate_minimums_and_drop_since_previous():
    results = [case(str(i), {"domain": "finance"}, {"domain": "finance" if i < 9 else "general"}) for i in range(10)]
    s = summarize(results, {})
    assert gate(s, None, THRESHOLDS) == []                                # 90% overall and routing
    problems = gate(s, {"overall": {"rate": 1.0}}, THRESHOLDS)            # was 100%: a 10-point drop
    assert len(problems) == 1 and "fell 10 points" in problems[0]
    worse = summarize(results[:8] + [case("x", {"domain": "a"}, {"domain": "b"})] * 2, {})
    assert any("Routing" in p for p in gate(worse, None, THRESHOLDS))


def test_report_shows_status_stages_and_failures():
    s = summarize([case("b", {"domain": "finance"}, {"domain": "general"})], {"model": "m"})
    md = markdown(s, {"overall": {"rate": 1.0}}, ["Overall accuracy 0% is below the minimum 80%."])
    assert md.startswith("# Alert workflow eval: ❌ Needs attention")
    assert "| Routing |" in md and "▼ 100 pts" in md and "| `b` |" in md


def test_one_time_reminders_get_local_time_and_day():
    from datetime import datetime, timedelta
    from evals.alerts_eval.__main__ import TZ
    at = (datetime.now(TZ) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    out = _with_run_at({"rule": {"run_at": at.isoformat()}})
    assert (out["rule"]["run_at_time"], out["rule"]["run_at_day"]) == ("09:00", 1)


@pytest.mark.parametrize("name", ["alerts.jsonl", "alerts_e2e.jsonl"])
def test_case_files_are_sound(name):
    cases = load(name)
    assert len({c["id"] for c in cases}) == len(cases), "case ids must be unique"
    fields = set(AlertExtraction.model_fields) | {"rule"}
    for c in cases:
        assert c["text"].strip() and c["lang"] in ("en", "tanglish") and group_of(c)
        if name == "alerts_e2e.jsonl":
            assert c["as"] in ROLES and set(c["expected"]) == {"status", "scope"}
        else:
            assert {p.split(".")[0] for p in c["expected"]} <= fields, c["id"]
            assert bool(c.get("clarify")) == (c["expected"].get("rule", "x") is None), c["id"]
            json.dumps(c)
