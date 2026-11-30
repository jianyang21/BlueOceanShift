"""Stock questions on WhatsApp, answered from the database (no LLM: every number is read, never written by a model).

    wants(phone, text) -> bool        is this a stock question we can answer? (cheap, checked before the orchestrator)
    answer(phone, text) -> str|None   the reply (None = not a stock question after all)

What it understands (English, Tanglish, Tamil keywords):
    "how much poondu left?"  "rice stock"  "muttai?"  "garlic, onion"   -> stock of those items
    "what should I order"  "what is low"  "running out"                  -> items to reorder, grouped by supplier
    "top selling this week"  "what sold most today"                      -> best sellers
    "slow moving"  "not selling"                                         -> stock that isn't moving

Alert requests ("tell me when rice goes below 20", "remind me ...") are NOT taken: they go to the Alerts
workflow through the orchestrator as before.
"""
from __future__ import annotations

import datetime as dt
import math
import re

from rbac import Permission, Role, authorize, get_principal
from workflows.inventory.catalog import load_catalog, suppliers_of
from workflows.inventory.store import db

ALERT_WORDS = re.compile(r"\b(tell me when|let me know|alert|remind|notify me|warn|ping me|message me|"
                         r"when .* (below|under|above|over|less than|more than|drops?|goes|cross))\b")
REPORT = re.compile(r"(weekly |shop |my )?(report|dashboard|summary)( please| pls)?")
REORDER = re.compile(r"\b(what (should|to|do) i (order|buy)|to order|reorder|re-order|running (out|low)|"
                     r"what('s| is)? (low|finishing|over)|low stock|out of stock|shortage|kuraivu|order list)\b|"
                     r"குறைவ|தீர்ந்")
TOP = re.compile(r"\b(top|best|most|fast)\b.*\b(sell|selling|sold|moving|item|items)\b|\bsold (the )?most\b|"
                 r"\bbest ?sellers?\b|அதிகம்")
SLOW = re.compile(r"\b(slow|not (selling|moving)|dead stock|no sales|non moving|unsold)\b")
STOCK = re.compile(r"\b(how (much|many)|stock|left|remaining|balance|available|qty|quantity|irukk?a|irukk?u|"
                   r"evvalavu|evv?a?lo|evlavu|ethana|ethanai)\b|இருப்பு|எவ்வளவு|இருக்கா|இருக்கு|எத்தனை")
# "what's the price of coke?", "coke rate", "coke enna vilai", "how much is one coke"
PRICE = re.compile(r"\b(price|prices|rate|rates|mrp|vilai|velai|cost|costs|selling at)\b|\bhow much (is|are|does|for)\b|"
                   r"விலை")
FILLER = re.compile(r"['’]s\b|\b(how (much|many)|is|are|there|do|does|we|i|you|have|has|of|the|a|an|in|on|at|my|our|"
                    r"shop|stock|left|remaining|balance|available|qty|quantity|now|today|still|any|irukk?a|irukk?u|"
                    r"evvalavu|evv?a?lo|evlavu|ethana|ethanai|please|pls|tell|me|what|whats|check|kg|pcs|units?|"
                    r"price|prices|rate|rates|mrp|vilai|velai|cost|costs|selling|enna|one|per|for|each)\b|"
                    r"இருப்பு|எவ்வளவு|இருக்கா|இருக்கு|இருக்கிறது|எத்தனை|விலை|என்ன|[?!.]")
# money words: "how much upi came today" is a finance question, not a product this shop lacks
MONEY = re.compile(r"\b(upi|sales?|sold|collect\w*|came|received|paid|payments?|cash|money|rs|rupees?|profit|"
                   r"earn\w*|bank|settle\w*|gst|khata|credit|due|expenses?|spent|income)\b|₹")
PERIODS = {"today": 1, "yesterday": 1, "week": 7, "month": 30}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- understanding the question

def _parts(text: str) -> list[str]:
    rest = FILLER.sub(" ", text.lower())
    return [p for p in (" ".join(x.split()) for x in re.split(r",|&|\band\b|\bum\b|/", rest)) if len(p) >= 2]


