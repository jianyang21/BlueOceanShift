"""Vision-model output -> validated stock movements.

    parsed = parse_bill(gemini_structured_json, merchant_id="M001")

1. Direction: if the seller on the bill is this merchant it is a SALE, otherwise a PURCHASE (and we try to
   recognise which supplier, which narrows the product list).
2. Each line -> SKU, scored on name similarity (aliases incl. Tamil shorthand) AND price plausibility.
   Price rescues bad reads: "le" x2 = 24 at a bakery can only be Tea (12).
3. Quantity -> stock units ("2 மூட்டை" of a 26 kg rice pack -> 52 kg, "½" kg -> 0.5, "250g" -> 0.25).
4. Arithmetic checks: qty x rate = amount per line, lines add up to the total.
   Anything off becomes an `issue` the bot raises in the WhatsApp confirmation instead of trusting it.
"""
from __future__ import annotations

import math
import re

from rapidfuzz import fuzz, process

from workflows.inventory.catalog import load_catalog, merchant, norm_name, core_name, suppliers_of, price_on, cost_on, list_prices

FRAC = {"½": 0.5, "¼": 0.25, "¾": 0.75}
UNIT_MAP = {  # written unit -> (kind, factor to base)
    "kg": ("kg", 1), "kgs": ("kg", 1), "k": ("kg", 1), "கி": ("kg", 1), "கிலோ": ("kg", 1), "kilo": ("kg", 1),
    "g": ("kg", 0.001), "gm": ("kg", 0.001), "gms": ("kg", 0.001), "grams": ("kg", 0.001), "கிராம்": ("kg", 0.001),
    "l": ("L", 1), "ltr": ("L", 1), "litre": ("L", 1), "லி": ("L", 1), "லிட்டர்": ("L", 1),
    "ml": ("L", 0.001),
    "bag": ("pack", 1), "bags": ("pack", 1), "மூட்டை": ("pack", 1), "tray": ("pack", 1), "trays": ("pack", 1),
    "தட்டு": ("pack", 1), "box": ("pack", 1), "case": ("pack", 1), "crate": ("pack", 1),
    "pc": ("pcs", 1), "pcs": ("pcs", 1), "nos": ("pcs", 1), "no": ("pcs", 1), "strip": ("pcs", 1), "strips": ("pcs", 1),
    "btl": ("pcs", 1), "pkt": ("pcs", 1), "pk": ("pcs", 1), "packet": ("pcs", 1), "doz": ("pcs", 12), "dz": ("pcs", 12),
}
QTY_RE = re.compile(r"(\d+(?:\.\d+)?)?\s*([½¼¾]|\d+\s*/\s*\d+)?\s*([^\d\s½¼¾/][^\d½¼¾]*)?")


def parse_qty(text: str | None, fallback: float | None):
    """'2 மூட்டை' -> (2, 'pack'); '½kg' -> (0.5, 'kg'); '250g' -> (0.25, 'kg'); '10pcs' -> (10, 'pcs')."""
    if not text:
        return fallback, None
    t = str(text).strip().lower().replace(",", "")
    # "1kg 2pcs" / "500ml x 3 nos": the weight is the pack size, the count is the quantity
    cnt = re.search(r"(\d+)\s*(pcs|pc|nos|no|pkt|pk|strips?|btl|packets?)\b", t)
    if cnt and re.search(r"\d\s*(kg|g|gm|ml|l|ltr|கி|லி)\b", t[:cnt.start()] + t[cnt.end():]):
        return float(cnt.group(1)), "pcs"
    m = QTY_RE.match(t)
    if not m or not (m.group(1) or m.group(2)):
        return fallback, None
    q = float(m.group(1)) if m.group(1) else 0.0
    fr = m.group(2)
    if fr:
        if fr in FRAC:
            q += FRAC[fr]
        else:
            a, b = fr.replace(" ", "").split("/")
            q = (q + int(a) / int(b)) if m.group(1) and int(a) < int(b) else int(a) / int(b)
    unit = (m.group(3) or "").strip().split(" ")[0].strip(".()") if m.group(3) else ""
    if unit in UNIT_MAP:
        kind, f = UNIT_MAP[unit]
        return q * f, kind
    return q, None


