"""
Inventory workflow eval: how well inventory understands shop owners, where it breaks, and whether that changed.

    python -m evals.inventory_eval                             # every case set
    python -m evals.inventory_eval --previous old/summary.json # adds "vs previous" and the drop check

Needs Postgres with the shop dataset (python -m workflows.inventory.setup_db --dataset ...; python -m data.unify);
evals/inventory_dataset.tar.xz is that dataset, which .github/workflows/inventory-eval.yml loads in CI.
No LLM calls by default: stock answers and search come from the database, bill readings are replayed from the pack.

    python -m evals.inventory_eval --sets heldout   # the honest accuracy: messages never used to fix anything
    python -m evals.inventory_eval --live           # bills: read every photo again with Gemini (uses quota)

Case sets:
    evals/inventory_messages.jsonl          stock questions as real shop roles (owner / staff / unknown number)
                                            and dashboard search, in English, Tanglish and Tamil script
    evals/inventory_messages_heldout.jsonl  more of the same, written after the fixes; never fix code against it
    evals/inventory_bills/bills.jsonl       44 bill photos with ground truth + Gemini's reading (make_bill_pack.py)
    evals/inventory_bill_roles.jsonl        the WhatsApp bill flow as real roles: save, ask, duplicate, CANCEL, UNDO
                                            (in a sandbox: the database is left exactly as it was)

Writes summary.json, report.md and cases.jsonl to --out (default evals/results/inventory), adds the report to the
GitHub job summary when run in Actions (with p50/p95/p99 latency per case group), and exits 1 when a limit in thresholds.json isn't met.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from evals.inventory_eval.scoring import CaseResult, gate, markdown, summarize

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent
UNKNOWN_PHONE = "919999999999"


def load(name: str) -> list[dict]:
    return [json.loads(line) for line in (EVALS / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def shop_phones() -> dict[tuple[str, str], str]:
    """(shop, 'owner'|'staff') -> a phone with that role in that shop (shop members from setup_db)."""
    from workflows.inventory.store import db
    out = {}
    for b, role, phone in db().execute("SELECT m.business_id, m.role, u.phone FROM memberships m JOIN users u "
                                       "USING (user_id) ORDER BY u.phone").fetchall():
        out.setdefault((b, role), phone)
    return out


def names_to_skus(shop: str, names: list[str]) -> list[str]:
    from workflows.inventory.catalog import load_catalog
    by_name = {p.name: p.sku for p in load_catalog(shop).values()}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise ValueError(f"not a {shop} product: {missing} (fix the case)")
    return [by_name[n] for n in names]


def stock_text(shop: str, sku: str) -> str:
    """What the reply must say for this product, straight from the database."""
    from workflows.inventory.store import db
    r = db().execute("SELECT qty_on_hand, unit FROM inventory WHERE merchant_id=%s AND sku=%s", (shop, sku)).fetchone()
    if not r:
        return "not tracked in stock"
    return f"{float(r[0] or 0):g} {r[1] or ''} left".replace("  ", " ")


def run_message(case: dict, phones: dict) -> CaseResult:
    from workflows.inventory import ask
    from workflows.inventory.catalog import load_catalog
    shop, exp = case["shop"], case["expected"]
    r = CaseResult(case["id"], case.get("group") or exp.get("kind") or exp["route"], case["lang"], shop, case["text"])
    phone = UNKNOWN_PHONE if case["as"] == "unknown" else phones.get((shop, case["as"]))
    if not phone:
        r.error = f"no {case['as']} in {shop} - load the shop dataset (setup_db)"
        return r
    t0 = time.perf_counter()
    try:
        taken = ask.wants(phone, case["text"])
        reply = (ask.answer(phone, case["text"]) or "") if taken else ""
    except Exception as e:  # a crash is a failure of this case, not of the run
        r.error = f"{type(e).__name__}: {e}"
        return r
    r.latency_s, r.reply = time.perf_counter() - t0, reply
    route = "inventory" if taken else "other"
    r.add("route", "route", exp["route"], route, route == exp["route"])
    if exp["route"] != "inventory" or not taken:
        if case["as"] == "unknown":
            r.add("unknown number refused", "access", "nothing", reply or "nothing", not reply)
        return r

    got_kind = ask.kind(case["text"], shop)
    if "kind" in exp:
        r.add("kind", "kind", exp["kind"], got_kind, got_kind == exp["kind"])
    cat = load_catalog(shop)
    if got_kind == "item":
        skus = ask._items(case["text"], shop)[0]
        got = sorted(cat[s].name for s in skus)
        if "items" in exp:
            r.add("items", "items", sorted(exp["items"]), got, set(names_to_skus(shop, exp["items"])) == set(skus))
        if "items_include" in exp:
            want = names_to_skus(shop, exp["items_include"])
            r.add("items include", "items", exp["items_include"], got, all(s in skus for s in want))
        if "items_exclude" in exp:
            bad = names_to_skus(shop, exp["items_exclude"])
            r.add("items exclude", "items", f"none of {exp['items_exclude']}", got, not any(s in skus for s in bad))
        for s in skus[:8]:  # the reply lists up to 8
            want = stock_text(shop, s)
            line = next((ln for ln in reply.splitlines() if ln.startswith(cat[s].name)), "")
            r.add(f"stock of {cat[s].name}", "numbers", want, line or "(not in reply)", want in line)
    if "reply_has" in exp:
        r.add("reply has", "access" if exp.get("kind") == "report" else "kind", exp["reply_has"], reply[:120],
              exp["reply_has"] in reply)
    if "reply_not" in exp:
        r.add("reply must not have", "access", exp["reply_not"], reply[:120], exp["reply_not"] not in reply)
    return r


def run_search(case: dict) -> CaseResult:
    from workflows.inventory.search import search
    exp = case["expected"]
    r = CaseResult(case["id"], "search", case["lang"], case["shop"], case["text"])
    t0 = time.perf_counter()
    try:
        hits = [h["name"] for h in search(case["shop"], case["text"])]
    except Exception as e:
        r.error = f"{type(e).__name__}: {e}"
        return r
    r.latency_s, r.reply = time.perf_counter() - t0, " | ".join(hits)
    names_to_skus(case["shop"], [*([exp["first"]] if "first" in exp else []), *exp.get("top", []),
                                 *exp.get("never", [])])       # catches a typo in the case itself
    if "first" in exp:
        r.add("first result", "search", exp["first"], hits[:1], hits[:1] == [exp["first"]])
    if "first_startswith" in exp:
        r.add("first result", "search", exp["first_startswith"] + "...", hits[:1],
              bool(hits) and hits[0].startswith(exp["first_startswith"]))
    for n in exp.get("top", []):
        r.add(f"found {n}", "search", n, hits[:5], n in hits[:5])
    for n in exp.get("never", []):
        r.add(f"not {n}", "search", f"not {n}", hits, n not in hits)
    return r


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(EVALS / "results" / "inventory"))
    ap.add_argument("--previous", help="summary.json of an earlier run, for the comparison and the drop check")
    ap.add_argument("--only", help="run only cases whose id starts with this")
    ap.add_argument("--sets", default="messages,bills",
                    help="which case sets: messages, bills, heldout (comma-separated)")
    ap.add_argument("--live", action="store_true", help="bills: read every photo again with Gemini (uses quota)")
    a = ap.parse_args(argv)

    from workflows.inventory.store import db
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        print("No shop dataset in this database: run python -m workflows.inventory.setup_db --dataset <path>")
        return 2
    sets = set(a.sets.split(","))
    phones = shop_phones()
    results, cases = [], []
    if "messages" in sets:
        msgs = [c for c in load("inventory_messages.jsonl") if not a.only or c["id"].startswith(a.only)]
        cases += msgs
        results += [run_search(c) if c.get("type") == "search" else run_message(c, phones) for c in msgs]
    if "heldout" in sets:   # written after the fixes and never tuned on: the honest accuracy (don't fix against it)
        held = [c for c in load("inventory_messages_heldout.jsonl") if not a.only or c["id"].startswith(a.only)]
        cases += held
        results += [run_search(c) if c.get("type") == "search" else run_message(c, phones) for c in held]
    if "bills" in sets:
        from evals.inventory_eval.bills import load_bills, run_bill
        bills = [b for b in load_bills() if not a.only or b["id"].startswith(a.only)]
        cases += bills
        results += [run_bill(b, live=a.live) for b in bills]
        import tempfile
        from evals.inventory_eval.bills import load_roles, run_role
        roles = [c for c in load_roles() if not a.only or c["id"].startswith(a.only)]
        cases += roles
        by_id = {b["id"]: b for b in load_bills()}
        with tempfile.TemporaryDirectory() as tmp:       # the roles' photos are "read" from the pack, never Gemini
            results += [run_role(c, by_id, phones, Path(tmp)) for c in roles]

    prev = None
    if a.previous and Path(a.previous).is_file():
        prev = json.loads(Path(a.previous).read_text(encoding="utf-8"))
    summary = summarize(results, {"run_at": datetime.now().isoformat(timespec="seconds"), "cases": len(cases),
                                  "commit": os.getenv("GITHUB_SHA", "")[:7], "live": a.live, "sets": sorted(sets)})
    problems = gate(summary, prev, json.loads((HERE / "thresholds.json").read_text(encoding="utf-8")))
    report = markdown(summary, prev, problems)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    (out / "report.md").write_text(report, encoding="utf-8")
    (out / "cases.jsonl").write_text("\n".join(json.dumps(asdict(r), ensure_ascii=False, default=str)
                                               for r in results) + "\n", encoding="utf-8")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report)
    print(report)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
