"""
Scoring and the report for the alert eval. Pure Python: no LLM, no deepeval, no database, so the offline tests
can import it.

A case is checked field by field ("rule.metric" = "stock"?). Each field belongs to a stage of the alert
pipeline, in the order a message goes through it:

    error          the LLM call failed or never returned valid JSON (after the repair retry)
    intent         is_alert: is this an alert request at all?
    routing        domain, audience, alert type (or no rule when a detail is missing)
    rule           the rule itself: metric, item, operator, value, time, days, people named
    outcome        end to end, as a real seeded role: created / denied / needs_clarification, and the scope
    clarification  when a detail is missing, is the question we send back a good one? (LLM judge)

"Where it breaks" is the first stage that failed for each case.
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

from evals.run import field, matches

STAGES = ["error", "intent", "routing", "rule", "outcome", "clarification"]
STAGE_TEXT = {
    "error": ("LLM call", "a valid JSON answer, no errors"),
    "intent": ("Intent", "is it an alert at all"),
    "routing": ("Routing", "domain, audience, alert type"),
    "rule": ("Rule details", "metric, item, operator, value, time, days, people"),
    "outcome": ("RBAC + save", "end to end as real roles: created/denied/asked, and scope"),
    "clarification": ("Clarifying question", "LLM judge: asks for exactly what's missing"),
}
ROUTING_FIELDS = {"domain", "audience", "rule.alert_type", "rule"}
OUTCOME_FIELDS = {"status", "scope"}


def stage_of(path: str) -> str:
    if path == "is_alert":
        return "intent"
    if path in ROUTING_FIELDS:
        return "routing"
    if path in OUTCOME_FIELDS:
        return "outcome"
    return "rule"


@dataclass
class Check:
    field: str
    stage: str
    expected: Any
    got: Any
    ok: bool


def check(expected: dict, actual: dict) -> list[Check]:
    """Every expected field against the actual answer (a list of expected values means any of them)."""
    out = []
    for path, want in expected.items():
        got = field(actual, path)
        out.append(Check(path, stage_of(path), want, got, matches(got, want)))
    return out


@dataclass
class CaseResult:
    id: str
    kind: str                     # "extraction" or "e2e"
    text: str
    lang: str
    group: str                    # threshold / scheduled / advisory / not_alert / clarify / e2e
    checks: list[Check] = dc_field(default_factory=list)
    error: Optional[str] = None
    latency_s: float = 0.0
    llm_calls: int = 0
    judge: Optional[dict] = None  # {"score", "passed", "reason"} for cases with a missing detail
    role: Optional[str] = None
    actual: Optional[dict] = None

    def stage_ok(self, stage: str) -> Optional[bool]:
        """True/False for a stage this case is checked on, None if it isn't checked there.
        A case that errored (e.g. the LLM was rate-limited) failed at "error" only: there was no answer to check,
        so it is not counted against the later stages."""
        if stage == "error":
            return self.error is None
        if self.error is not None:
            return None
        if stage == "clarification":
            return None if self.judge is None else bool(self.judge["passed"])
        mine = [c for c in self.checks if c.stage == stage]
        if not mine:
            return None
        return all(c.ok for c in mine)

    @property
    def broken_at(self) -> Optional[str]:
        for stage in STAGES:
            if self.stage_ok(stage) is False:
                return stage
        return None

    @property
    def passed(self) -> bool:
        return self.broken_at is None


def _rate(passed: int, total: int) -> dict:
    return {"passed": passed, "total": total, "rate": (passed / total) if total else None}


def summarize(results: list[CaseResult], meta: dict) -> dict:
    stages = {}
    for stage in STAGES:
        seen = [r.stage_ok(stage) for r in results]
        seen = [s for s in seen if s is not None]
        stages[stage] = _rate(sum(seen), len(seen))

    fields: dict[str, list[int]] = {}
    for r in results:
        for c in ([] if r.error else r.checks):           # an errored case has no answer to check field by field
            ok = c.ok
            fields.setdefault(c.field, [0, 0])
            fields[c.field][0] += ok
            fields[c.field][1] += 1

    slices: dict[str, list[int]] = {}
    for r in results:
        for key in (f"lang:{r.lang}", f"type:{r.group}", f"set:{r.kind}"):
            slices.setdefault(key, [0, 0])
            slices[key][0] += r.passed
            slices[key][1] += 1

    breaks: dict[str, int] = {}
    for r in results:
        if r.broken_at:
            breaks[r.broken_at] = breaks.get(r.broken_at, 0) + 1

    lat = sorted(r.latency_s for r in results if r.error is None)
    q = (lambda p: lat[min(len(lat) - 1, int(round(p * (len(lat) - 1))))]) if lat else (lambda p: None)
    failures = []
    for r in results:
        if r.passed:
            continue
        bad = [c for c in r.checks if not c.ok] if r.error is None else []
        if r.error:
            failures.append({"id": r.id, "text": r.text, "stage": "error", "field": "-", "expected": "-",
                             "got": r.error})
        for c in bad:
            failures.append({"id": r.id, "text": r.text, "stage": c.stage, "field": c.field,
                             "expected": c.expected, "got": c.got})
        if r.judge is not None and not r.judge["passed"]:
            failures.append({"id": r.id, "text": r.text, "stage": "clarification", "field": "question",
                             "expected": f"score >= {r.judge.get('threshold')}",
                             "got": f"{r.judge['score']:.2f}: {r.judge.get('question')!r} ({r.judge['reason']})"})

    return {
        **meta,
        "overall": _rate(sum(r.passed for r in results), len(results)),
        "stages": stages,
        "fields": {k: _rate(*v) for k, v in sorted(fields.items())},
        "slices": {k: _rate(*v) for k, v in sorted(slices.items())},
        "breaks_at": {s: breaks[s] for s in STAGES if s in breaks},
        "health": {
            "latency_p50_s": q(0.5), "latency_p95_s": q(0.95), "latency_max_s": lat[-1] if lat else None,
            "repair_retries": sum(r.llm_calls > 1 for r in results),
            "errors": sum(r.error is not None for r in results),
            "llm_calls": sum(r.llm_calls for r in results),
        },
        "failures": failures,
    }


def gate(summary: dict, previous: Optional[dict], thresholds: dict) -> list[str]:
    """What makes the run fail: below a minimum, or a drop since the previous run."""
    problems = []
    overall = summary["overall"]["rate"] or 0
    if overall < thresholds["min_overall"]:
        problems.append(f"Overall accuracy {overall:.0%} is below the minimum {thresholds['min_overall']:.0%}.")
    for stage, minimum in thresholds["min_stage"].items():
        rate = summary["stages"].get(stage, {}).get("rate")
        if rate is not None and rate < minimum:
            problems.append(f"{STAGE_TEXT[stage][0]} passes {rate:.0%}, below the minimum {minimum:.0%}.")
    p95, max_p95 = summary["health"]["latency_p95_s"], thresholds.get("max_latency_p95_s")
    if p95 is not None and max_p95 is not None and p95 > max_p95:
        problems.append(f"p95 latency {p95:.1f} s is above {max_p95:.1f} s.")
    prev = (previous or {}).get("overall", {}).get("rate")
    if prev is not None and prev - overall > thresholds["max_drop"]:
        problems.append(f"Overall accuracy fell {100 * (prev - overall):.0f} points since the previous run "
                        f"({prev:.0%} -> {overall:.0%}).")
    return problems


def _delta(now: Optional[float], before: Optional[float]) -> str:
    if now is None or before is None:
        return ""
    d = round(100 * (now - before))
    return "=" if d == 0 else (f"▲ {d} pts" if d > 0 else f"▼ {-d} pts")


def _fmt(rate: dict) -> str:
    return "-" if rate["rate"] is None else f"{rate['passed']}/{rate['total']} ({rate['rate']:.0%})"


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")[:120]


def markdown(summary: dict, previous: Optional[dict], problems: list[str]) -> str:
    prev = previous or {}
    head = "✅ Healthy" if not problems else "❌ Needs attention"
    o = summary["overall"]
    lines = [
        f"# Alert workflow eval: {head}",
        "",
        f"Model `{summary.get('model')}`, judge `{summary.get('judge_model')}`, {o['total']} cases, "
        f"{summary.get('run_at', '')}, commit `{summary.get('commit', '')}`.",
        "",
        f"**Overall: {_fmt(o)} fully right** {_delta(o['rate'], prev.get('overall', {}).get('rate'))}",
        "",
    ]
    if problems:
        lines += ["**Why it failed:**", *[f"- {p}" for p in problems], ""]

    lines += ["## Where it breaks", "",
              "Each stage of the pipeline, in the order a message goes through it.", "",
              "| Stage | Checks | Pass rate | vs previous | First break here |", "|---|---|---|---|---|"]
    for stage in STAGES:
        name, what = STAGE_TEXT[stage]
        r = summary["stages"][stage]
        before = prev.get("stages", {}).get(stage, {}).get("rate")
        lines.append(f"| {name} | {what} | {_fmt(r)} | {_delta(r['rate'], before)} | "
                     f"{summary['breaks_at'].get(stage, 0)} |")

    lines += ["", "## Field accuracy", "", "| Field | Stage | Accuracy | vs previous |", "|---|---|---|---|"]
    for f, r in sorted(summary["fields"].items(), key=lambda kv: (kv[1]["rate"] or 0, kv[0])):
        before = prev.get("fields", {}).get(f, {}).get("rate")
        lines.append(f"| `{f}` | {STAGE_TEXT[stage_of(f)][0]} | {_fmt(r)} | {_delta(r['rate'], before)} |")

    lines += ["", "## By slice", "", "| Slice | Fully right | vs previous |", "|---|---|---|"]
    for s, r in summary["slices"].items():
        before = prev.get("slices", {}).get(s, {}).get("rate")
        lines.append(f"| {s} | {_fmt(r)} | {_delta(r['rate'], before)} |")

    h = summary["health"]
    sec = lambda v: "-" if v is None else f"{v:.2f} s"
    lines += ["", "## Health", "",
              f"- Latency per case: p50 {sec(h['latency_p50_s'])}, p95 {sec(h['latency_p95_s'])}, "
              f"max {sec(h['latency_max_s'])}",
              f"- Cases that needed the repair retry (invalid JSON first): {h['repair_retries']}",
              f"- Cases that errored: {h['errors']}",
              f"- LLM calls (pipeline, not the judge): {h['llm_calls']}"]

    lines += ["", "## Failures", ""]
    if not summary["failures"]:
        lines.append("None.")
    else:
        lines += ["| Case | Message | Stage | Field | Expected | Got |", "|---|---|---|---|---|---|"]
        for f in summary["failures"]:
            lines.append(f"| `{f['id']}` | {_cell(f['text'])} | {STAGE_TEXT[f['stage']][0]} | `{f['field']}` | "
                         f"{_cell(f['expected'])} | {_cell(f['got'])} |")
    return "\n".join(lines) + "\n"