def _price_score(rate, p, direction, merchant_id=None, day=None):
    """0..1: how plausible this rate is for product p (per stock unit or per purchase pack), using the price
    in force on the bill date (onion is 30/kg in July and 56/kg in December)."""
    if not rate:
        return None
    sp = (price_on(merchant_id, p.sku, day) if merchant_id else None) or p.sell_price
    lc = (cost_on(merchant_id, p.sku, day) if merchant_id else None) or p.landed_cost
    # customers pay the selling price; suppliers charge (around) the landed cost
    refs = [x for x in ((sp,) if direction == "sale" else (lc, sp)) if x]
    if p.pack and p.pack > 1:
        refs += [x * p.pack for x in refs]
    if not refs:
        return None
    best = min(abs(math.log(rate / r)) for r in refs if r > 0)
    return max(0.0, 1 - best / 0.35)   # within ~±15% -> high, beyond ~±40% -> 0


def match_sku(name, rate, cat, direction, supplier_id=None, merchant_id=None, day=None, memory=None):
    """memory: {normalised written name: (sku, 'silent'|'suggest')} learned from this shop's confirmations."""
    pool = [p for p in cat.values() if (direction == "purchase" or (p.sell_price and not p.raw))]
    if supplier_id:
        sp = [p for p in pool if p.supplier_id == supplier_id]
        pool = sp or pool
    n, c = norm_name(name), core_name(name)
    hit = memory and (memory.get(n) or memory.get(c))
    if hit and hit[0] in cat:
        base = match_sku(name, rate, cat, direction, supplier_id, merchant_id, day)
        if hit[1] == "silent":                           # trusted: no question
            return hit[0], 100.0, [hit[0]] + [x for x in base[2] if x != hit[0]][:2], {hit[0]: 100.0}
        if base[0] == hit[0] or base[1] < 70:
            # seen once: agrees with the matcher -> confident; matcher unsure -> becomes the pre-selected answer
            conf = max(base[1], 90.0) if base[0] == hit[0] else 69.0
            return hit[0], conf, [hit[0]] + [x for x in base[2] if x != hit[0]][:2], {**base[3], hit[0]: 100.0}
        return base[0], 69.0, base[2], base[3]          # memory and matcher disagree: ask
    scored = []
    for p in pool:
        ns = 0.0
        if n in p.aliases or c in p.aliases:
            ns = 100.0
        elif n:
            ns = max(process.extractOne(n, p.aliases, scorer=fuzz.WRatio)[1],
                     process.extractOne(c or n, p.aliases, scorer=fuzz.token_sort_ratio)[1])
        ps = _price_score(rate, p, direction, merchant_id, day)
        if ps is None:
            score = ns
        elif len(n) <= 3:             # 2-3 letter reads ("le" for டீ) are unreliable: price decides
            score = 0.3 * ns + 70 * ps
        else:
            score = 0.7 * ns + 30 * ps
        scored.append((score, ns, ps, p.sku))
    scored.sort(reverse=True)
    if not scored:
        return None, 0, [], {}
    top = scored[0]
    margin = top[0] - (scored[1][0] if len(scored) > 1 else 0)
    conf = min(100.0, top[0]) * (1 if margin >= 5 else 0.85)
    return top[3], round(conf, 1), [s[3] for s in scored[:3]], {s[3]: s[1] for s in scored}


COMMON_QTY = (0.1, 0.2, 0.25, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 10, 12)