def _family(part: str, m: str) -> list[str]:
    """A general word or phrase that is part of several product names ("rice", "milk", "sunflower oil") -> all
    of them. A Tamil word for one ("arisi") also takes the products whose English name ENDS in its meaning
    ("Ponni Raw Rice": its Tamil name பச்சரிசி doesn't contain அரிசி). Ends, so "paal" doesn't take Milk Bread."""
    from workflows.inventory.catalog import core_name
    from workflows.inventory.search import _WORD_KEYS, key
    cat = load_catalog(m).values()
    word = re.compile(rf"\b{re.escape(part)}\b")
    hits = [p.sku for p in cat if word.search(p.name.lower()) or any(word.search(a) for a in p.aliases)]
    for _, eng in _WORD_KEYS.get(key(part), []):
        hits += [p.sku for p in cat if p.sku not in hits and re.search(rf"\b{re.escape(eng)}$", core_name(p.name))]
    return hits if len(hits) >= 2 else []


def _named(part: str, m: str) -> list[str]:
    """One part of a question -> the products it names, with the dashboard search's matcher (search.py): English,
    Tamil, Tanglish, any spelling, nicknames ("coke"), kinds of product ("cool drink"), plurals, one-word forms.
    Only real matches: a question has no price to cross-check, and a look-alike answer would be confidently
    wrong ("price coke" once matched Small Onion)."""
    from workflows.inventory.search import search
    # Only exact names, whole words and nicknames. Spelling variants ("horlics", "benadril", "pundu") already
    # match exactly through the sound keys; word starts and typos are refused here ("poondu" ~ Kara Boondi,
    # "pizza" ~ besan) - the dashboard's search box still shows them, where the owner picks from a list.
    hits = [h for h in search(m, part, limit=12) if h["how"] in ("exact", "words", "meaning")]
    if not hits:
        return []
    top = hits[0]["score"]
    return [h["sku"] for h in hits if h["score"] >= top - 4]     # every product that matched as well as the best


def _items(text: str, m: str) -> tuple[list[str], int]:
    """(SKUs named in the question, how many parts were not recognised).
    "poondu, onion and sugar" -> 3 items; "rice" -> every rice the shop sells; "coke" -> Coca-Cola."""
    cat = load_catalog(m)
    out, missed = [], 0
    for part in _parts(text):
        code = part.upper() if part.upper() in cat else None
        skus = [code] if code else (_family(part, m) or _named(part, m))
        missed += not skus
        out += [s for s in skus if s not in out]
    return out, missed


def kind(text: str, m: str | None = None) -> str | None:
    """'reorder' | 'top' | 'slow' | 'item' | None. m (the shop) is needed to recognise item names."""
    t = (text or "").strip().lower()
    if not t or ALERT_WORDS.search(t):
        return None
    if REPORT.fullmatch(t.strip(" ?!.")):
        return "report"
    if REORDER.search(t):
        return "reorder"
    if SLOW.search(t):
        return "slow"
    if TOP.search(t):
        return "top"
    if PRICE.search(t) and not re.search(r"\b(left|remaining|stock)\b", t):
        return None          # prices, price lists, price changes: the shop workflow's (workflows/shop), not stock
    if m is None:
        return None
    named, missed = _items(t, m)
    # a stock word / "?" / a short message, or a list where every part is a product ("garlic, onion and sugar")
    if named and (STOCK.search(t) or t.endswith("?") or len(t.split()) <= 3 or (len(_parts(t)) >= 2 and not missed)):
        return "item"
    if not named and STOCK.search(t) and _parts(t) and not MONEY.search(t):
        return "unknown_item"            # clearly a stock question, but about something this shop doesn't sell
    return None


def _shop_of(phone: str) -> str | None:
    """Their only shop, or the one they chose with "switch to ..." (None if several and not chosen)."""
    p = get_principal(phone)
    return p.acting_business_id() if p else None


def wants(phone: str, text: str) -> bool:
    m = _shop_of(phone)
    if not m or not db().execute("SELECT 1 FROM products WHERE merchant_id=%s LIMIT 1", (m,)).fetchone():
        return False
    return kind(text, m) is not None


# ---------------------------------------------------------------- answers

def answer(phone: str, text: str) -> str | None:
    d = authorize(phone, Permission.INVENTORY_VIEW, business_id=_shop_of(phone))
    if not d:
        return d.reason
    m = d.business_id
    k = kind(text, m)
    if k == "item":
        skus = _items(text, m)[0]
        more = f"\n(+{len(skus) - 8} more - ask for one by name)" if len(skus) > 8 else ""
        return "\n".join(item_line(m, sku) for sku in skus[:8]) + more
    if k == "report":
        if d.role is not Role.OWNER:
            return "The shop report has profit figures, so it goes to the owner only."
        from workflows.inventory import dashboard, report
        return report.message(m, dashboard.link(m, d.user_id))
    if k == "unknown_item":
        names = ", ".join(f'"{p}"' for p in _parts(text))
        return f"I couldn't find {names} in your products. Try the name on your price list, or its code (e.g. B004)."
    if k == "reorder":
        return reorder_list(m)
    if k == "top":
        return top_sellers(m, _period(text))
    if k == "slow":
        return slow_movers(m)
    return None


