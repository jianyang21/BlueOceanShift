"""
Bill cases for the inventory eval: photo -> read -> parse -> match -> questions, against the ground truth.

Each bill of evals/inventory_bills/bills.jsonl runs through the real workflow code (bill_flow.analyse) as a NEW
shop (empty correction memory): the hardest case, and the same answer on every run. The reading Gemini gave for
the photo is replayed from the pack; live=True reads the photo again (a Gemini call per bill).

Lines are paired with the truth like the parser benchmark did: same product first, then name, then position.
A line is right when product, quantity (stock units) and amount all match. A wrong line is "silent" when the
owner would not be asked about it before stock changes:
    wrong product           needs an item question on that line
    wrong quantity/amount   needs an amount question on that line, or a total question for the bill
    missing line            needs a total question
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from rapidfuzz import fuzz

from evals.inventory_eval.scoring import CaseResult

PACK = Path(__file__).resolve().parent.parent / "inventory_bills"
SLIP_TYPES = {"total_mismatch", "line_amount_mismatch"}


def load_bills() -> list[dict]:
    f = PACK / "bills.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []


def close(a, b, tol=0.011) -> bool:
    if a is None or b is None:
        return False
    a, b = float(a), float(b)
    return abs(a - b) <= max(0.51 if abs(b) >= 1 else 0.001, tol * abs(b))


def align(truth: list[dict], lines: list[dict]) -> list[tuple[dict, dict | None]]:
    from workflows.inventory.catalog import norm_name
    used, pairs = set(), []
    for gi, g in enumerate(truth):
        best, bj = -1.0, None
        for j, ln in enumerate(lines):
            if j in used:
                continue
            s = (200 if ln["sku"] == g["sku"] else 0) + fuzz.ratio(norm_name(g["text"]), norm_name(ln["written_as"])) \
                - 2 * abs(gi - j)
            if s > best:
                best, bj = s, j
        if bj is not None:
            used.add(bj)
        pairs.append((g, lines[bj] if bj is not None else None))
    return pairs


def run_bill(b: dict, live: bool = False) -> CaseResult:
    from workflows.inventory import vision
    from workflows.inventory.bill_flow import analyse
    from workflows.inventory.catalog import load_catalog
    from workflows.inventory.memory import DictMemory
    t = b["truth"]
    lang = "ta" if any(x["script"] == "ta" for x in t["lines"]) else "en"
    r = CaseResult(b["id"], "bill", lang, b["shop"], f"{b['doc_type']} photo",
                   tags={"bill type": b["doc_type"], "set": "tuned on" if b["tuned"] else "unseen",
                         "writing": "handwritten" if b["handwritten"] else "printed"})
    t0 = time.perf_counter()
    try:
        structured = vision._gemini(PACK / b["photo"], b["shop"]) if live else b["reading"]
        # dup_ok: the dataset's supplier bills are already in the database, so "already entered?" would be asked
        # of each; that check is tested by the role cases, not here
        parsed, qs = analyse(structured, b["shop"], DictMemory(), {"dup_ok": True})
    except Exception as e:
        r.error = f"{type(e).__name__}: {e}"
        return r
    r.latency_s = time.perf_counter() - t0
    cat = load_catalog(b["shop"])
    asked_line = {(q["type"], q.get("line")) for q in qs}
    total_q = any(q["type"] == "total" for q in qs)
    direction_q = any(q["type"] == "direction" for q in qs)
    lines = parsed["lines"]

    # read
    r.add("lines found", "read", len(t["lines"]), len(structured.get("items") or []),
          len(structured.get("items") or []) == len(t["lines"]))
    r.add("total", "read", t["total"], parsed.get("total"), close(parsed.get("total"), t["total"], tol=0))
    # parse
    r.add("sale or purchase", "parse", t["direction"], parsed["direction"],
          parsed["direction"] == t["direction"] or direction_q)
    if t["direction"] == "purchase":
        r.add("supplier", "match", t["supplier_id"], parsed.get("supplier_id") or "(asks)",
              parsed.get("supplier_id") == t["supplier_id"] or (not parsed.get("supplier_id") and direction_q))

    right = silent = 0
    for g, ln in align(t["lines"], lines):
        name = g["text"]
        if ln is None:
            r.add(f"line {name!r} read", "read", "a line", "missing", False)
            silent += not total_q
            continue
        a_ok, q_ok, s_ok = close(ln["amount"], g["amount"]), close(ln["qty"], g["qty"]), ln["sku"] == g["sku"]
        r.add(f"amount {name!r}", "read", g["amount"], ln["amount"], a_ok)
        r.add(f"qty {name!r}", "parse", g["qty"], ln["qty"], q_ok)
        r.add(f"product {name!r}", "match", cat[g["sku"]].name if g["sku"] in cat else g["sku"],
              cat[ln["sku"]].name if ln["sku"] in cat else ln["sku"], s_ok)
        right += a_ok and q_ok and s_ok
        caught_item = ("item", ln["line"]) in asked_line
        caught_num = ("amount", ln["line"]) in asked_line or total_q
        wrong_silently = (not s_ok and not caught_item) or ((not a_ok or not q_ok) and not (caught_num or caught_item))
        if wrong_silently:
            r.add(f"asked about {name!r}", "ask", "a question before saving", "saved silently", False)
        silent += wrong_silently
    r.add("nothing wrong saved silently", "ask", 0, silent, silent == 0)
    if set(t["slips"]) & SLIP_TYPES:
        r.add("paper slip caught", "ask", "an amount/total question",
              [q["type"] for q in qs], any(q["type"] in ("amount", "total") for q in qs))
    r.info = {"lines": len(t["lines"]), "lines_right": right, "silent_wrong": silent, "questions": len(qs),
              "llm_calls": int(live)}
    r.reply = "; ".join(q["text"] for q in qs)[:400]
    return r


# --------------------------------------------------------------------------- #
# Role cases: the whole WhatsApp flow as real shop people (evals/inventory_bill_roles.jsonl)
# --------------------------------------------------------------------------- #
def status_of(reply: str) -> str:
    if reply.startswith("Saved #"):
        return "saved"
    if "Please check" in reply:
        return "asked"
    if "already sent" in reply:
        return "duplicate"
    if reply.startswith("Discarded") or "not saved" in reply:
        return "not saved"
    if "undone. Stock put back" in reply:
        return "undone"
    return "refused"


def _stock(shop: str, skus) -> dict[str, float]:
    from workflows.inventory.store import db
    rows = db().execute("SELECT sku, qty_on_hand FROM inventory WHERE merchant_id=%s AND sku = ANY(%s)",
                        (shop, list(skus))).fetchall()

    return {s: float(q or 0) for s, q in rows}


def _expected_move(truth: dict, before: dict[str, float]) -> dict[str, float]:
    """How the bill should move stock: purchases add, sales take away (never below zero)."""
    out: dict[str, float] = {}
    for ln in truth["lines"]:
        out[ln["sku"]] = out.get(ln["sku"], 0.0) + float(ln["qty"])
    if truth["direction"] == "sale":
        return {s: -min(q, max(before.get(s, 0.0), 0.0)) for s, q in out.items()}
    return out


class _Sandbox:
    """Runs a role case and puts the database back exactly as it was, whatever happened: undoes saved bills,
    deletes the rows they created, restores stock and forgets what the memory learned (like tests do)."""

    def __init__(self, shop: str, skus):
        self.shop, self.skus = shop, list(skus)

    def __enter__(self):
        from workflows.inventory.store import db
        self.first = db().execute("SELECT coalesce(max(extraction_id), 0) FROM bill_extractions").fetchone()[0]
        self.t0 = db().execute("SELECT localtimestamp").fetchone()[0]
        self.last_move = db().execute("SELECT coalesce(max(movement_id), 0) FROM inventory_movements").fetchone()[0]
        self.qty = _stock(self.shop, self.skus)
        self.shortfall = dict(db().execute("SELECT sku, shortfall FROM inventory WHERE merchant_id=%s AND sku = ANY(%s)",
                                           (self.shop, self.skus)).fetchall())
        return self

    def __exit__(self, *exc):
        from workflows.inventory.store import db
        refs = []
        for eid, st, ref in db().execute("SELECT extraction_id, status, ingested_ref FROM bill_extractions "
                                         "WHERE extraction_id > %s", (self.first,)).fetchall():
            if st == "ingested":
                db().execute("SELECT undo_bill(%s)", (eid,))
            if ref:
                refs.append(ref)
        now = _stock(self.shop, self.skus)
        for sku, q in self.qty.items():
            if abs(now.get(sku, q) - q) > 1e-9:
                db().execute("SELECT inv_recalc(%s, %s, %s::numeric)", (self.shop, sku, q - now[sku]))
            db().execute("UPDATE inventory SET shortfall=%s WHERE merchant_id=%s AND sku=%s",
                         (self.shortfall.get(sku) or 0, self.shop, sku))
        for t, col in (("sale_items", "sale_id"), ("sales", "sale_id"), ("purchase_items", "purchase_id"),
                       ("purchases", "purchase_id")):
            db().execute(f"DELETE FROM {t} WHERE {col} = ANY(%s)", (refs,))
        db().execute("DELETE FROM inventory_movements WHERE ref_id = ANY(%s) OR (movement_id > %s AND merchant_id=%s)",
                     (refs, self.last_move, self.shop))
        db().execute("DELETE FROM bill_extractions WHERE extraction_id > %s", (self.first,))
        db().execute("DELETE FROM shop_memory WHERE first_seen >= %s", (self.t0,))
        db().execute("DELETE FROM stock_alerts WHERE created_at >= %s", (self.t0,))
        return False


def load_roles() -> list[dict]:
    f = PACK.parent / "inventory_bill_roles.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]


def run_role(case: dict, bills: dict[str, dict], phones: dict, cache_dir: Path) -> CaseResult:
    import hashlib
    from workflows.inventory import bill_flow, stock_alerts, vision
    b = bills[case["bill"]]
    shop, truth = b["shop"], b["truth"]
    r = CaseResult(case["id"], "bill as a role", case["lang"], shop, f"{case['as']}: " + " -> ".join(case["steps"]),
                   tags={"bill type": b["doc_type"]})
    phone = "919999999999" if case["as"] == "unknown" else phones.get((shop, case["as"]))
    if not phone:
        r.error = f"no {case['as']} in {shop} - load the shop dataset (setup_db)"
        return r
    photo = PACK / b["photo"]
    # the photo's reading comes from the pack, never from Gemini
    real_cache, vision.CACHE = vision.CACHE, cache_dir
    vision.seed_cache(hashlib.sha256(photo.read_bytes()).hexdigest(), b["reading"], "eval-pack")
    sent, real_send = [], stock_alerts.SEND
    stock_alerts.SEND = lambda to, text: sent.append((to, text)) or True     # no real WhatsApp messages
    skus = {ln["sku"] for ln in truth["lines"]}
    t0 = time.perf_counter()
    try:
        with _Sandbox(shop, skus):
            before = last = _stock(shop, skus)
            replies, saved_once = [], False
            for step, want in zip(case["steps"], case["expected"]):
                reply = bill_flow.process_bill(photo, phone) if step == "photo" \
                    else (bill_flow.handle_message(phone, step) or "")
                got = status_of(reply)
                replies.append(f"[{step}] {reply}")
                r.add(f"{step} -> {want}", "save", want, got, got == want)
                after = _stock(shop, skus)
                if got == "saved" and not saved_once:
                    saved_once = True
                    move = _expected_move(truth, before)
                    for sku, d in move.items():
                        r.add(f"stock {sku} moved", "save", round(d, 3), round(after.get(sku, 0) - before.get(sku, 0), 3),
                              close(after.get(sku, 0) - before.get(sku, 0), d, tol=0.001))
                elif got == "duplicate":                              # the second copy must not move stock again
                    r.add("stock not moved twice", "save", "no change", "changed" if after != last else "no change",
                          after == last)
                elif got in ("undone", "refused", "not saved"):      # stock must be back where it started
                    diff = {s: round(after.get(s, 0) - before.get(s, 0), 3) for s in skus}
                    r.add(f"stock unchanged after {step}", "save", "no change", diff,
                          all(abs(v) < 1e-6 for v in diff.values()))
                last = after
            r.reply = "\n".join(replies)[:600]
    except Exception as e:
        r.error = f"{type(e).__name__}: {e}"
    finally:
        stock_alerts.SEND, vision.CACHE = real_send, real_cache
    r.latency_s = time.perf_counter() - t0
    return r