def price_fit(name_scores, cat, merchant_id, day, amount, q_read, cur_sku):
    """Handwritten sale line with no rate: find the (product, qty) whose price that day explains the amount.
    'Urad ½ kg 9' cannot be urad (140/kg) but is exactly potato 36/kg x ¼. Returns (sku, qty) or None."""
    best = None
    cands = sorted(name_scores.items(), key=lambda kv: -kv[1])[:12]
    for sku, ns in cands:
        p = cat[sku]
        sp = price_on(merchant_id, sku, day)
        if not sp:
            continue
        qs = {q_read} if q_read else set()
        qs |= set(COMMON_QTY)
        for q in qs:
            if q is None or q <= 0 or (p.unit == "pcs" and q != int(q)):
                continue
            if abs(q * sp - amount) <= max(0.5, 0.01 * amount):
                score = ns + (8 if q_read and abs(q - q_read) < 1e-9 else 0) + (5 if sku == cur_sku else 0)
                if not best or score > best[0]:
                    best = (score, sku, q)
    return (best[1], best[2]) if best else None


def reconcile_total(lines, total, merchant_id, day, extra=0.0):
    """Lines don't add up to the written total. Try switching the fewest lines to the shop's price-list amount;
    accept only if exactly one smallest set makes the total match (otherwise it is a real slip: flag it)."""
    from itertools import combinations
    alts = {}
    for i, l in enumerate(lines):
        sp = price_on(merchant_id, l["sku"], day) if l["sku"] else None
        if sp and l["qty"] and l["amount"] is not None:
            a = round(l["qty"] * sp, 2)
            if abs(a - l["amount"]) > 0.5:
                alts[i] = a
    base = sum(l["amount"] or 0 for l in lines) + extra
    for size in (1, 2):
        hits = [c for c in combinations(alts, size)
                if abs(base + sum(alts[i] - lines[i]["amount"] for i in c) - total) <= 0.5]
        if len(hits) == 1:
            return {i: alts[i] for i in hits[0]}
        if len(hits) > 1:
            return None
    return None


def detect_direction(seller, merchant_id, supplier_memory=None):
    m = merchant(merchant_id)
    if seller:
        s = norm_name(seller)
        if supplier_memory and s in supplier_memory and supplier_memory[s][1] == "silent":
            return "purchase", supplier_memory[s][0]
        if max(fuzz.partial_ratio(s, norm_name(m["name"])), fuzz.partial_ratio(s, norm_name(m["tamil_name"]))) >= 85:
            return "sale", None
        best, sid = 0, None
        for r in suppliers_of(merchant_id):
            sc = max(fuzz.partial_ratio(s, norm_name(r["name"])), fuzz.partial_ratio(s, norm_name(r["tamil_name"])))
            if sc > best:
                best, sid = sc, r["supplier_id"]
        if best >= 75:
            return "purchase", sid
    return "unknown", None