def _row(m, sku):
    r = db().execute("SELECT qty_on_hand, unit, avg_daily_sales_14d, days_of_cover, status, nearest_expiry, shortfall "
                     "FROM inventory WHERE merchant_id=%s AND sku=%s", (m, sku)).fetchone()
    return dict(zip(("qty_on_hand", "unit", "avg_daily_sales_14d", "days_of_cover", "status", "nearest_expiry",
                     "shortfall"), r), sku=sku) if r else None


def _order(m, sku, row) -> tuple[str, str] | None:
    """(what to order, 'from <supplier> <day> -> arrives <day>') or None when nothing is needed / made in-house."""
    from workflows.inventory.stock_alerts import COVER_TARGET_DAYS, EVALUATOR
    rs = EVALUATOR.restock(m, sku)
    if not rs:
        return None
    wait_lead, sup, order_day, arrive = rs
    qty, avg = _f(row["qty_on_hand"]) or 0.0, _f(row["avg_daily_sales_14d"]) or 0.0
    need = max(0.0, avg * (wait_lead + COVER_TARGET_DAYS) - qty)
    if need <= 0:
        return None
    p, unit = load_catalog(m).get(sku), row["unit"] or ""
    if p and p.pack and p.pack > 1:
        n = math.ceil(need / p.pack)
        what = f"{n} x {p.pack:g} {unit} pack{'s' if n > 1 else ''}"
    else:
        what = f"{math.ceil(need):g} {unit}".strip()
    when = "today" if order_day == dt.date.today() else order_day.strftime("%a")
    return what, f"{sup}, order {when} -> arrives {arrive:%a %d %b}"


def item_line(m: str, sku: str) -> str:
    from workflows.inventory.stock_alerts import EVALUATOR
    p = load_catalog(m)[sku]
    name = f"{p.name} ({p.tamil_name})" if p.tamil_name else p.name
    row = _row(m, sku)
    if not row:
        return f"{name}: not tracked in stock."
    qty, unit = _f(row["qty_on_hand"]) or 0.0, row["unit"] or ""
    avg, cover = _f(row["avg_daily_sales_14d"]) or 0.0, _f(row["days_of_cover"])
    level = EVALUATOR.level(m, row)
    out = f"{name}: {qty:g} {unit} left"
    if avg > 0:
        out += f", about {cover:g} days at ~{avg:.3g} {unit}/day" if cover is not None else ""
    out += {"out_of_stock": ". OUT OF STOCK.", "critical": ". Dangerously low - runs out before a delivery can arrive.",
            "low": ". Running low.", "ok": "."}[level]
    if (_f(row["shortfall"]) or 0) > 0:
        out += f" (a bill sold {_f(row['shortfall']):g} {unit} more than the system had - please recount)"
    exp = row["nearest_expiry"]
    if exp and exp < dt.date.today():
        out += f" Some stock EXPIRED on {exp:%d %b %Y} - please check the shelf."
    elif exp and exp <= dt.date.today() + dt.timedelta(days=30):
        out += f" Nearest expiry {exp:%d %b %Y}."
    if level != "ok" and (o := _order(m, sku, row)):
        out += f" Order {o[0]} from {o[1]}."
    return out


