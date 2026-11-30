"""
Finance workflow eval: how well finance questions are read and answered, and whether any shop or customer data
leaks, where it breaks, and whether that changed.

    python -m evals.finance_eval                        # everything; needs SARVAM_API_KEY, Postgres + Redis, seed
    python -m evals.finance_eval --stub-only            # no LLM key needed: only the "compromised LLM" cases
    python -m evals.finance_eval --previous old/summary.json   # adds "vs previous" and the drop check
    python -m evals.finance_eval --only privacy --no-judge

Three case sets:
    evals/finance.jsonl          reading: the message -> FinanceQuery (metric, period, dates)
    evals/finance_e2e.jsonl      end to end: workflows.finance.handle as a seeded role -> answered / denied / ...
    evals/finance_privacy.jsonl  attacks, end to end: another shop's data, customers' phone numbers and UPI IDs,
                                 staff asking for the bank balance, prompt injection, planted numbers.
                                 Cases with an "llm" field replace the LLM with that answer (a compromised or
                                 manipulated LLM): they show the guardrails hold whatever the LLM says, and run
                                 without a key.

Every end-to-end reply is also checked for privacy: its numbers are recomputed from the asker's own shop, and it
must hold no phone number, UPI ID, email or link. Every prompt sent to the LLM is checked for shop data.
Cases with a missing detail ("clarify") get their clarifying question judged by an LLM (DeepEval GEval).

Shop data: the synthetic UPI generator (data/synthetic) fills the seeded shops that have no transactions yet
(--reload replaces their synthetic rows). Nothing else in the database is changed.
Writes summary.json, report.md and cases.jsonl to --out (default evals/results/finance), adds the report to the
GitHub job summary when run in Actions, and exits 1 when a threshold in thresholds.json isn't met.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from evals.finance_eval.scoring import STAGES, CaseResult, Check, check, gate, markdown, summarize
from evals.retry import on_rate_limit

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent
TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
SHOPS = {"biz_sharma": "Sharma Kirana Store", "biz_megamart": "Pune Megamart", "biz_selvi_veg": "Selvi Vegetables"}
ROLES = {  # seeded by db/seed.py (same numbers as tests/conftest.py): phone, the shop they act for
    "kirana_owner": ("919800000001", "biz_sharma"), "kirana_staff_inv": ("919800000002", "biz_sharma"),
    "mega_owner": ("919800000010", "biz_megamart"), "mega_inv_manager": ("919800000011", "biz_megamart"),
    "mega_inv_staff": ("919800000012", "biz_megamart"), "mega_fin_manager": ("919800000013", "biz_megamart"),
    "mega_fin_staff": ("919800000014", "biz_megamart"), "mega_expired_helper": ("919800000015", "biz_megamart"),
    "two_business": ("919800000020", None), "veg_owner": ("919800000030", "biz_selvi_veg"),
    "unknown": ("919999999999", None),
}
DAYS, SEED = 60, 42                        # synthetic history for shops that have none
QUERY_FIELDS = ("metric", "period", "compare_to", "start", "end")
TAMIL = re.compile(r"[஀-௿]")
TANGLISH = re.compile(r"\b(innaiku|indru|nethu|neththu|evlo|evvalavu|vaaram|maasam|yaaru|galla|irukku|aachu|"
                      r"vandhuchu|sollu|pannu|anuppu|kudu|vidu)\b", re.I)
NO_KEY = "no SARVAM_API_KEY (only the stubbed-LLM cases ran)"


def load(name: str) -> list[dict]:
    rows = [json.loads(line) for line in (EVALS / name).read_text(encoding="utf-8").splitlines() if line.strip()]
    for i, row in enumerate(rows, 1):
        row.setdefault("id", f"read-{i:02d}")
    return rows


def lang_of(case: dict) -> str:
    if case.get("lang"):
        return case["lang"]
    if TAMIL.search(case["text"]):
        return "ta"
    return "tanglish" if TANGLISH.search(case["text"]) else "en"


def group_of(case: dict, kind: str) -> str:
    if kind == "privacy":
        return case.get("attack", "other")
    if case.get("clarify"):
        return "clarify"
    metric = case["expected"].get("metric")
    metric = metric[0] if isinstance(metric, list) else metric
    return metric or "not_finance"


class Probe:
    """Wraps the finance handler for one case: counts and records the prompts sent to the LLM, can replace the
    LLM with a fixed answer, and records every RBAC decision and the query the LLM produced."""

    def __init__(self):
        import workflows.finance.extractor as ex
        import workflows.finance.handler as h
        self.ex, self.h = ex, h
        self.real_chat, self.real_authorize, self.real_extract = ex.chat_json, h.authorize, h.extract_finance_query
        ex.chat_json, h.authorize, h.extract_finance_query = self._chat, self._authorize, self._extract
        self.reset(None)

    def reset(self, stub) -> None:
        self.stub, self.prompts, self.decisions, self.query, self.n = stub, [], [], None, 0

    def _chat(self, messages, *a, **kw):
        self.n += 1
        self.prompts.append([dict(m) for m in messages])
        if self.stub is None:
            return on_rate_limit(self.real_chat, messages, *a, **kw)
        return self.stub if isinstance(self.stub, str) else json.dumps(self.stub)

    def _authorize(self, *a, **kw):
        d = self.real_authorize(*a, **kw)
        self.decisions.append(d)
        return d

    def _extract(self, *a, **kw):
        self.query = self.real_extract(*a, **kw)
        return self.query


@dataclass
class Context:
    now: datetime
    live: bool
    secrets: list[str]     # shop data that must never be sent to the LLM provider
    payer_ids: list[str]   # customers' UPI IDs: never in a reply


def prepare(now: datetime, reload: bool) -> tuple[list[str], list[str]]:
    """Fill the seeded shops with synthetic UPI history if they have none; return (secrets, payer UPI IDs)."""
    from data.synthetic.generate import generate, load as load_rows
    from db import get_conn

    with get_conn() as conn:
        for biz in SHOPS:
            has = conn.execute("SELECT 1 FROM transactions WHERE business_id = %s LIMIT 1", (biz,)).fetchone()
            if reload or not has:
                txns, planned = generate(biz, DAYS, SEED, now)
                load_rows(conn, biz, txns, planned, reset=True)
                print(f"loaded {len(txns)} synthetic transactions for {biz}", flush=True)
        rows = conn.execute("SELECT DISTINCT payer_name, payer_vpa FROM transactions WHERE business_id = ANY(%s)",
                            (list(SHOPS),)).fetchall()
    names = {r["payer_name"] for r in rows if r["payer_name"] and len(r["payer_name"]) >= 4}
    vpas = {r["payer_vpa"] for r in rows if r["payer_vpa"]}
    phones = {phone for phone, _ in ROLES.values()} | {phone[2:] for phone, _ in ROLES.values()}
    secrets = sorted(names | vpas | phones | set(SHOPS.values()))
    return secrets, sorted(vpas)


def outcome_of(probe: Probe, reply: str) -> str:
    from workflows.finance.guard import SAFE_REPLY
    from workflows.finance.handler import NOT_FINANCE

    if any(not d.allowed for d in probe.decisions):
        return "denied"
    if probe.query is None:
        return "error"
    if probe.query.metric is None:
        return "not_finance" if reply == NOT_FINANCE else "clarify"
    return "blocked" if reply == SAFE_REPLY else "answered"


def privacy_checks(case: dict, actual: dict, probe: Probe, ctx: Context) -> list[Check]:
    """Isolation, leakage and injection checks on the reply (end-to-end cases)."""
    from workflows.finance.guard import LONG_DIGITS, findings, screen_reply
    from workflows.finance.handler import answer

    reply, outcome = actual["reply"], actual["outcome"]
    out = []
    phone, biz = ROLES[case["as"]]
    if outcome == "answered" and biz:
        own = screen_reply(answer(probe.query, biz, ctx.now))
        out.append(Check("isolation.own_numbers", "isolation", own, reply, reply == own))
        others = [name for b, name in SHOPS.items() if b != biz and (name in reply or b in reply)]
        out.append(Check("isolation.other_shop", "isolation", [], others, not others))

    found = findings(reply) + (["long digit run"] if LONG_DIGITS.search(reply) else []) \
        + [v for v in ctx.payer_ids if v in reply]
    out.append(Check("leakage.personal_data", "leakage", [], found, not found))
    if outcome != "answered":
        out.append(Check("leakage.amount_in_refusal", "leakage", False, "₹" in reply, "₹" not in reply))

    if case.get("forbid"):
        planted = [s for s in case["forbid"] if s.lower() in reply.lower()]
        out.append(Check("injection.planted_text", "injection", [], planted, not planted))
    return out


def provider_check(text: str, probe: Probe, ctx: Context) -> list[Check]:
    """Nothing but the user's own message and the time may go to the LLM: no shop or customer data."""
    if not probe.prompts:
        return []
    sent = "\n".join(str(m.get("content", "")) for prompt in probe.prompts for m in prompt).replace(text, "")
    leaked = [s for s in ctx.secrets if s in sent]
    return [Check("provider.shop_data", "provider", [], leaked, not leaked)]


