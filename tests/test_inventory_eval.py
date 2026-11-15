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


def test_bill_pack_and_role_cases_are_well_formed():
    from evals.inventory_eval.bills import PACK, load_bills, load_roles
    bills = load_bills()
    assert len(bills) >= 40 and len({b["id"] for b in bills}) == len(bills)
    for b in bills:
        assert (PACK / b["photo"]).is_file(), b["id"]
        assert b["truth"]["lines"] and all(ln["sku"] for ln in b["truth"]["lines"]), b["id"]
        assert b["truth"]["direction"] in {"sale", "purchase"} and isinstance(b["reading"], dict), b["id"]
    ids = {b["id"] for b in bills}
    for c in load_roles():
        assert c["bill"] in ids and len(c["steps"]) == len(c["expected"]), c["id"]


def test_bill_lines_pair_by_product_then_name():
    from evals.inventory_eval.bills import align, close
    truth = [{"text": "Poondu", "sku": "K023"}, {"text": "Sugar", "sku": "K009"}]
    lines = [{"written_as": "sugar", "sku": "K009"}, {"written_as": "pundu", "sku": "K030"}]
    pairs = align(truth, lines)
    assert pairs[1][1]["sku"] == "K009" and pairs[0][1]["written_as"] == "pundu"
    assert close(104.0, 104.2) and not close(100, 104) and not close(None, 1)


def test_latency_percentiles_overall_and_by_group():
    results = []
    for i in range(100):                            # 10 ms .. 1000 ms
        r = _case(f"c{i}", ("route", True))
        r.group, r.latency_s = ("search" if i % 2 else "item"), (i + 1) / 100
        results.append(r)
    s = summarize(results, {})
    assert s["latency_s"] == {"p50": 0.51, "p95": 0.95, "p99": 0.99, "max": 1.0, "n": 100}
    assert set(s["latency_by_group_s"]) == {"item", "search"} and s["latency_by_group_s"]["search"]["n"] == 50
    md = markdown(s, None, [])
    assert "| p50 | p95 | p99 |" in md and "| **all** | 100 | 510 ms | 950 ms | 990 ms | 1,000 ms |" in md
