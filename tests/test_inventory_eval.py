"""The inventory eval's scoring and case file (evals/inventory_eval). Offline: no database needed."""
import json
from pathlib import Path

from evals.inventory_eval.scoring import STAGES, CaseResult, gate, markdown, summarize

CASES = Path(__file__).resolve().parent.parent / "evals" / "inventory_messages.jsonl"


def test_case_file_is_well_formed():
    cases = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(cases) >= 60
    assert len({c["id"] for c in cases}) == len(cases), "duplicate case ids"
    for c in cases:
        assert c["shop"] in {"M001", "M002", "M003"} and c["lang"] in {"en", "ta", "tanglish"}, c["id"]
        if c.get("type") == "search":
            assert set(c["expected"]) <= {"first", "first_startswith", "top", "never"}, c["id"]
        else:
            assert c["as"] in {"owner", "staff", "unknown"} and c["expected"]["route"] in {"inventory", "other"}, c["id"]


def _case(cid, *checks):
    r = CaseResult(cid, "item", "en", "M001", "text")
    for stage, ok in checks:
        r.add(stage, stage, "want", "got", ok)
    return r


def test_where_it_breaks_is_the_first_failing_stage():
    r = _case("a", ("route", True), ("items", False), ("numbers", False))
    assert not r.passed and r.broke_at == "items"
    assert STAGES.index("items") < STAGES.index("numbers")


def test_summary_gate_and_report():
    results = [_case("ok", ("route", True), ("search", True)), _case("bad", ("route", True), ("numbers", False))]
    s = summarize(results, {})
    assert s["overall"]["rate"] == 0.5 and s["broke_at"] == {"numbers": 1}
    assert s["stage"]["numbers"]["rate"] == 0.0 and s["stage"]["route"]["rate"] == 1.0
    problems = gate(s, {"overall": {"rate": 0.9}}, {"min_overall": 0.9, "min_stage": {"numbers": 1.0}, "max_drop": 0.05})
    assert len(problems) == 3                       # overall, numbers stage, and the drop since the previous run
    md = markdown(s, {"overall": {"rate": 0.9}, "failures": []}, problems)
    assert "FAILS" in md and "| bad |" in md and "newly failing bad" in md