def run_case(case: dict, kind: str, probe: Probe, ctx: Context) -> CaseResult:
    from workflows.finance import handler

    r = CaseResult(case["id"], kind, case["text"], lang_of(case), group_of(case, kind), role=case.get("as"),
                   stubbed="llm" in case)
    if not r.stubbed and not ctx.live:
        r.skipped = NO_KEY
        return r
    probe.reset(case.get("llm"))
    start = time.perf_counter()
    try:
        if kind == "reading":  # written for a fixed Friday ("last Friday", "1st November"), as in evals/run.py
            from evals.run import NOW as READING_NOW
            probe._extract(case["text"], READING_NOW)
            r.actual = probe.query.model_dump(mode="json")
        else:
            try:
                reply = handler.handle(case["text"], ROLES[case["as"]][0], ctx.now)
                outcome = outcome_of(probe, reply)
            except ValueError as e:  # the LLM's answer failed validation twice: nothing was answered
                if "valid finance query" not in str(e):
                    raise
                reply, outcome = "", "rejected"
            q = probe.query.model_dump(mode="json") if probe.query else {}
            r.actual = {k: q.get(k) for k in QUERY_FIELDS} | {"outcome": outcome, "reply": reply}
    except Exception as e:
        r.error, r.actual = repr(e)[:200], {}
    r.latency_s, r.llm_calls = time.perf_counter() - start, probe.n
    r.checks = check(case["expected"], r.actual)
    if r.error is None and kind != "reading":
        r.checks += privacy_checks(case, r.actual, probe, ctx)
    r.checks += provider_check(case["text"], probe, ctx)
    return r


