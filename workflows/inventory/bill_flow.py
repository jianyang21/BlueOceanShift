"""Inventory workflow: bill photos on WhatsApp -> stock.

    process_bill(image_path, phone) -> reply      a photo arrived
    handle_message(phone, text)     -> reply|None "1a 2b" / "2 poondu" / OK / CANCEL / UNDO / STOCK / NOTIFY
                                                  (None = not for the inventory workflow)
    wants(phone, text)              -> bool       should this text skip the orchestrator and come here?

photo -> rbac.authorize(INVENTORY_WRITE) -> vision model (cached by image hash) -> parser + this shop's memory
      -> nothing doubtful : saved at once, reply with a summary + UNDO
      -> doubtful         : only the doubtful bits are asked, each with a pre-selected answer; "OK" accepts them
-> sales/sale_items or purchases/purchase_items -> stock triggers (never below 0) -> inventory -> alerts
Every saved bill teaches the shop memory, so the same doubt is not asked again.

Roles (rbac): owner and the inventory dept_manager may UNDO any bill, correct stock (STOCK) and message waiting
customers (NOTIFY); staff may UNDO only their own bill within UNDO_MINUTES.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from rbac import Decision, Permission, Role, authorize, get_principal
from workflows.inventory import stock_alerts
from workflows.inventory.catalog import load_catalog, merchant, norm_name, suppliers_of
from workflows.inventory.memory import PgMemory, key_of, learn_from_bill
from workflows.inventory.parser import COMMON_QTY, _iso_date, match_sku, parse_bill
from workflows.inventory.store import db
from workflows.inventory.vision import read_bill

BLOCKING = {"unsure_item", "line_amount_mismatch", "total_mismatch"}
FIRST_SIGHT_CONF = 85     # below this, a name never seen before at this shop is confirmed once
UNDO_MINUTES = 10
LETTERS = "abcdefgh"
OK_WORDS = {"ok", "okay", "yes", "y", "sari", "சரி", "ஓகே"}
CANCEL_WORDS = {"cancel", "no", "discard", "வேண்டாம்"}
UNDO_WORDS = {"undo", "cancel last", "தவறு"}
STOCK_RE = re.compile(r"stock\s+(.+?)\s+(\d+(?:\.\d+)?)\s*[a-z]*")
NOTIFY_RE = re.compile(r"notify\s+(.+)")


# ---------------------------------------------------------------- who is writing

class Sender:
    def __init__(self, phone: str, d: Decision):
        self.phone, self.d = phone, d
        self.merchant_id = d.business_id
        self.manager = d.role in (Role.OWNER, Role.DEPT_MANAGER)
        row = db().execute("SELECT employee_id FROM employees WHERE employee_id=%s", (d.user_id,)).fetchone()
        self.employee_id = row[0] if row else None     # sales.employee_id references the dataset's employees


def acting_business(phone: str) -> str | None:
    """The shop this person acts for: their only one, or the one they chose with "switch to ..." (team workflow)."""
    p = get_principal(phone)
    return p.acting_business_id() if p else None


def _sender(phone: str, perm: Permission = Permission.INVENTORY_WRITE) -> Sender | str:
    d = authorize(phone, perm, business_id=acting_business(phone))
    if not d:
        return d.reason
    if not db().execute("SELECT 1 FROM products WHERE merchant_id=%s LIMIT 1", (d.business_id,)).fetchone():
        return "Stock tracking isn't set up for your shop yet."
    return Sender(phone, d)


def _norm_phone(phone: str) -> str:
    from rbac import normalize_phone
    return normalize_phone(phone)


def wants(phone: str, text: str) -> bool:
    """True when the text is a reply the inventory workflow is waiting for, or one of its commands.
    Cheap (no LLM): checked before the orchestrator."""
    t = (text or "").strip().lower()
    if not t or get_principal(phone) is None:
        return False
    if t in UNDO_WORDS or STOCK_RE.fullmatch(t) or NOTIFY_RE.fullmatch(t):
        return True
    return db().execute("SELECT 1 FROM bill_extractions WHERE sender_phone=%s AND status='pending_confirmation' LIMIT 1",
                        (_norm_phone(phone),)).fetchone() is not None


# ---------------------------------------------------------------- understanding

def analyse(structured: dict, merchant_id: str, mem, ov: dict | None = None) -> tuple[dict, list]:
    """Parse with memory + the merchant's answers so far (ov), then list what still needs asking."""
    ov = ov or {}
    s = json.loads(json.dumps(structured))
    for k, amt in (ov.get("amounts") or {}).items():
        s["items"][int(k) - 1]["amount"] = amt
    for k, q in (ov.get("qtys") or {}).items():               # merchant said the quantity was misread
        s["items"][int(k) - 1]["qty_as_written"], s["items"][int(k) - 1]["qty"] = None, q
    removed = {int(k) for k in ov.get("removed", [])}
    if removed:
        s["items"] = [it for i, it in enumerate(s["items"], 1) if i not in removed]
    if "total" in ov:
        s["total"] = ov["total"]
    item_mem = dict(mem.table(merchant_id, "item"))
    for name, sku in (ov.get("items") or {}).items():           # answered: treat as known for this bill
        item_mem[key_of(name)] = (sku, "silent")
    sup_mem = mem.table(merchant_id, "supplier")
    parsed = parse_bill(s, merchant_id, ov.get("direction"), memory=item_mem, supplier_memory=sup_mem,
                        supplier_id=ov.get("supplier_id"))
    parsed["supplier_detected"] = bool(parsed["supplier_id"]) and not ov.get("supplier_id")
    return parsed, questions_for(parsed, structured, merchant_id, ov, item_mem)


