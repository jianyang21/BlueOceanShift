"""
Alert workflow eval: how well the alert pipeline reads messages, where it breaks, and whether that changed.

    python -m evals.alerts_eval                       # everything; needs SARVAM_API_KEY, Postgres + Redis, seed
    python -m evals.alerts_eval --previous old/summary.json   # adds "vs previous" and the drop check
    python -m evals.alerts_eval --only extraction --no-judge  # quick: LLM extraction only

Two case sets:
    evals/alerts.jsonl      extraction: the message -> AlertExtraction, field by field (scoring.py)
    evals/alerts_e2e.jsonl  end to end: process_alert as a seeded role -> created/denied/asked + scope
Cases with a missing detail ("clarify") also get their clarifying question judged by an LLM (DeepEval GEval).

Writes summary.json, report.md and cases.jsonl to --out (default evals/results/alerts), adds the report to the
GitHub job summary when run in Actions, and exits 1 when a threshold in thresholds.json isn't met.
Alerts created by the end-to-end cases are deleted right after each case, so the cases stay independent.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from evals.alerts_eval.scoring import STAGES, CaseResult, check, gate, markdown, summarize
from evals.retry import on_rate_limit

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent
TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
ROLES = {  # seeded by db/seed.py (same numbers as tests/conftest.py)
    "kirana_owner": "919800000001", "kirana_staff_inv": "919800000002",
    "mega_owner": "919800000010", "mega_inv_manager": "919800000011", "mega_inv_staff": "919800000012",
    "mega_fin_manager": "919800000013", "mega_fin_staff": "919800000014",
    "mega_expired_helper": "919800000015", "unknown": "919999999999",
}


def load(name: str) -> list[dict]:
    return [json.loads(line) for line in (EVALS / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def group_of(case: dict) -> str:
    exp = case["expected"]
    if "status" in exp:
        return "e2e"
    if case.get("clarify"):
        return "clarify"
    if exp.get("is_alert") is False:
        return "not_alert"
    return exp.get("rule.alert_type", "other")


class CallCounter:
    """Counts the extractor's LLM calls (2 = the first answer was invalid and the repair retry ran)."""

    def __init__(self):
        import workflows.alerts.extractor as ex
        self.ex, self.real, self.n = ex, ex.chat_json, 0
        ex.chat_json = self._call

    def _call(self, *a, **kw):
        self.n += 1                                        # one call, however many 429 waits it took
        return on_rate_limit(self.real, *a, **kw)


def _with_run_at(actual: dict) -> dict:
    """Adds rule.run_at_time (HH:MM, local) and rule.run_at_day (0 = today, 1 = tomorrow) for one-time reminders."""
    rule = actual.get("rule") or {}
    if rule.get("run_at"):
        at = datetime.fromisoformat(rule["run_at"])
        at = (at if at.tzinfo else at.replace(tzinfo=TZ)).astimezone(TZ)
        rule["run_at_time"], rule["run_at_day"] = f"{at:%H:%M}", (at.date() - datetime.now(TZ).date()).days
    return actual


def run_extraction(case: dict, counter: CallCounter) -> CaseResult:
    from workflows.alerts.extractor import extract_alert
    r = CaseResult(case["id"], "extraction", case["text"], case.get("lang", "en"), group_of(case))
    counter.n, start = 0, time.perf_counter()
    try:
        ext = extract_alert(case["text"])
        r.actual = _with_run_at(ext.model_dump(mode="json"))
    except Exception as e:
        r.error, r.actual = repr(e)[:200], {}
    r.latency_s, r.llm_calls = time.perf_counter() - start, counter.n
    r.checks = check(case["expected"], r.actual)
    return r


def run_e2e(case: dict, counter: CallCounter, created: list[str]) -> CaseResult:
    from workflows.alerts import process_alert
    r = CaseResult(case["id"], "e2e", case["text"], case.get("lang", "en"), "e2e", role=case["as"])
    counter.n, start = 0, time.perf_counter()
    try:
        out = process_alert(case["text"], phone=ROLES[case["as"]])
        if out.alert_id and out.status == "created":
            # Deleted at once: a later case asking for the same alert would otherwise get "exists".
            _cleanup([out.alert_id])
        scope = out.decision.scope.value if out.status == "created" and out.decision else None
        r.actual = {"status": out.status, "scope": scope, "message": out.message}
    except Exception as e:
        r.error, r.actual = repr(e)[:200], {}
    r.latency_s, r.llm_calls = time.perf_counter() - start, counter.n
    r.checks = check(case["expected"], r.actual)
    return r