def _iso_date(t):
    """'1.11.26', '01-11-2026', '1/11' -> '2026-11-01' (None if unreadable)."""
    m = re.search(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", str(t or ""))
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    y = int(y) + (2000 if y and len(y) == 2 else 0) if y else 2026
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_bill(s: dict, merchant_id: str, direction: str | None = None, memory: dict | None = None,
               supplier_memory: dict | None = None, supplier_id: str | None = None) -> dict:
    """memory / supplier_memory: what this shop taught us (see memory.py). supplier_id: forced (merchant answered)."""
    cat = load_catalog(merchant_id)
    det_dir, det_sid = detect_direction(s.get("seller"), merchant_id, supplier_memory)
    supplier_id = supplier_id or det_sid
    # no recognisable supplier header -> the shop's own bill / slip to a customer
    direction = direction or (det_dir if det_dir != "unknown" else "sale")
    lines, issues = [], []
    day = _iso_date(s.get("date"))
    for k, it in enumerate(s.get("items") or [], 1):
        name = it.get("name_as_written") or ""
        rate = it.get("rate")
        amount = it.get("amount")
        q_w, kind = parse_qty(it.get("qty_as_written"), it.get("qty"))
        if q_w is None and rate and amount:
            q_w = amount / rate                       # qty missing: derive it
        # rate missing on handwritten bills: derive it for price matching
        eff_rate = rate or (amount / q_w if (amount and q_w) else None)
        sku, conf, alts, name_scores = match_sku(name, eff_rate, cat, direction, supplier_id, merchant_id, day, memory)
        p = cat.get(sku)
        fixed_by_price = None
        tol = max(0.5, 0.01 * amount) if amount else 0.5
        sp = price_on(merchant_id, sku, day) if (sku and direction == "sale") else None
        price_ok = bool(sp and q_w and amount and abs(q_w * sp - amount) <= tol)
        if rate and amount and q_w == 1 and abs(rate - amount) < 0.01 and sp and not price_ok:
            rate = None          # model copied the amount into the rate column: not real evidence
        rate_trusted = rate and (sp is None or abs(rate - sp) <= 0.02 * sp)   # rate agrees with the price list
        gst_invoice = direction == "purchase" and bool(s.get("tax_total"))   # amounts include tax/discount there
        if rate_trusted and amount and q_w and not gst_invoice and abs(q_w * rate - amount) > tol:
            q2 = amount / rate   # qty misread, rate right: 44 / 22 = 2, not 1
            if abs(q2 - round(q2)) < 1e-6 and 1 <= q2 <= 50 or any(abs(q2 - c) < 1e-6 for c in COMMON_QTY):
                issues.append({"type": "auto_corrected", "line": k, "basis": "amount/rate", "info_only": True,
                               "read": {"qty": q_w}, "now": {"qty": round(q2, 3)}})
                q_w = round(q2, 3)   # same unit as written (kg, bags, pcs)
                price_ok = bool(sp and abs(q_w * sp - amount) <= tol)
        if direction == "sale" and rate is None and amount and sku:
            if not price_ok:
                pf = price_fit(name_scores, cat, merchant_id, day, amount, q_w, sku)
                # same product, quantity misread -> fix; different product -> only if the name read was unsure,
                # or the price is wildly off for what we read (urad dal for Rs.9 is a misread, not a slip)
                way_off = bool(sp and q_w and abs(math.log(max(q_w * sp, 0.01) / amount)) > math.log(2.5))
                if pf and (pf[0] == sku or name_scores.get(sku, 0) < 95 or way_off):
                    fixed_by_price = {"read": {"sku": sku, "qty": q_w}, "now": {"sku": pf[0], "qty": pf[1]}}
                    issues.append({"type": "auto_corrected", "line": k, "basis": "price_list", "info_only": True,
                                   **fixed_by_price})
                    sku, q_w, kind = pf[0], pf[1], None
                    p = cat.get(sku)
                    conf = max(conf, 80.0)
        qty = q_w
        if p and q_w is not None:
            if kind == "pack" and p.pack:
                qty = q_w * p.pack
            elif kind is None and p.pack and p.pack > 1 and eff_rate and p.landed_cost:
                # "முட்டை 10 x 191": rate is per tray/bag, not per piece -> quantity is in packs
                if abs(math.log(eff_rate / (p.landed_cost * p.pack))) < abs(math.log(eff_rate / p.landed_cost)):
                    qty = q_w * p.pack
        taxable = round(q_w * rate, 2) if (q_w and rate) else amount
        line_total = amount
        disc_pct = 0.0
        incl = False
        if direction == "purchase" and q_w and rate and amount is not None and s.get("tax_total") and p:
            # GST invoice: written amount is the line total = qty x rate x (1 - disc) x (1 + gst)
            implied = amount / (1 + p.gst / 100) / (q_w * rate)
            if 0.84 <= implied <= 1.005:
                taxable = round(amount / (1 + p.gst / 100), 2)
                disc_pct = round((1 - implied) * 100, 1) if implied < 0.995 else 0.0
                incl = True
        list_ok = False
        if p and qty and amount and not incl:
            lp = list_prices(merchant_id, p.sku, day, "sell" if direction == "sale" else "cost")
            ltol = max(0.5, 0.005 * amount) if direction == "sale" else max(1.0, 0.03 * amount)
            list_ok = any(abs(qty * x - amount) <= ltol for x in lp)
        if q_w and rate and amount is not None and not incl and list_ok and abs(q_w * rate - amount) > 0.5:
            # amount = qty x the shop's own price: the rate column is MRP or was misread - not a slip
            issues.append({"type": "rate_differs", "line": k, "name": name, "rate_on_bill": rate, "info_only": True})
            taxable = amount
        elif q_w and rate and amount is not None and not incl:
            d = abs(q_w * rate - amount)
            if d > max(0.5, 0.005 * amount):   # handwritten bills are whole rupees: Rs.1 off is a slip
                issues.append({"type": "line_amount_mismatch", "line": k, "name": name,
                               "expected": round(q_w * rate, 2), "on_bill": amount})
                taxable = amount                          # trust what is written; flag it
        if rate is None and amount is not None:
            issues.append({"type": "rate_missing", "line": k, "name": name})
            # no rate to multiply: check against the shop's own price that day
            sp = price_on(merchant_id, sku, day) if (direction == "sale" and p and qty) else None
            if sp and not list_ok and abs(qty * sp - amount) > max(1.0, 0.03 * amount) and conf >= 70:
                issues.append({"type": "line_amount_mismatch", "line": k, "name": name, "basis": "price_list",
                               "expected": round(qty * sp, 2), "on_bill": amount})
        if conf < 70:
            issues.append({"type": "unsure_item", "line": k, "name": name, "guess": sku, "alternatives": alts})
        lines.append({"line": k, "written_as": name, "sku": sku, "product": p.name if p else None, "confidence": conf,
                      "alternatives": alts, "name_score": name_scores.get(sku) if sku else None,
                      "written_qty": q_w, "qty": qty, "unit": p.unit if p else None, "rate": rate,
                      "amount": taxable, "line_total": line_total, "discount_pct": disc_pct,
                      "gst_rate": p.gst if p else None, "batch": it.get("batch"), "expiry": it.get("expiry")})
    total = s.get("total")
    pre_tax = sum(l["amount"] or 0 for l in lines)
    disc = s.get("discount") or 0
    tax = s.get("tax_total") or 0
    expected = pre_tax - disc + tax
    if total is not None and abs(expected - total) > 0.51 and str(int(total)).endswith(("1", "7")) and total >= 10             and abs(int(total) // 10 - expected) <= 0.51:
        # "23/-": the slash was read as a digit (231, 237)
        issues.append({"type": "auto_corrected", "basis": "slash_dash", "info_only": True, "read": total,
                       "now": int(total) // 10})
        total = float(int(total) // 10)
    if total is not None and abs(expected - total) > 0.51:   # totals must match to the rupee (round-off <= 0.50)
        gap = expected - total
        # also accept: written line totals already include tax
        if abs(sum(l["line_total"] or 0 for l in lines) - disc - total) <= 0.51:
            pass
        elif direction == "sale" and (fix := reconcile_total(lines, total, merchant_id, day, extra=tax - disc)):
            # digits misread: exactly one set of price-list amounts makes the bill add up
            for i, a in fix.items():
                issues.append({"type": "auto_corrected", "line": i + 1, "basis": "total+price_list", "info_only": True,
                               "read": lines[i]["amount"], "now": a})
                lines[i]["amount"] = lines[i]["line_total"] = a
            issues[:] = [x for x in issues if not (x["type"] == "line_amount_mismatch" and x.get("basis") == "price_list"
                                                   and x["line"] - 1 in fix)]
            pre_tax = sum(l["amount"] or 0 for l in lines)
        elif direction == "purchase" and 0 < gap <= max(50.0, 0.01 * expected):
            # supplier rounded the total down in our favour (7053.40 -> 7050): implicit discount, not an error
            disc = round(disc + gap, 2)
            issues.append({"type": "implicit_discount", "amount": round(gap, 2), "info_only": True})
        else:
            issues.append({"type": "total_mismatch", "expected": round(expected, 2), "on_bill": total})
    return {"merchant_id": merchant_id, "direction": direction, "supplier_id": supplier_id, "seller": s.get("seller"),
            "bill_no": s.get("bill_no"), "date": s.get("date"), "lines": lines, "subtotal": round(pre_tax, 2),
            "discount": disc, "tax_total": tax, "total": total, "issues": issues,
            "legibility": s.get("legibility"), "payment_note": s.get("payment_note")}