def reorder_list(m: str, limit: int = 15) -> str:
    from workflows.inventory.stock_alerts import EVALUATOR, RANK
    cat = load_catalog(m)
    rows = db().execute("SELECT sku, qty_on_hand, unit, avg_daily_sales_14d, days_of_cover, status, nearest_expiry, "
                        "shortfall FROM inventory WHERE merchant_id=%s AND (status <> 'ok' OR days_of_cover < 7)",
                        (m,)).fetchall()
    found = []
    for r in rows:
        row = dict(zip(("sku", "qty_on_hand", "unit", "avg_daily_sales_14d", "days_of_cover", "status",
                        "nearest_expiry", "shortfall"), r))
        lvl = EVALUATOR.level(m, row)
        if lvl == "ok" or not (_f(row["avg_daily_sales_14d"]) or 0):    # never sells: not urgent
            continue
        found.append((RANK[lvl], _f(row["days_of_cover"]) or 0.0, row, lvl))
    if not found:
        return "Nothing needs ordering right now - every item has enough stock until its next delivery."
    found.sort(key=lambda x: (-x[0], x[1]))
    by_sup: dict[str, list[str]] = {}
    sups = {s["supplier_id"]: s["name"] for s in suppliers_of(m)}
    for _, _, row, lvl in found[:limit]:
        p = cat.get(row["sku"])
        mark = {"out_of_stock": "OUT", "critical": "!!", "low": "low"}[lvl]
        o = _order(m, row["sku"], row)
        line = f"  [{mark}] {p.name if p else row['sku']} - {(_f(row['qty_on_hand']) or 0):g} {row['unit'] or ''} left" + \
               (f" -> order {o[0]}" if o else "")
        key = (o[1] if o else "Made in-house / no supplier") if p else "Other"
        if p and p.supplier_id and o:
            key = f"{sups.get(p.supplier_id, p.supplier_id)}: {o[1].split(', ', 1)[1]}"
        by_sup.setdefault(key, []).append(line)
    head = f"{len(found)} item{'s' if len(found) > 1 else ''} to order" + \
           (f" (showing the {limit} most urgent)" if len(found) > limit else "") + ". !! = runs out before delivery."
    return head + "\n" + "\n".join(f"{k}\n" + "\n".join(v) for k, v in by_sup.items())


def _period(text: str) -> str:
    t = text.lower()
    return next((p for p in PERIODS if p in t), "week")


def top_sellers(m: str, period: str = "week", n: int = 5) -> str:
    """Best sellers by revenue. If the shop has no sales in the period, uses the last period that has some."""
    last = db().execute("SELECT max(ts)::date FROM sales WHERE merchant_id=%s AND status='completed'", (m,)).fetchone()[0]
    if not last:
        return "No sales recorded yet."
    days = PERIODS[period]
    end = dt.date.today() + dt.timedelta(days=1) if period != "yesterday" else dt.date.today()
    note = ""
    if last < end - dt.timedelta(days=days):          # nothing in the asked period: show the latest one with data
        end = last + dt.timedelta(days=1)
        note = f" (no sales recorded since {last:%d %b}; showing the last {days} day{'s' if days > 1 else ''} with sales)"
    start = end - dt.timedelta(days=days)
    rows = db().execute(
        """SELECT si.sku, sum(si.qty), sum(si.amount) FROM sale_items si JOIN sales s USING (sale_id)
           WHERE s.merchant_id=%s AND s.status='completed' AND s.ts >= %s AND s.ts < %s
           GROUP BY si.sku ORDER BY sum(si.amount) DESC NULLS LAST LIMIT %s""", (m, start, end, n)).fetchall()
    if not rows:
        return f"No sales between {start:%d %b} and {end - dt.timedelta(days=1):%d %b}."
    cat = load_catalog(m)
    label = {1: f"{start:%d %b}", 7: f"{start:%d %b} - {end - dt.timedelta(days=1):%d %b}",
             30: f"{start:%d %b} - {end - dt.timedelta(days=1):%d %b}"}[days]
    lines = [f"  {i}. {cat[s].name if s in cat else s} - {float(q):g} {cat[s].unit if s in cat else ''}, "
             f"Rs.{float(a or 0):,.0f}" for i, (s, q, a) in enumerate(rows, 1)]
    return f"Top sellers {label}{note}:\n" + "\n".join(lines)


def slow_movers(m: str, n: int = 8) -> str:
    """Stock on the shelf that has not sold in the last 30 days of sales data, by value held."""
    last = db().execute("SELECT max(ts) FROM sales WHERE merchant_id=%s", (m,)).fetchone()[0]
    if not last:
        return "No sales recorded yet."
    rows = db().execute(
        """SELECT i.sku, i.qty_on_hand, i.unit, i.qty_on_hand * coalesce(p.landed_cost, 0) AS held
           FROM inventory i JOIN products p USING (merchant_id, sku)
           WHERE i.merchant_id=%s AND i.qty_on_hand > 0 AND NOT EXISTS (
                 SELECT 1 FROM sale_items si JOIN sales s USING (sale_id)
                 WHERE s.merchant_id=i.merchant_id AND si.sku=i.sku AND s.ts > %s::timestamp - interval '30 days')
           ORDER BY held DESC LIMIT %s""", (m, last, n)).fetchall()
    if not rows:
        return "Everything on the shelf sold at least once in the last 30 days."
    cat = load_catalog(m)
    lines = [f"  {cat[s].name if s in cat else s} - {float(q):g} {u or ''} (Rs.{float(h):,.0f} of stock)"
             for s, q, u, h in rows]
    return f"Not sold in the 30 days to {last:%d %b}:\n" + "\n".join(lines)