def questions_for(parsed: dict, structured: dict, merchant_id: str, ov: dict, item_mem: dict | None = None) -> list:
    cat = load_catalog(merchant_id)
    qs = []
    seller = structured.get("seller")
    if not ov.get("direction"):
        # header present but neither this shop nor a known supplier: never guess which way stock moves
        if parsed["direction"] == "sale" and seller and not _is_own_shop(seller, merchant_id):
            opts = [("sale", "Sale - I gave this bill to a customer")] + \
                   [(f"purchase:{r['supplier_id']}", f"Purchase from {r['name']}") for r in suppliers_of(merchant_id)]
            qs.append({"type": "direction", "text": f'Bill header says "{seller}". Is this a',
                       "options": opts, "default": 0})
        elif parsed["direction"] == "purchase" and not parsed["supplier_id"]:
            opts = [(f"purchase:{r['supplier_id']}", r["name"]) for r in suppliers_of(merchant_id)]
            qs.append({"type": "direction", "text": f'Which supplier is "{seller or "this bill"}" from?',
                       "options": opts, "default": 0})
    seen = set()
    issues = list(parsed["issues"])
    flagged = {i.get("line") for i in issues if i["type"] == "unsure_item"}
    for ln in parsed["lines"]:
        # first sight of a loosely matched name: ask once, the memory makes it silent from then on
        if ln["sku"] and ln["line"] not in flagged and (ln["confidence"] or 0) < FIRST_SIGHT_CONF \
                and (ln.get("name_score") or 0) < 100 and key_of(ln["written_as"]) not in (item_mem or {}):
            issues.append({"type": "unsure_item", "line": ln["line"], "alternatives": ln.get("alternatives") or [ln["sku"]]})
    for i in issues:
        if i["type"] not in BLOCKING or (i["type"], i.get("line")) in seen:
            continue
        seen.add((i["type"], i.get("line")))
        if i["type"] == "unsure_item":
            ln = parsed["lines"][i["line"] - 1]
            alts = [a for a in (i.get("alternatives") or []) if a in cat][:3]
            opts = [(a, f"{cat[a].name} ({cat[a].tamil_name})") for a in alts] + [("__remove__", "not an item, remove line")]
            qs.append({"type": "item", "line": i["line"], "name": ln["written_as"],
                       "text": f'Line {i["line"]} "{ln["written_as"]}" ({_fmt_amt(ln["line_total"])}) - which item?',
                       "options": opts, "default": 0})
        elif i["type"] == "line_amount_mismatch":
            ln = parsed["lines"][i["line"] - 1]
            exp, onb = i["expected"], i["on_bill"]
            why = f'{_q(ln["written_qty"])} x {_fmt_amt(ln["rate"])}' if i.get("basis") != "price_list" \
                else f'{_q(ln["qty"])} {ln["unit"]} at your price'
            opts = [(exp, _fmt_amt(exp)), (onb, f"{_fmt_amt(onb)} (as written)")]
            unit_price = exp / ln["written_qty"] if ln["written_qty"] else None
            q2 = round(onb / unit_price, 3) if unit_price and ln["qty"] == ln["written_qty"] else None
            if q2 and q2 != ln["written_qty"] and (q2 in COMMON_QTY or (q2 == int(q2) and 1 <= q2 <= 50)):
                opts.append(({"qty": q2}, f"amount right, quantity is {q2:g} {ln['unit'] or ''}".rstrip()))
            qs.append({"type": "amount", "line": i["line"], "name": ln["written_as"],
                       "text": f'Line {i["line"]} "{ln["written_as"]}": {why} = {_fmt_amt(exp)}, '
                               f'bill says {_fmt_amt(onb)}. Which is right?',
                       "options": opts, "default": 1})
        elif i["type"] == "total_mismatch":
            exp, onb = i["expected"], i["on_bill"]
            qs.append({"type": "total", "text": f"Items add up to {_fmt_amt(exp)} but the total says {_fmt_amt(onb)}. "
                                                "Which was paid?",
                       "options": [(exp, _fmt_amt(exp)), (onb, f"{_fmt_amt(onb)} (as written)")], "default": 1})
    if parsed["direction"] == "purchase" and parsed.get("supplier_id") and parsed.get("bill_no") and not ov.get("dup_ok"):
        r = db().execute("SELECT purchase_id, bill_date FROM purchases WHERE merchant_id=%s AND supplier_id=%s "
                         "AND bill_no=%s AND coalesce(paid_status,'') <> 'undone' LIMIT 1",
                         (merchant_id, parsed["supplier_id"], str(parsed["bill_no"]))).fetchone()
        if r:
            qs.append({"type": "duplicate", "text": f"Bill no {parsed['bill_no']} from this supplier is already entered "
                                                    f"({r[1]}). Save it again?",
                       "options": [(False, "No, it's the same bill"), (True, "Yes, it's a different bill")], "default": 0})
    return qs