def deepeval_scores(results: list[CaseResult], cases: dict[str, dict], use_judge: bool) -> None:
    """Runs the DeepEval metrics: one deterministic metric per stage, and GEval on clarifying questions.
    Stage metrics are checked against scoring.py's own verdict; the judge result is stored on the case."""
    from deepeval import evaluate
    from deepeval.evaluate.configs import AsyncConfig, CacheConfig, DisplayConfig, ErrorConfig
    from deepeval.test_case import LLMTestCase

    import llm
    from evals.alerts_eval.deepeval_metrics import JUDGE_THRESHOLD, StageMetric, clarification_judge

    configs = dict(async_config=AsyncConfig(run_async=False), cache_config=CacheConfig(write_cache=False),
                   display_config=DisplayConfig(print_results=False, show_indicator=False, inspect_after_run=False),
                   error_config=ErrorConfig(ignore_errors=True))
    by_id = {r.id: r for r in results}
    hyper = {"model": llm.MODEL, "reasoning": llm.REASONING, "workflow": "alerts"}

    def run(tcs, metrics):
        with contextlib.redirect_stdout(io.StringIO()):  # DeepEval prints banners per run; the report says it all
            return evaluate(tcs, metrics, hyperparameters=hyper, **configs).test_results

    for stage in ("intent", "routing", "rule", "outcome"):
        tcs = [LLMTestCase(name=r.id, input=r.text, actual_output=json.dumps(r.actual),
                           expected_output=json.dumps(cases[r.id]["expected"]),
                           metadata={"expected": cases[r.id]["expected"], "error": r.error})
               for r in results if r.stage_ok(stage) is not None]
        if not tcs:
            continue
        for tr in run(tcs, [StageMetric(stage)]):
            mine = by_id[tr.name].stage_ok(stage)
            if bool(tr.success) != bool(mine):  # both read the same checks; a mismatch is a bug in the eval
                raise RuntimeError(f"{tr.name}: DeepEval says {tr.success} for {stage}, scoring says {mine}")

    if not use_judge:
        return
    asked = [r for r in results if cases[r.id].get("clarify")]
    tcs = []
    for r in asked:
        question = (r.actual or {}).get("clarification")
        if r.error:  # no answer at all: counted under "LLM call" only
            continue
        if not question:  # nothing to judge: no question was asked
            r.judge = {"score": 0.0, "passed": False, "threshold": JUDGE_THRESHOLD, "question": question,
                       "reason": "no clarifying question was asked"}
            continue
        tcs.append(LLMTestCase(name=r.id, input=r.text, actual_output=question,
                               expected_output=f"Missing detail: {cases[r.id]['clarify']}"))
    if tcs:
        for tr in run(tcs, [clarification_judge()]):
            md = tr.metrics_data[0]
            by_id[tr.name].judge = {"score": md.score or 0.0, "passed": bool(md.success), "threshold": md.threshold,
                                    "question": tr.actual_output, "reason": md.error or md.reason}


def _commit() -> str:
    sha = os.getenv("GITHUB_SHA")
    if sha:
        return sha[:7]
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def _cleanup(alert_ids: list[str]) -> None:
    if not alert_ids:
        return
    from db import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE alert_id = ANY(%s)", (alert_ids,))


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Alert workflow eval (DeepEval + Sarvam).")
    ap.add_argument("--only", choices=["extraction", "e2e"], help="run one case set")
    ap.add_argument("--no-judge", action="store_true", help="skip the LLM judge for clarifying questions")
    ap.add_argument("--limit", type=int, help="first N cases of each set")
    ap.add_argument("--out", default=str(EVALS / "results" / "alerts"), help="where to write the results")
    ap.add_argument("--previous", help="summary.json of an earlier run, to compare against")
    ap.add_argument("--no-gate", action="store_true", help="always exit 0")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252; the report has ✅ and ▲
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    import llm
    from evals.alerts_eval.deepeval_metrics import JUDGE_MODEL

    extraction = [] if args.only == "e2e" else load("alerts.jsonl")[: args.limit]
    e2e = [] if args.only == "extraction" else load("alerts_e2e.jsonl")[: args.limit]
    cases = {c["id"]: c for c in extraction + e2e}

    counter, created, results = CallCounter(), [], []
    try:
        for c in extraction:
            results.append(run_extraction(c, counter))
            print("." if results[-1].stage_ok("error") and all(x.ok for x in results[-1].checks) else "x",
                  end="", flush=True)
        for c in e2e:
            results.append(run_e2e(c, counter, created))
            print("." if results[-1].stage_ok("error") and all(x.ok for x in results[-1].checks) else "x",
                  end="", flush=True)
        print()
    finally:
        _cleanup(created)

    deepeval_scores(results, cases, use_judge=not args.no_judge)

    meta = {"run_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M %Z"), "commit": _commit(), "model": llm.MODEL,
            "reasoning": llm.REASONING, "judge_model": None if args.no_judge else JUDGE_MODEL,
            "sets": sorted({r.kind for r in results})}
    summary = summarize(results, meta)
    previous = None
    if args.previous and Path(args.previous).is_file():
        previous = json.loads(Path(args.previous).read_text(encoding="utf-8"))
    thresholds = json.loads((HERE / "thresholds.json").read_text(encoding="utf-8"))
    problems = gate(summary, previous, thresholds)
    summary["gate"] = {"passed": not problems, "problems": problems}
    report = markdown(summary, previous, problems)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    (out / "report.md").write_text(report, encoding="utf-8")
    with open(out / "cases.jsonl", "w", encoding="utf-8") as f:
        for r in results:
            row = asdict(r) | {"passed": r.passed, "broken_at": r.broken_at,
                               "stages": {s: r.stage_ok(s) for s in STAGES}}
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report)

    o = summary["overall"]
    print(f"alerts: {o['passed']}/{o['total']} fully right ({o['rate']:.0%}). Report: {out / 'report.md'}")
    for p in problems:
        print(f"FAIL: {p}")
    return 0 if args.no_gate or not problems else 1


if __name__ == "__main__":
    sys.exit(main())
