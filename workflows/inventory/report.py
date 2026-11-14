"""Shop report: the numbers behind the Sunday WhatsApp summary and the dashboard page (the same numbers in both).

    build(merchant_id, period="week") -> dict      everything the page shows, plus `insights` (plain sentences)
    message(merchant_id, link) -> str               the WhatsApp summary: 4-5 insights + the dashboard link
    item_detail(merchant_id, sku) -> dict           one item over the last 12 months

Every number is computed here with SQL; nothing is written by an LLM.

"Earned" = selling price minus what the shop paid for the item, using the cost in force on the day of each sale
(price_history). Rent and salaries are not in it, so it is never called "net profit". Items the shop makes itself
(products.made_in_house, e.g. the bakery's cakes) have no purchase cost: they show sales only.

Periods end on the shop's "today": today, or - when the shop has no sales in the last 7 days (the demo data stops
on 31 Oct 2026) - the last day that has sales. Every period says its dates, so this is never hidden.
    week     7 days                         vs the 7 days before
    month    1st of the month to "today"     vs the same days of the previous month
    quarter  90 days                        vs the 90 days before
    year     365 days                       vs the 365 days before
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from workflows.inventory.catalog import load_catalog, merchant
from workflows.inventory.store import db

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
PERIODS = ("week", "month", "quarter", "year")
PREV_LABEL = {"week": "the week before", "month": "the same days last month", "quarter": "the 90 days before",
              "year": "the year before"}
TOP_N = 5
_cache: dict = {}
_cache_lock = threading.Lock()
CACHE_S = 600


# ---------------------------------------------------------------- formatting (Indian style)

def inr(x, short: bool = True) -> str:
    """12345678 -> '₹1.23 crore', 871000 -> '₹8.71 lakh', 34311 -> '₹34,311' (short=False: always full)."""
    x = float(x or 0)
    if short and abs(x) >= 1e7:
        return f"₹{x / 1e7:.2f} crore"
    if short and abs(x) >= 1e5:
        return f"₹{x / 1e5:.2f} lakh"
    neg, n = x < 0, f"{abs(round(x)):d}"
    head, tail = n[:-3], n[-3:]
    while len(head) > 2:
        tail = f"{head[-2:]},{tail}"
        head = head[:-2]
    return ("-" if neg else "") + "₹" + (f"{head},{tail}" if head else tail)


def pct(a, b) -> float | None:
    return None if not b else round(100 * (float(a) - float(b)) / float(b), 1)


def _f(x):
    return float(x) if x is not None else None


# ---------------------------------------------------------------- periods

@dataclass(frozen=True)
class Period:
    kind: str
    start: dt.date          # inclusive
    end: dt.date            # exclusive
    prev_start: dt.date
    prev_end: dt.date

    @property
    def label(self) -> str:
        last = self.end - dt.timedelta(days=1)
        return f"{self.start:%d %b} - {last:%d %b %Y}" if self.start.year == last.year else \
            f"{self.start:%d %b %Y} - {last:%d %b %Y}"

    @property
    def days(self) -> int:
        return (self.end - self.start).days


def shop_today(m: str, today: dt.date | None = None) -> dt.date:
    today = today or dt.datetime.now(TZ).date()
    last = db().execute("SELECT max(ts)::date FROM sales WHERE merchant_id=%s AND status='completed' AND ts < %s",
                        (m, today + dt.timedelta(days=1))).fetchone()[0]
    if last is None:
        return today
    return today if (today - last).days < 7 else last


def period(m: str, kind: str = "week", today: dt.date | None = None) -> Period:
    if kind not in PERIODS:
        raise ValueError(f"period must be one of {PERIODS}")
    t = shop_today(m, today)
    end = t + dt.timedelta(days=1)
    if kind == "month":
        start = t.replace(day=1)
        prev_start = (start - dt.timedelta(days=1)).replace(day=1)
        prev_end = min(prev_start + (end - start), start)
        return Period(kind, start, end, prev_start, prev_end)
    n = {"week": 7, "quarter": 90, "year": 365}[kind]
    start = end - dt.timedelta(days=n)
    return Period(kind, start, end, start - dt.timedelta(days=n), start)


# ---------------------------------------------------------------- queries

_ITEMS_SQL = """
WITH ph AS (
  SELECT sku, landed_cost, effective_from,
         coalesce(lead(effective_from) OVER (PARTITION BY sku ORDER BY effective_from), 'infinity'::date) AS until
  FROM price_history WHERE merchant_id = %(m)s)