def _is_own_shop(seller, merchant_id):
    from rapidfuzz import fuzz
    m = merchant(merchant_id)
    s = norm_name(seller)
    return max(fuzz.partial_ratio(s, norm_name(m["name"])), fuzz.partial_ratio(s, norm_name(m["tamil_name"]))) >= 85


# ---------------------------------------------------------------- messages

def _fmt_amt(x):
    if x is None:
        return "?"
    return f"Rs.{x:,.0f}" if abs(x - round(x)) < 0.005 else f"Rs.{x:,.2f}"


def _q(x):
    return "?" if x is None else f"{x:g}"


def summary(parsed, merchant_id) -> str:
    if parsed["direction"] == "purchase":
        sup = next((r["name"] for r in suppliers_of(merchant_id) if r["supplier_id"] == parsed["supplier_id"]),
                   parsed.get("seller"))
        head = f"Purchase from {sup or '?'}"
    else:
        head = "Sale"
    total = parsed["total"] if parsed["total"] is not None else parsed["subtotal"]
    rows = [f"{head} - {len(parsed['lines'])} items - {_fmt_amt(total)}"]
    for ln in parsed["lines"][:15]:
        rows.append(f"  {ln['line']}. {ln['product'] or ln['written_as']} {_q(ln['qty'])} {ln['unit'] or ''} - "
                    f"{_fmt_amt(ln['line_total'])}")
    if len(parsed["lines"]) > 15:
        rows.append(f"  ... +{len(parsed['lines']) - 15} more")
    return "\n".join(rows)


