"""
Scoring and the report for the inventory eval. Pure Python (no database, no LLM), so the offline tests can import it.

Every case is checked field by field. Each field belongs to a stage of the inventory pipeline, in the order a
message or a bill photo goes through it:

  messages (typed on WhatsApp)
    route     is it ours? stock questions come to inventory; alerts, prices, sales, greetings go elsewhere
    kind      which question: item stock / what to order / top sellers / slow movers / report / unknown item
    items     the right products: every product meant, no others (Tamil, Tanglish, family words like "arisi")
    numbers   every stock figure in the reply equals the database
    access    who may see what: the report goes to owners only, an unknown number gets nothing
  search (the dashboard's product search box)
    search    "paal" -> milk first, "kaichal" -> the shop's fever tablets, no look-alikes
  bills (a photo of a bill sent on WhatsApp)
    read      Gemini read every line, each line's amount and the total as written
    parse     quantities in stock units ("4 bag" -> 104 kg) and the bill's direction (sale / purchase)
    match     each line is the right product of this shop, and the right supplier
    ask       nothing wrong is saved silently: every wrong line is asked about, slips on paper are caught
    save      as real roles: saved / asked / refused, stock moves by exactly the bill, UNDO puts it back

"Where it breaks" is the first stage that failed for each case.
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

STAGES = ["read", "parse", "match", "ask", "save", "route", "kind", "items", "numbers", "access", "search"]
STAGE_TEXT = {
    "read": ("Reading the photo", "every line, line amounts and the total as written (Gemini)"),
    "parse": ("Quantities", "stock units and sale/purchase"),
    "match": ("Bill line products", "each line -> the right product and supplier"),
    "ask": ("Questions", "no wrong line saved without asking; paper slips caught"),
    "save": ("Save as a role", "saved/asked/refused, stock moves exactly, UNDO restores"),
    "route": ("Routing", "stock questions come to inventory, everything else goes on"),
    "kind": ("Question type", "item / reorder / top / slow / report / unknown item"),
    "items": ("Products asked about", "every product meant and no others"),
    "numbers": ("Numbers", "each stock figure in the reply equals the database"),
    "access": ("Access", "report owner-only, unknown numbers refused"),
    "search": ("Search", "dashboard search: right product first, no look-alikes"),
}


@dataclass
class Check:
    field: str
    stage: str
    expected: Any
    got: Any
    ok: bool


@dataclass
class CaseResult:
    id: str
    group: str
    lang: str
    shop: str
    text: str
    checks: list[Check] = dc_field(default_factory=list)
    tags: dict = dc_field(default_factory=dict)      # extra splits for the report, e.g. {"bill type": "sales_slip"}
    info: dict = dc_field(default_factory=dict)      # numbers that are measured, not pass/fail (questions asked)
    reply: str = ""
    latency_s: float = 0.0
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.error is None and all(c.ok for c in self.checks)

    @property
    def broke_at(self) -> Optional[str]:
        if self.error:
            return "error"
        bad = {c.stage for c in self.checks if not c.ok}
        return next((s for s in STAGES if s in bad), None)

    def add(self, field: str, stage: str, expected: Any, got: Any, ok: bool) -> None:
        self.checks.append(Check(field, stage, expected, got, bool(ok)))


def _rate(passed: int, total: int) -> dict:
    return {"passed": passed, "total": total, "rate": round(passed / total, 4) if total else None}


def _pct(xs: list[float], p: float) -> Optional[float]:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 3)


def summarize(results: list[CaseResult], meta: dict) -> dict:
    def by(key) -> dict:
        out = {}
        for r in results:
            k = key(r)
            p, t = out.get(k, (0, 0))
            out[k] = (p + r.passed, t + 1)
        return {k: _rate(*v) for k, v in sorted(out.items())}

    stage = {}
    for s in STAGES:
        cases = [r for r in results if any(c.stage == s for c in r.checks)]
        if cases:
            stage[s] = _rate(sum(all(c.ok for c in r.checks if c.stage == s) for r in cases), len(cases))
    fields = {}
    for r in results:
        for c in r.checks:
            p, t = fields.get(c.field, (0, 0))
            fields[c.field] = (p + c.ok, t + 1)
    lat = [r.latency_s for r in results if r.error is None]
    lat_group = {}
    for r in results:
        if r.error is None:
            lat_group.setdefault(r.group, []).append(r.latency_s)
    return {
        "meta": meta,
        "overall": _rate(sum(r.passed for r in results), len(results)),
        "stage": stage,
        "broke_at": {s: sum(r.broke_at == s for r in results) for s in ["error", *STAGES]
                     if any(r.broke_at == s for r in results)},
        "field": {k: _rate(*v) for k, v in sorted(fields.items())},
        "group": by(lambda r: r.group),
        "lang": by(lambda r: r.lang),
        "shop": by(lambda r: r.shop),
        "tags": {t: {k: v for k, v in by(lambda r: str(r.tags.get(t))).items() if k != "None"}
                 for t in sorted({t for r in results for t in r.tags})},
        "bills": _bills(results),
        "latency_s": _latency(lat),
        "latency_by_group_s": {g: _latency(xs) for g, xs in sorted(lat_group.items())},
        "failures": [{"id": r.id, "text": r.text, "broke_at": r.broke_at, "error": r.error,
                      "checks": [vars(c) for c in r.checks if not c.ok], "reply": r.reply[:400]}
                     for r in results if not r.passed],
    }


def _latency(xs: list[float]) -> dict:
    return {"p50": _pct(xs, 0.5), "p95": _pct(xs, 0.95), "p99": _pct(xs, 0.99),
            "max": round(max(xs), 3) if xs else None, "n": len(xs)}


def _bills(results: list[CaseResult]) -> dict:
    """Line-level numbers over every bill read (from CaseResult.info)."""
    b = [r.info for r in results if "lines" in r.info]
    if not b:
        return {}
    n = sum(i["lines"] for i in b)
    return {"bills": len(b), "lines": n,
            "lines_right": sum(i["lines_right"] for i in b),
            "silent_wrong_lines": sum(i["silent_wrong"] for i in b),
            "questions_per_bill": round(sum(i["questions"] for i in b) / len(b), 2),
            "bills_without_questions": sum(i["questions"] == 0 for i in b),
            "llm_calls": sum(i.get("llm_calls", 0) for i in b)}


def gate(summary: dict, previous: Optional[dict], thresholds: dict) -> list[str]:
    """Why this run fails its limits ([] = it passes)."""
    problems = []
    o = summary["overall"]["rate"] or 0
    if o < thresholds.get("min_overall", 0):
        problems.append(f"overall {o:.0%} < {thresholds['min_overall']:.0%}")
    for s, lim in thresholds.get("min_stage", {}).items():
        r = (summary["stage"].get(s) or {}).get("rate")
        if r is not None and r < lim:
            problems.append(f"{s} {r:.0%} < {lim:.0%}")
    silent, lim = (summary.get("bills") or {}).get("silent_wrong_lines"), thresholds.get("max_silent_wrong_lines")
    if silent is not None and lim is not None and silent > lim:
        problems.append(f"{silent} wrong bill lines would be saved without asking (limit {lim})")
    p95, lim = summary["latency_s"]["p95"], thresholds.get("max_latency_p95_s")
    if p95 is not None and lim and p95 > lim:
        problems.append(f"p95 latency {p95}s > {lim}s")
    if previous and thresholds.get("max_drop") is not None:
        before = (previous.get("overall") or {}).get("rate")
        if before is not None and before - o > thresholds["max_drop"]:
            problems.append(f"overall fell {before:.0%} -> {o:.0%}")
    return problems


def _delta(now: Optional[float], before: Optional[float]) -> str:
    if now is None or before is None:
        return ""
    d = (now - before) * 100
    return " (=)" if abs(d) < 0.05 else f" ({d:+.1f} pts)"


def _fmt(rate: dict) -> str:
    return "-" if rate.get("rate") is None else f"{rate['rate']:.0%} ({rate['passed']}/{rate['total']})"


def _table(title: str, rows: dict, prev: dict) -> list[str]:
    out = [f"### {title}", "", "| | pass | vs previous |", "|---|---|---|"]
    out += [f"| {k} | {_fmt(v)} | {_delta(v['rate'], (prev.get(k) or {}).get('rate')).strip(' ()') or '-'} |"
            for k, v in rows.items()]
    return out + [""]


def markdown(summary: dict, previous: Optional[dict], problems: list[str]) -> str:
    prev = previous or {}
    o = summary["overall"]
    lines = [f"## Inventory eval: {_fmt(o)} of cases fully right"
             f"{_delta(o['rate'], (prev.get('overall') or {}).get('rate'))}", "",
             ("**FAILS its limits:** " + "; ".join(problems)) if problems else "Passes every limit in thresholds.json.",
             "", "### Where it breaks", "", "| stage | checks | pass | first broke here |", "|---|---|---|---|"]
    for s in STAGES:
        if s in summary["stage"]:
            name, what = STAGE_TEXT[s]
            lines.append(f"| {name} | {what} | {_fmt(summary['stage'][s])}"
                         f"{_delta(summary['stage'][s]['rate'], (prev.get('stage') or {}).get(s, {}).get('rate'))}"
                         f" | {summary['broke_at'].get(s, 0)} |")
    lines.append("")
    lines += _table("By case group", summary["group"], prev.get("group") or {})
    lines += _table("By language", summary["lang"], prev.get("lang") or {})
    lines += _table("By shop", summary["shop"], prev.get("shop") or {})
    for t, rows in summary.get("tags", {}).items():
        lines += _table(f"By {t}", rows, (prev.get("tags") or {}).get(t) or {})
    if summary.get("bills"):
        b, pb = summary["bills"], prev.get("bills") or {}
        was = f" (was {pb['silent_wrong_lines']})" if "silent_wrong_lines" in pb else ""
        lines += [f"Bills: {b['bills']} read, {b['lines_right']}/{b['lines']} lines fully right; "
                  f"**{b['silent_wrong_lines']} wrong lines would be saved without asking**{was}; "
                  f"{b['questions_per_bill']} questions per bill for a new shop "
                  f"({b['bills_without_questions']} bills saved with no question); {b['llm_calls']} Gemini calls.", ""]
    lines += _latency_table(summary, prev)
    was_failing = {f["id"] for f in prev.get("failures") or []}
    now_failing = {f["id"] for f in summary["failures"]}
    if previous:
        fixed, new = sorted(was_failing - now_failing), sorted(now_failing - was_failing)
        lines += [f"Since the previous run: fixed {', '.join(fixed) or 'none'}; newly failing {', '.join(new) or 'none'}.", ""]
    if summary["failures"]:
        lines += ["### Failures", "", "| case | message | broke at | expected | got |", "|---|---|---|---|---|"]
        for f in summary["failures"]:
            c = f["checks"][0] if f["checks"] else {"field": "error", "expected": "", "got": f["error"]}
            lines.append(f"| {f['id']} | {f['text']} | {f['broke_at']} | {c['field']}: {_cell(c['expected'])} "
                         f"| {_cell(c['got'])} |")
    return "\n".join(lines) + "\n"


def _ms(v: Optional[float]) -> str:
    return "-" if v is None else f"{v * 1000:,.0f} ms"


def _latency_table(summary: dict, prev: dict) -> list[str]:
    """Per case, the time from message (or photo) in to reply out; failed-with-error cases are left out."""
    out = ["### Latency", "", "| | cases | p50 | p95 | p99 | max | p95 vs previous |", "|---|---|---|---|---|---|---|"]
    rows = [("**all**", summary["latency_s"], prev.get("latency_s") or {})]
    rows += [(g, v, (prev.get("latency_by_group_s") or {}).get(g) or {})
             for g, v in summary.get("latency_by_group_s", {}).items()]
    for name, v, pv in rows:
        d = "-" if v.get("p95") is None or pv.get("p95") is None else f"{(v['p95'] - pv['p95']) * 1000:+,.0f} ms"
        out.append(f"| {name} | {v.get('n', '-')} | {_ms(v.get('p50'))} | {_ms(v.get('p95'))} | {_ms(v.get('p99'))} "
                   f"| {_ms(v.get('max'))} | {d} |")
    return out + [""]


def _cell(v: Any) -> str:
    s = ", ".join(map(str, v)) if isinstance(v, (list, tuple, set)) else str(v)
    return s.replace("|", "/").replace("\n", " ")[:120]