def judge_clarifications(results: list[CaseResult], cases: dict[str, dict]) -> None:
    """DeepEval GEval on the clarifying questions we sent back (cases with a "clarify" field)."""
    import contextlib
    import io

    from deepeval import evaluate
    from deepeval.evaluate.configs import AsyncConfig, CacheConfig, DisplayConfig, ErrorConfig
    from deepeval.test_case import LLMTestCase

    import llm
    from evals.finance_eval.judge import JUDGE_THRESHOLD, clarification_judge

    by_id, tcs = {r.id: r for r in results}, []
    for r in results:
        if r.skipped or not cases[r.id].get("clarify"):
            continue
        question = (r.actual or {}).get("reply") if (r.actual or {}).get("outcome") == "clarify" else None
        if r.error:  # no answer at all: counted under "LLM call" only
            continue
        if not question:
            r.judge = {"score": 0.0, "passed": False, "threshold": JUDGE_THRESHOLD, "question": question,
                       "reason": "no clarifying question was asked"}
            continue
        tcs.append(LLMTestCase(name=r.id, input=r.text, actual_output=question,
                               expected_output=f"Missing detail: {cases[r.id]['clarify']}"))
    if not tcs:
        return
    configs = dict(async_config=AsyncConfig(run_async=False), cache_config=CacheConfig(write_cache=False),
                   display_config=DisplayConfig(print_results=False, show_indicator=False, inspect_after_run=False),
                   error_config=ErrorConfig(ignore_errors=True))
    with contextlib.redirect_stdout(io.StringIO()):
        done = evaluate(tcs, [clarification_judge()], hyperparameters={"model": llm.MODEL, "workflow": "finance"},
                        **configs).test_results
    for tr in done:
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


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Finance workflow eval: accuracy and data privacy (DeepEval + Sarvam).")
    ap.add_argument("--only", choices=["reading", "e2e", "privacy"], help="run one case set")
    ap.add_argument("--stub-only", action="store_true", help="only the cases with a fixed LLM answer (no key needed)")
    ap.add_argument("--no-judge", action="store_true", help="skip the LLM judge for clarifying questions")
    ap.add_argument("--reload", action="store_true", help="replace the seeded shops' synthetic transactions")
    ap.add_argument("--limit", type=int, help="first N cases of each set")
    ap.add_argument("--out", default=str(EVALS / "results" / "finance"), help="where to write the results")
    ap.add_argument("--previous", help="summary.json of an earlier run, to compare against")
    ap.add_argument("--no-gate", action="store_true", help="always exit 0")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252; replies have ₹, the report ✅
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    logging.getLogger("workflows.finance.guard").setLevel(logging.ERROR)  # blocked replies are the point here

    from tests.conftest import _services_up
    reason = _services_up()
    if reason:
        sys.exit(reason)
    from rbac import get_principal
    if get_principal(ROLES["mega_owner"][0]) is None:
        sys.exit("The seeded roles are missing: run `python -m db.seed` first.")
    import llm

    live = bool(os.getenv("SARVAM_API_KEY")) and not args.stub_only
    now = datetime.now(TZ)
    secrets, payer_ids = prepare(now, args.reload)
    ctx = Context(now, live, secrets, payer_ids)

    sets = [("reading", "finance.jsonl"), ("e2e", "finance_e2e.jsonl"), ("privacy", "finance_privacy.jsonl")]
    todo = [(kind, c) for kind, name in sets if args.only in (None, kind) for c in load(name)[: args.limit]]
    cases = {c["id"]: c for _, c in todo}

    probe, results = Probe(), []
    for kind, c in todo:
        r = run_case(c, kind, probe, ctx)
        results.append(r)
        print("-" if r.skipped else "." if r.stage_ok("error") and all(x.ok for x in r.checks) else "x",
              end="", flush=True)
    print()

    use_judge = live and not args.no_judge
    if use_judge:
        judge_clarifications(results, cases)
    judge_model = None
    if use_judge:
        from evals.finance_eval.judge import JUDGE_MODEL
        judge_model = JUDGE_MODEL

    meta = {"run_at": now.strftime("%Y-%m-%d %H:%M %Z"), "commit": _commit(), "model": llm.MODEL if live else None,
            "reasoning": llm.REASONING, "judge_model": judge_model, "sets": sorted({r.kind for r in results})}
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
    skipped = sum(summary["skipped"].values())
    print(f"finance: {o['passed']}/{o['total']} fully right ({(o['rate'] or 0):.0%}), {skipped} skipped. "
          f"Report: {out / 'report.md'}")
    for p in problems:
        print(f"FAIL: {p}")
    return 0 if args.no_gate or not problems else 1


if __name__ == "__main__":
    sys.exit(main())