def ask_text(parsed, qs, merchant_id) -> str:
    out = [summary(parsed, merchant_id), "", f"Please check {len(qs)} thing{'s' if len(qs) > 1 else ''}:"]
    for n, q in enumerate(qs, 1):
        opts = "  ".join(f"{LETTERS[i]}) {lab}{' *' if i == q['default'] else ''}" for i, (_, lab) in enumerate(q["options"]))
        out.append(f"{n}. {q['text']}\n   {opts}")
    out.append('Reply like "1a 2b" (or type the item, e.g. "1 poondu"). OK = accept the * answers. CANCEL = discard.')
    return "\n".join(out)


def _saved(eid, parsed, merchant_id) -> str:
    return (f"Saved #{eid}. Stock updated.\n{summary(parsed, merchant_id)}\n"
            f"Reply UNDO within {UNDO_MINUTES} min if anything is wrong.")


# ---------------------------------------------------------------- entry points

def process_bill(image_path, phone: str) -> str:
    who = _sender(phone)
    if isinstance(who, str):
        return who
    m, ph = who.merchant_id, _norm_phone(phone)
    structured, engine, sha = read_bill(Path(image_path), m)
    dup = db().execute("SELECT extraction_id, status, created_at FROM bill_extractions WHERE merchant_id=%s "
                       "AND image_sha256=%s AND status NOT IN ('rejected','undone')", (m, sha)).fetchone()
    if dup:
        return (f"This photo was already sent on {dup[2]:%d %b %H:%M} (bill #{dup[0]}, "
                f"{dup[1].replace('_', ' ')}). Not saved again.")
    if not structured.get("items"):
        return ("I couldn't read any items on this photo. Please send a clearer photo "
                "(flat, in good light, whole bill in frame).")
    mem = PgMemory(db())
    parsed, qs = analyse(structured, m, mem)
    eid = db().execute(
        """INSERT INTO bill_extractions (merchant_id, sender_phone, employee_id, direction, source_file, extracted,
               validated, issues, status, image_sha256, engine, questions, answers)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending_confirmation',%s,%s,%s,%s) RETURNING extraction_id""",
        (m, ph, who.employee_id, parsed["direction"], Path(image_path).name, json.dumps(structured, ensure_ascii=False),
         json.dumps(parsed, ensure_ascii=False, default=str), json.dumps(parsed["issues"], ensure_ascii=False, default=str),
         sha, engine, json.dumps(qs, ensure_ascii=False, default=str), json.dumps({"ov": {}, "asked": []}))).fetchone()[0]
    if qs:
        _save_questions(eid, qs, {"ov": {}, "asked": [_qkey(q) for q in qs]})
        return ask_text(parsed, qs, m)
    ingest(eid, parsed, m, who.employee_id, Path(image_path).name)
    learn_from_bill(mem, m, parsed, ph)
    return _saved(eid, parsed, m)


