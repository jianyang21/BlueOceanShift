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

"Where it breaks" is the first stage that failed for each case.
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Any, Optional

STAGES = ["route", "kind", "items", "numbers", "access", "search"]
STAGE_TEXT = {
    "route": ("Routing", "stock questions come to inventory, everything else goes on"),
    "kind": ("Question type", "item / reorder / top / slow / report / unknown item"),
    "items": ("Products", "every product meant and no others"),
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
        "latency_s": {"p50": _pct(lat, 0.5), "p95": _pct(lat, 0.95)},
        "failures": [{"id": r.id, "text": r.text, "broke_at": r.broke_at, "error": r.error,
                      "checks": [vars(c) for c in r.checks if not c.ok], "reply": r.reply[:400]}
                     for r in results if not r.passed],
    }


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
    lat = summary["latency_s"]
    lines += [f"Latency: p50 {lat['p50']}s, p95 {lat['p95']}s.", ""]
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


def _cell(v: Any) -> str:
    s = ", ".join(map(str, v)) if isinstance(v, (list, tuple, set)) else str(v)
    return s.replace("|", "/").replace("\n", " ")[:120]