SELECT si.sku, sum(si.qty), sum(si.amount),
       sum(si.amount - si.qty * coalesce(ph.landed_cost, p.landed_cost)), count(DISTINCT s.sale_id)
FROM sales s JOIN sale_items si USING (sale_id)
JOIN products p ON p.merchant_id = s.merchant_id AND p.sku = si.sku
LEFT JOIN ph ON ph.sku = si.sku AND s.ts::date >= ph.effective_from AND s.ts::date < ph.until
WHERE s.merchant_id = %(m)s AND s.status = 'completed' AND s.ts >= %(a)s AND s.ts < %(b)s
GROUP BY si.sku
"""


def _cached(key, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_S:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


def item_stats(m: str, a: dt.date, b: dt.date) -> dict:
    """sku -> {qty, revenue, earned (None if made in-house), bills}."""
    def run():
        cat = load_catalog(m)
        out = {}
        for sku, qty, rev, earned, bills in db().execute(_ITEMS_SQL, {"m": m, "a": a, "b": b}).fetchall():
            own = _made_in_house(m, sku)
            out[sku] = {"qty": float(qty or 0), "revenue": float(rev or 0),
                        "earned": None if own or earned is None or sku not in cat else float(earned),
                        "bills": bills}
        return out
    return _cached(("items", m, a, b), run)


def _made_in_house(m: str, sku: str) -> bool:
    flags = _cached(("own", m), lambda: dict(db().execute(
        "SELECT sku, coalesce(made_in_house, false) FROM products WHERE merchant_id=%s", (m,)).fetchall()))
    return bool(flags.get(sku))


def _sellable(m: str) -> list[str]:
    return _cached(("sellable", m), lambda: [r[0] for r in db().execute(
        "SELECT sku FROM products WHERE merchant_id=%s AND sell_price IS NOT NULL AND NOT coalesce(is_raw_material, false)",
        (m,)).fetchall()])


def _name(m: str, sku: str) -> str:
    p = load_catalog(m).get(sku)
    return (f"{p.name} ({p.tamil_name})" if p.tamil_name else p.name) if p else sku


def _row(m, sku, s):
    margin = round(100 * s["earned"] / s["revenue"], 1) if s.get("earned") is not None and s["revenue"] else None
    p = load_catalog(m).get(sku)
    return {"sku": sku, "name": p.name if p else sku, "ta": p.tamil_name if p else "", "unit": p.unit if p else "",
            "qty": round(s["qty"], 3), "revenue": round(s["revenue"]), "earned": None if s.get("earned") is None
            else round(s["earned"]), "margin": margin}


def lost_sales(m: str, a: dt.date, b: dt.date) -> list[dict]:
    rows = db().execute(
        """SELECT e.sku, count(*), sum(e.qty_wanted), sum(e.qty_wanted * p.sell_price)
           FROM stockout_events e JOIN products p USING (merchant_id, sku)
           WHERE e.merchant_id=%s AND e.ts >= %s AND e.ts < %s GROUP BY e.sku ORDER BY 4 DESC NULLS LAST""",
        (m, a, b)).fetchall()
    return [{"sku": s, "name": load_catalog(m)[s].name if s in load_catalog(m) else s,
             "ta": load_catalog(m)[s].tamil_name if s in load_catalog(m) else "",
             "times": n, "qty": float(q or 0), "value": round(float(v or 0))} for s, n, q, v in rows]


def daily(m: str, a: dt.date, b: dt.date) -> list[dict]:
    rows = db().execute(
        """SELECT d::date, coalesce(x.rev, 0), coalesce(x.bills, 0), c.festival
           FROM generate_series(%s::date, %s::date - 1, interval '1 day') d
           LEFT JOIN (SELECT ts::date AS sday, sum(total) AS rev, count(*) AS bills FROM sales
                      WHERE merchant_id=%s AND status='completed' AND ts >= %s AND ts < %s GROUP BY 1) x ON x.sday = d::date
           LEFT JOIN calendar c ON c.date = d::date ORDER BY 1""", (a, b, m, a, b)).fetchall()
    return [{"date": d.isoformat(), "revenue": round(float(r)), "bills": n, "festival": f or None} for d, r, n, f in rows]


def heatmap(m: str, a: dt.date, b: dt.date) -> dict:
    """Average sales per weekday x hour (Mon=1..Sun=7), and per weekday."""
    rows = db().execute(
        """SELECT extract(isodow FROM ts)::int, extract(hour FROM ts)::int, sum(total) FROM sales
           WHERE merchant_id=%s AND status='completed' AND ts >= %s AND ts < %s GROUP BY 1, 2""", (m, a, b)).fetchall()
    weeks = max(1, (b - a).days / 7)
    cells = [{"dow": d, "hour": h, "avg": round(float(v) / weeks)} for d, h, v in rows]
    by_day = {}
    for c in cells:
        by_day[c["dow"]] = by_day.get(c["dow"], 0) + c["avg"]
    return {"cells": cells, "by_day": [{"dow": d, "avg": by_day.get(d, 0)} for d in range(1, 8)]}


def pay_mix(m: str, a: dt.date, b: dt.date) -> list[dict]:
    rows = db().execute("""SELECT payment_mode, sum(total), count(*) FROM sales WHERE merchant_id=%s
                           AND status='completed' AND ts >= %s AND ts < %s GROUP BY 1 ORDER BY 2 DESC""",
                        (m, a, b)).fetchall()
    return [{"mode": md, "amount": round(float(v)), "bills": n} for md, v, n in rows]


def khata(m: str, today: dt.date) -> dict:
    if not db().execute("SELECT to_regclass('public.v_khata_balance') IS NOT NULL").fetchone()[0]:
        return {"total": 0, "customers": 0, "top": []}
    rows = db().execute("""SELECT name, balance, last_entry_at FROM v_khata_balance
                           WHERE merchant_id=%s AND balance > 0 ORDER BY balance DESC""", (m,)).fetchall()
    return {"total": round(sum(float(r[1]) for r in rows)), "customers": len(rows),
            "top": [{"name": n, "balance": round(float(b)), "days": (today - t.date()).days if t else None}
                    for n, b, t in rows[:8]]}


# ---------------------------------------------------------------- the report

def build(m: str, kind: str = "week", today: dt.date | None = None) -> dict:
    p = period(m, kind, today)
    cur, prev = item_stats(m, p.start, p.end), item_stats(m, p.prev_start, p.prev_end)
    rev, prev_rev = sum(s["revenue"] for s in cur.values()), sum(s["revenue"] for s in prev.values())
    earned = sum(s["earned"] for s in cur.values() if s["earned"] is not None)
    earned_rev = sum(s["revenue"] for s in cur.values() if s["earned"] is not None)   # sales that have a cost
    prev_earned = sum(s["earned"] for s in prev.values() if s["earned"] is not None)
    bills = db().execute("SELECT count(*) FROM sales WHERE merchant_id=%s AND status='completed' AND ts >= %s AND ts < %s",
                         (m, p.start, p.end)).fetchone()[0]
    rows = [_row(m, sku, cur.get(sku, {"qty": 0, "revenue": 0, "earned": None if _made_in_house(m, sku) else 0}))
            for sku in sorted(set(_sellable(m)) | set(cur))]
    sold = [r for r in rows if r["revenue"] > 0]
    with_cost = [r for r in rows if r["earned"] is not None]
    shop_margin = round(100 * earned / earned_rev, 1) if earned_rev else None
    # sells a lot, earns little: among the top sellers, margin under 2/3 of the shop's
    busy_thin = [r for r in sorted(sold, key=lambda r: -r["revenue"])[:15]
                 if r["margin"] is not None and shop_margin and r["margin"] < shop_margin * 2 / 3][:TOP_N]
    drops = []
    for sku, s in cur.items():
        before = prev.get(sku)
        if s["earned"] is None or not before or before["earned"] is None or before["earned"] < 300:
            continue
        d = s["earned"] - before["earned"]
        if d < 0 and -d >= 0.2 * before["earned"]:
            drops.append({**_row(m, sku, s), "before": round(before["earned"]), "change": round(d)})
    drops.sort(key=lambda r: r["change"])
    lost = lost_sales(m, p.start, p.end)
    hm = heatmap(m, p.start, p.end)
    dl = daily(m, p.start, p.end)
    rep = {
        "merchant_id": m, "shop": merchant(m)["name"], "shop_ta": merchant(m)["tamil_name"],
        "category": merchant(m)["category"],
        "period": {"kind": kind, "label": p.label, "start": p.start.isoformat(), "end": p.end.isoformat(),
                   "days": p.days, "compared_with": PREV_LABEL[kind],
                   "is_latest_data": p.end - dt.timedelta(days=1) < (today or dt.datetime.now(TZ).date())},
        "festivals": sorted({d["festival"].replace(" (build-up)", "") for d in dl
                             if d["festival"]}),
        "totals": {"revenue": round(rev), "earned": round(earned), "margin": shop_margin, "bills": bills,
                   "earned_on_revenue": round(earned_rev),   # sales of items that have a purchase cost
                   "avg_bill": round(rev / bills) if bills else 0, "revenue_change": pct(rev, prev_rev),
                   "earned_change": pct(earned, prev_earned), "prev_revenue": round(prev_rev),
                   "prev_earned": round(prev_earned)},
        "made_in_house_note": any(_made_in_house(m, r["sku"]) for r in sold),
        "top_sold": sorted(sold, key=lambda r: -r["revenue"])[:TOP_N],
        "top_earned": sorted(with_cost, key=lambda r: -(r["earned"] or 0))[:TOP_N],
        "least_sold": sorted(rows, key=lambda r: (r["revenue"], r["name"]))[:TOP_N],
        "least_earned": sorted([r for r in with_cost if r["revenue"] > 0], key=lambda r: r["earned"])[:TOP_N],
        "busy_thin": busy_thin, "earning_drops": drops[:TOP_N],
        "lost_sales": {"total": sum(x["value"] for x in lost), "times": sum(x["times"] for x in lost), "items": lost[:8]},
        "daily": dl, "heatmap": hm, "pay_mix": pay_mix(m, p.start, p.end),
        "khata": khata(m, p.end - dt.timedelta(days=1)),
        "items": [{"sku": r["sku"], "name": r["name"], "ta": r["ta"]} for r in rows],
    }
    rep["insights"] = insights(rep)
    return rep


DAYS = ["", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _hours(cells) -> str:
    by_hour = {}
    for c in cells:
        by_hour[c["hour"]] = by_hour.get(c["hour"], 0) + c["avg"]
    top = sorted(sorted(by_hour, key=lambda h: -by_hour[h])[:3])
    fmt = lambda h: f"{(h - 1) % 12 + 1} {'am' if h < 12 else 'pm'}"
    names = [fmt(h) for h in top]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _made_in_house_by_name(rep: dict, sku: str) -> bool:
    return _made_in_house(rep["merchant_id"], sku)


def insights(rep: dict) -> list[dict]:
    """The 4-5 most useful facts, each a plain sentence + (optional) what to do. Only facts that apply."""
    t, out = rep["totals"], []
    if t["revenue"] <= 0:
        return [{"key": "no_sales", "text": f"No sales recorded for {rep['period']['label']}.", "action": None}]
    ch = t["revenue_change"]
    trend = "" if ch is None else (f" {abs(ch):g}% more than {rep['period']['compared_with']}." if ch > 0 else
                                   f" {abs(ch):g}% less than {rep['period']['compared_with']}." if ch < 0 else
                                   f" Same as {rep['period']['compared_with']}.")
    if t["margin"] is None:
        earned = ""
    elif t["earned_on_revenue"] >= 0.8 * t["revenue"]:
        earned = f", earned {inr(t['earned'])} on items ({t['margin']:g}%)"
    else:   # most sales are things the shop makes itself (no purchase cost): say what the figure covers
        earned = (f". On ready-made items you buy and resell, you earned {inr(t['earned'])} ({t['margin']:g}%); "
                  "things you make yourself show sales only")
    fests = rep.get("festivals") if rep["period"]["days"] <= 31 else []      # a year has all of them: not news
    fest = f" Festival time: {', '.join(fests[:2])}." if fests else ""
    out.append({"key": "totals", "text": f"Sales {inr(t['revenue'])}{earned}.{trend}{fest}", "action": None})
    lost = rep["lost_sales"]
    if lost["total"] >= 500 and lost["items"]:
        top = lost["items"][0]
        made = _made_in_house_by_name(rep, top["sku"])
        out.append({"key": "lost", "text": f"You lost about {inr(lost['total'])} of sales because items ran out. "
                                           f"Biggest: {top['name']}, {inr(top['value'])} "
                                           f"(asked for {top['times']} times when out of stock).",
                    "action": f"Make more {top['name']}." if made else f"Order {top['name']} earlier."})
    if rep["top_earned"] and rep["top_earned"][0]["earned"]:
        best = rep["top_earned"][0]
        text = f"Best earner: {best['name']}, {inr(best['earned'])} earned."
        thin = rep["busy_thin"][0] if rep["busy_thin"] else None
        if thin and thin["sku"] != best["sku"]:
            text += f" {thin['name']} sells a lot ({inr(thin['revenue'])}) but earns only {thin['margin']:g}%."
        out.append({"key": "earner", "text": text, "action": None})
    if rep["earning_drops"]:
        d = rep["earning_drops"][0]
        out.append({"key": "drop", "text": f"Earnings on {d['name']} fell {inr(-d['change'])} compared with "
                                           f"{rep['period']['compared_with']}.",
                    "action": "Check its buying price and selling price."})
    by_day = sorted(rep["heatmap"]["by_day"], key=lambda x: -x["avg"])
    if by_day and by_day[0]["avg"]:
        out.append({"key": "busy", "text": f"Busiest: {DAYS[by_day[0]['dow']]}s, and around "
                                           f"{_hours(rep['heatmap']['cells'])}.",
                    "action": "Keep extra hands and full shelves then."})
    k = rep["khata"]
    if k["total"] >= 500:
        out.append({"key": "khata", "text": f"{inr(k['total'])} is pending on khata from {k['customers']} "
                                            f"customer{'s' if k['customers'] != 1 else ''}.",
                    "action": "Follow up with the oldest dues."})
    order = ["totals", "lost", "earner", "drop", "khata", "busy"]
    out.sort(key=lambda i: order.index(i["key"]) if i["key"] in order else 99)
    return out[:5]


def message(m: str, link: str, kind: str = "week", today: dt.date | None = None) -> str:
    rep = build(m, kind, today)
    nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    lines = [f"📊 {rep['shop']} – {rep['period']['label']}", ""]
    for n, i in zip(nums, rep["insights"]):
        lines.append(f"{n} {i['text']}" + (f"\n   → {i['action']}" if i["action"] else ""))
        lines.append("")
    lines.append(f"Full report 👉 {link}")
    return "\n".join(lines)


# ---------------------------------------------------------------- one item

def item_detail(m: str, sku: str, today: dt.date | None = None) -> dict | None:
    cat = load_catalog(m)
    if sku not in cat:
        return None
    t = shop_today(m, today)
    end = t + dt.timedelta(days=1)
    months = []
    first = (end.replace(day=1) - dt.timedelta(days=360)).replace(day=1)   # 12 whole months
    a = first
    while a < end:
        b = min((a + dt.timedelta(days=32)).replace(day=1), end)
        s = item_stats(m, a, b).get(sku, {"qty": 0, "revenue": 0, "earned": None})
        months.append({"month": a.strftime("%b %y"), "qty": round(s["qty"], 3), "revenue": round(s["revenue"]),
                       "earned": None if s["earned"] is None else round(s["earned"])})
        a = b
    inv = db().execute("SELECT qty_on_hand, unit, days_of_cover, status FROM inventory WHERE merchant_id=%s AND sku=%s",
                       (m, sku)).fetchone()
    outs = db().execute("""SELECT count(*), coalesce(sum(qty_wanted), 0) FROM stockout_events
                           WHERE merchant_id=%s AND sku=%s AND ts >= %s AND ts < %s""",
                        (m, sku, first, end)).fetchone()
    prices = db().execute("SELECT effective_from, sell_price, landed_cost FROM price_history WHERE merchant_id=%s "
                          "AND sku=%s ORDER BY effective_from", (m, sku)).fetchall()
    p = cat[sku]
    return {"sku": sku, "name": p.name, "ta": p.tamil_name, "unit": p.unit, "made_in_house": _made_in_house(m, sku),
            "months": months,
            "stock": None if not inv else {"qty": _f(inv[0]), "unit": inv[1], "days": _f(inv[2]), "status": inv[3]},
            "stockouts": {"times": outs[0], "qty": float(outs[1])},
            "prices": [{"from": d.isoformat(), "sell": _f(s), "cost": _f(c)} for d, s, c in prices]}