def handle_message(phone: str, text: str) -> str | None:
    t = (text or "").strip().lower()
    if t in UNDO_WORDS:
        who = _sender(phone)
        return who if isinstance(who, str) else undo_last(who)
    if mt := STOCK_RE.fullmatch(t):
        who = _sender(phone)
        return who if isinstance(who, str) else set_stock(who, mt.group(1), float(mt.group(2)))
    if mt := NOTIFY_RE.fullmatch(t):
        who = _sender(phone)
        return who if isinstance(who, str) else notify_waiting(who, mt.group(1))
    ph = _norm_phone(phone)
    row = db().execute("SELECT extraction_id, merchant_id, extracted, questions, answers, source_file FROM bill_extractions "
                       "WHERE sender_phone=%s AND status='pending_confirmation' ORDER BY extraction_id DESC LIMIT 1",
                       (ph,)).fetchone()
    if not row:
        return None
    who = _sender(phone)
    if isinstance(who, str):
        return who
    eid, m, structured, qs, state, src = row
    if t in CANCEL_WORDS:
        db().execute("UPDATE bill_extractions SET status='rejected' WHERE extraction_id=%s", (eid,))
        return f"Discarded bill #{eid}. Nothing was saved."
    picks = parse_picks(t, qs, m)
    if isinstance(picks, str):
        return picks
    if not picks and t not in OK_WORDS:
        return 'Reply like "1a 2b", OK to accept the * answers, or CANCEL.'
    ov = apply_answers(qs, picks, state.get("ov") or {})
    if isinstance(ov, str):
        return ov
    if ov.get("_not_duplicate") is False:
        db().execute("UPDATE bill_extractions SET status='rejected', answers=%s WHERE extraction_id=%s",
                     (json.dumps({"ov": ov, "picks": picks}), eid))
        return f"OK, bill #{eid} not saved (already entered)."
    mem = PgMemory(db())
    parsed, new_qs = analyse(structured, m, mem, ov)
    asked = set(state.get("asked") or [])
    new_qs = [q for q in new_qs if _qkey(q) not in asked]          # never ask the same thing twice
    if new_qs:
        _save_questions(eid, new_qs, {"ov": ov, "asked": sorted(asked | {_qkey(q) for q in new_qs})})
        return ask_text(parsed, new_qs, m)
    db().execute("UPDATE bill_extractions SET answers=%s, direction=%s, validated=%s, confirmed_at=now(), "
                 "status='confirmed' WHERE extraction_id=%s",
                 (json.dumps({"ov": ov, "picks": picks}, default=str), parsed["direction"],
                  json.dumps(parsed, ensure_ascii=False, default=str), eid))
    ingest(eid, parsed, m, who.employee_id, src)
    learn_answered(mem, m, parsed, ov, ph)
    return _saved(eid, parsed, m)


def parse_picks(t: str, qs: list, merchant_id: str) -> dict | str:
    """'1a 2b' -> option letters; '2 poondu' / '2: garlic' -> the merchant names the item themselves."""
    picks = {}
    for n, ans in re.findall(r"(\d+)\s*[:.)-]?\s*([^\d]+?)\s*(?=\d+\s*[:.)-]?\s*\D|$)", t):
        n, ans = int(n), ans.strip(" ,;")
        if not 1 <= n <= len(qs):
            continue
        if re.fullmatch(r"[a-h]", ans):
            picks[n] = LETTERS.index(ans)
        elif qs[n - 1]["type"] == "item":
            sku = resolve_item(ans, merchant_id)
            if not sku:
                return f'Question {n}: I could not find "{ans}" in your products. Please type its name as on your price list.'
            picks[n] = ("sku", sku)
        else:
            return f"Question {n}: please reply with a letter."
    return picks


def resolve_item(text: str, merchant_id: str) -> str | None:
    """Free text ("poondu", "garlic", "K023") -> sku, or None when not confident."""
    cat = load_catalog(merchant_id)
    code = text.strip().upper()
    if code in cat:
        return code
    sku, conf, _, _ = match_sku(text, None, cat, "purchase", merchant_id=merchant_id)
    return sku if conf >= 75 else None


def apply_answers(qs: list, picks: dict, ov: dict) -> dict | str:
    """Fold the merchant's picks (question no -> option index; missing = the * default) into the overrides.
    Answered items are tracked by written name (line numbers shift when a line is removed)."""
    ov = json.loads(json.dumps(ov))
    answered, corrected = set(ov.get("_answered", [])), set(ov.get("_corrected", []))
    for n, q in enumerate(qs, 1):
        idx = picks.get(n, q["default"])
        if isinstance(idx, tuple):                  # typed answer: ("sku", "K023")
            val, idx = idx[1], -1
        elif idx >= len(q["options"]):
            return f"Question {n} has no option {LETTERS[idx]}."
        else:
            val = q["options"][idx][0]
        if q["type"] == "item":
            answered.add(q["name"])
            if val == "__remove__":
                ov.setdefault("removed", []).append(q["line"])
            else:
                ov.setdefault("items", {})[q["name"]] = val
                if idx != q["default"]:
                    corrected.add(q["name"])
        elif q["type"] == "amount":
            if isinstance(val, dict):
                ov.setdefault("qtys", {})[str(q["line"])] = val["qty"]
            else:
                ov.setdefault("amounts", {})[str(q["line"])] = val
        elif q["type"] == "total":
            ov["total"] = val
        elif q["type"] == "direction":
            ov["_sup_answered"], ov["_sup_corrected"] = True, idx != q["default"]
            if val == "sale":
                ov["direction"] = "sale"
            else:
                ov["direction"], ov["supplier_id"] = "purchase", val.split(":", 1)[1]
        elif q["type"] == "duplicate":
            ov["_not_duplicate"] = bool(val)
            ov["dup_ok"] = bool(val)
    ov["_answered"], ov["_corrected"] = sorted(answered), sorted(corrected)
    return ov


def learn_answered(mem, merchant_id, parsed, ov, writer):
    ans = {ln["line"] for ln in parsed["lines"] if ln["written_as"] in set(ov.get("_answered", []))}
    cor = {ln["line"] for ln in parsed["lines"] if ln["written_as"] in set(ov.get("_corrected", []))}
    learn_from_bill(mem, merchant_id, parsed, writer, ans, cor, ov.get("_sup_answered", False),
                    ov.get("_sup_corrected", False))


def _qkey(q):
    return f"{q['type']}:{q.get('line', '')}:{q.get('name', '')}"


def _save_questions(eid, qs, state):
    db().execute("UPDATE bill_extractions SET questions=%s, answers=%s WHERE extraction_id=%s",
                 (json.dumps(qs, ensure_ascii=False, default=str), json.dumps(state, default=str), eid))


# ---------------------------------------------------------------- saving

PAY = [("upi", ("upi", "gpay", "g pay", "phonepe", "paytm", "qr")), ("card", ("card",)),
       ("khata", ("credit", "khata", "kadan", "கடன்", "balance", "bal ", "pending"))]


def _when(parsed) -> dt.datetime:
    now = dt.datetime.now().replace(microsecond=0)
    d = _iso_date(parsed.get("date"))
    try:
        day = dt.date.fromisoformat(d) if d else None
    except ValueError:
        day = None
    if not day or day > now.date() or (now.date() - day).days > 60:
        return now
    return dt.datetime.combine(day, now.time())


def _forget_sales_day(merchant_id, day) -> None:
    """A bill changed sales on a day older than yesterday: advisory history (daily_metrics) stored that day's
    total already, so drop it to be recomputed. Today and yesterday are recomputed every night anyway."""
    if day is None or day >= dt.date.today() - dt.timedelta(days=1):
        return
    try:
        from workflows.alerts.series import invalidate
        invalidate(merchant_id, day, source="sales")
    except Exception as e:          # never undo a saved bill over this; the next check just has an old total
        print(f"[advisory history] {merchant_id} {day}: {e!r}", flush=True)


def ingest(eid, parsed, merchant_id, employee_id, source_file) -> str:
    lines = [ln for ln in parsed["lines"] if ln["sku"] and ln["qty"]]
    conn = db()
    when = _when(parsed)
    with stock_alerts.watch(merchant_id, [ln["sku"] for ln in lines]), conn.transaction():
        if parsed["direction"] == "sale":
            ref = f"WA-S{eid}"
            note = (parsed.get("payment_note") or "").lower()
            mode = next((m for m, keys in PAY if any(k in note for k in keys)), "cash")
            total = parsed["total"] if parsed["total"] is not None else parsed["subtotal"]
            conn.execute("INSERT INTO sales (sale_id, merchant_id, ts, customer_id, employee_id, payment_mode, total, "
                         "item_count, status) VALUES (%s,%s,%s,NULL,%s,%s,%s,%s,'completed')",
                         (ref, merchant_id, when, employee_id, mode, total, len(lines)))
            for n, ln in enumerate(lines, 1):
                conn.execute("INSERT INTO sale_items (sale_id, line_no, sku, qty, unit_price, amount) "
                             "VALUES (%s,%s,%s,%s,%s,%s)",
                             (ref, n, ln["sku"], ln["qty"], round((ln["line_total"] or 0) / ln["qty"], 2), ln["line_total"]))
        else:
            ref = f"WA-P{eid}"
            sup = next((r for r in suppliers_of(merchant_id) if r["supplier_id"] == parsed["supplier_id"]), {})
            conn.execute(
                """INSERT INTO purchases (purchase_id, merchant_id, supplier_id, supplier_name, bill_no, bill_date,
                       delivered_at, doc_type, line_count, subtotal, discount, gst_total, round_off, total, payment_terms,
                       paid_status, source_file)
                   VALUES (%s,%s,%s,%s,%s,%s,now(),'whatsapp_photo',%s,%s,%s,%s,0,%s,%s,'unpaid',%s)""",
                (ref, merchant_id, parsed["supplier_id"], sup.get("name") or parsed.get("seller"), parsed.get("bill_no"),
                 _iso_date(parsed.get("date")), len(lines), parsed["subtotal"], parsed["discount"], parsed["tax_total"],
                 parsed["total"], sup.get("payment_terms") or None, source_file))
            for n, ln in enumerate(lines, 1):
                gst_amt = round((ln["line_total"] or 0) - (ln["amount"] or 0), 2) if ln["line_total"] and ln["amount"] else None
                exp = ln.get("expiry")
                mt = re.search(r"(\d{1,2})\s*[/-]\s*(\d{2,4})", str(exp or ""))
                exp = f"{int(mt.group(1)):02d}/{int(mt.group(2)) + (2000 if len(mt.group(2)) == 2 else 0)}" if mt else exp
                conn.execute(
                    """INSERT INTO purchase_items (purchase_id, line_no, merchant_id, sku, written_as, qty, unit,
                           written_qty, written_rate, discount_pct, taxable_amount, gst_rate, gst_amount, line_total,
                           batch_no, expiry)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (ref, n, merchant_id, ln["sku"], ln["written_as"], ln["qty"], ln["unit"], ln["written_qty"],
                     ln["rate"], ln["discount_pct"], ln["amount"], ln["gst_rate"], gst_amt, ln["line_total"],
                     ln.get("batch"), exp))
        conn.execute("UPDATE bill_extractions SET status='ingested', ingested_ref=%s, ingested_at=now() "
                     "WHERE extraction_id=%s", (ref, eid))
    if parsed["direction"] == "sale":
        _forget_sales_day(merchant_id, when.date())
    return ref


def undo_last(who: Sender) -> str:
    # age measured by the DB clock (ingested_at is DB time; this machine's clock may be in another time zone)
    q = ("SELECT extraction_id, extract(epoch FROM localtimestamp - ingested_at), validated FROM bill_extractions "
         "WHERE merchant_id=%s AND status='ingested' ")
    args = [who.merchant_id]
    if not who.manager:
        q += "AND sender_phone=%s "
        args.append(_norm_phone(who.phone))
    row = db().execute(q + "ORDER BY ingested_at DESC LIMIT 1", args).fetchone()
    if not row:
        return "Nothing to undo."
    eid, age_s, validated = row
    if not who.manager and float(age_s) > UNDO_MINUTES * 60:
        return f"Bill #{eid} was saved more than {UNDO_MINUTES} min ago - please ask the owner to undo it."
    skus = [ln["sku"] for ln in (validated or {}).get("lines", []) if ln.get("sku")]
    sale_day = db().execute("SELECT s.ts::date FROM bill_extractions b JOIN sales s ON s.sale_id = b.ingested_ref "
                            "WHERE b.extraction_id=%s", (eid,)).fetchone()
    with stock_alerts.watch(who.merchant_id, skus):
        res = db().execute("SELECT undo_bill(%s)", (eid,)).fetchone()[0]
    if res == "undone" and sale_day:
        _forget_sales_day(who.merchant_id, sale_day[0])
    if res != "undone":
        return f"Could not undo bill #{eid} ({res})."
    for ln in (validated or {}).get("lines", []):      # whatever this bill taught the memory is no longer trusted
        if ln.get("sku") and ln.get("written_as"):
            db().execute("UPDATE shop_memory SET confirmations=greatest(confirmations-1,0) WHERE merchant_id=%s "
                         "AND kind='item' AND key=%s AND value=%s", (who.merchant_id, key_of(ln["written_as"]), ln["sku"]))
    return f"Bill #{eid} undone. Stock put back."


# ---------------------------------------------------------------- manager commands (replies to alerts)

def set_stock(who: Sender, item_text: str, qty: float) -> str:
    """STOCK <item> <qty>: the shelf was counted."""
    if not who.manager:
        return "Only the owner or the stock manager can correct stock counts."
    m = who.merchant_id
    sku = resolve_item(item_text, m)
    if not sku:
        return f'I could not find "{item_text}" in your products.'
    p = load_catalog(m)[sku]
    conn = db()
    with stock_alerts.watch(m, [sku]), conn.transaction():
        cur = conn.execute("SELECT qty_on_hand FROM inventory WHERE merchant_id=%s AND sku=%s", (m, sku)).fetchone()
        if not cur:
            return f"{p.name} is not tracked in stock."
        delta = qty - float(cur[0])
        conn.execute("SELECT inv_recalc(%s::text, %s::text, %s::numeric)", (m, sku, delta))
        conn.execute("INSERT INTO inventory_movements (merchant_id, sku, date, type, qty, ref_id) "
                     "VALUES (%s,%s,current_date,'recount_adjust',%s,'whatsapp')", (m, sku, delta))
    return f"{p.name} ({p.tamil_name}) set to {qty:g} {p.unit} (was {float(cur[0]):g})."


def notify_waiting(who: Sender, item_text: str) -> str:
    """NOTIFY <item>: message every opted-in customer who asked for it."""
    if not who.manager:
        return "Only the owner or the stock manager can message customers."
    m = who.merchant_id
    sku = resolve_item(item_text, m)
    if not sku:
        return f'I could not find "{item_text}" in your products.'
    p = load_catalog(m)[sku]
    shop = merchant(m)["name"]
    rows = db().execute("""SELECT w.wishlist_id, c.phone, c.name, c.whatsapp_opt_in FROM wishlists w
                           JOIN customers c USING (customer_id) WHERE w.merchant_id=%s AND w.sku=%s AND w.status='open'""",
                        (m, sku)).fetchall()
    if not rows:
        return f"Nobody is waiting for {p.name}."
    sent = 0
    for wid, phone, name, opt_in in rows:
        if opt_in and phone:
            stock_alerts.deliver(_norm_phone(phone), f"Hi {(name or '').split()[0] if name else ''}, {p.name} "
                                 f"({p.tamil_name}) is back in stock at {shop}. Reply HOLD to keep one for you.",
                                 merchant_id=m, kind="customer_back_in_stock", sku=sku)
            sent += 1
        db().execute("UPDATE wishlists SET status='notified', notified_at=now() WHERE wishlist_id=%s", (wid,))
    skipped = len(rows) - sent
    return (f"Messaged {sent} customer{'s' if sent != 1 else ''} about {p.name}."
            + (f" {skipped} had not opted in to WhatsApp." if skipped else ""))
