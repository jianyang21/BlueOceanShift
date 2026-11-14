"""
Synthetic Paytm UPI history for the demo businesses (no public merchant-level UPI data exists).

    python -m data.synthetic.generate --days 365 --seed 42 [--business biz_sharma] [--reset]

Deterministic: the same seed and the same "today" (IST) give identical rows. Dates are relative to
today, and today has data up to the current hour. Run `python -m db.seed` first (it creates the
businesses). The planted demo scenarios, and the SQL to check each, are in data/synthetic/SCENARIOS.md.

Calibration: the national P2M average ticket was about Rs 653 (Worldline, Jun 2023); small shops run
lower, so each profile below has its own median. Amounts are whole rupees.
"""
from __future__ import annotations

import argparse
import math
import os
import random
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

from data.synthetic.festivals import festival_multiplier

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))

# Share of the day's payments in each hour, 0-23.
KIRANA_HOURS = [0, 0, 0, 0, 0, 0, 2, 8, 10, 9, 6, 4, 4, 3, 3, 3, 4, 6, 9, 10, 9, 6, 2, 0]     # peaks 7-10, 18-21
SUPERMARKET_HOURS = [0, 0, 0, 0, 0, 0, 0, 0, 2, 4, 6, 7, 7, 6, 5, 5, 6, 8, 10, 10, 9, 7, 3, 0]
VEG_HOURS = [0, 0, 0, 0, 0, 2, 8, 10, 10, 8, 5, 3, 2, 2, 2, 3, 5, 8, 9, 7, 4, 1, 0, 0]

# One dict per business; edit freely. weekday: multipliers Monday..Sunday.
# planned: (name, schedule, weekday 0=Mon, day_of_month, amount); amount None = set by a planted scenario.
PROFILES: dict[str, dict] = {
    "biz_sharma": dict(
        code="SH", daily_credits=60, median=150, sigma=0.75, hours=KIRANA_HOURS,
        weekday=[0.95, 0.9, 0.9, 0.95, 1.0, 1.1, 1.3], regulars=40, failed_rate=0.015,
        family=[("Suresh Sharma", "suresh.sharma@okdemo"), ("Kamla Sharma", "kamla.s@ybldemo")],
        planned=[("Aavin milk (dairy)", "weekly", 0, None, None), ("Shop rent", "monthly", None, 5, 15000)],
    ),
    "biz_megamart": dict(
        code="MM", daily_credits=600, median=650, sigma=0.8, hours=SUPERMARKET_HOURS,
        weekday=[0.9, 0.85, 0.85, 0.9, 1.0, 1.2, 1.3], regulars=50, failed_rate=0.02,
        family=[("Rajesh Kulkarni", "rajesh.k@okdemo"), ("Sunanda Kulkarni", "sunanda.k@paytmdemo"),
                ("Amit Kulkarni", "amit.kulkarni@ybldemo")],
        planned=[("FMCG distributor", "weekly", 3, None, 180000), ("Shop rent", "monthly", None, 1, 250000)],
    ),
    "biz_selvi_veg": dict(
        code="SV", daily_credits=110, median=70, sigma=0.6, hours=VEG_HOURS,
        weekday=[1.0, 1.0, 1.0, 1.0, 1.0, 1.1, 1.15], regulars=45, failed_rate=0.01,
        family=[("Murugan K", "murugan.k@okdemo"), ("Kavitha M", "kavitha.m@ibldemo")],
        planned=[("Koyambedu wholesale market", "weekly", 0, None, 45000), ("Stall rent", "monthly", None, 5, 3000)],
        twelve_month_total=3_200_000,  # 80% of the Rs 40 lakh GST threshold for goods
    ),
}

TAMIL_NAMES = ["Murugan", "Lakshmi", "Karthik", "Arun", "Kavitha", "Senthil", "Meenakshi", "Ganesh", "Saravanan",
               "Revathi", "Vijay", "Anitha", "Bala", "Divya", "Kumar", "Malathi", "Prakash", "Suganya", "Muthu",
               "Kalaiselvi", "Raja", "Jothi", "Ilango", "Pavithra", "Selvam"]
HINDI_NAMES = ["Rahul", "Pooja", "Amit", "Neha", "Sanjay", "Sunita", "Vikram", "Anjali", "Rohit", "Kavita",
               "Manoj", "Rekha", "Deepak", "Geeta", "Ajay", "Shalini", "Rakesh", "Nisha", "Suresh", "Asha"]
HANDLES = ["okdemo", "ybldemo", "paytmdemo", "ibldemo"]  # fake banks: never real-looking handles

# Planted scenario numbers (SCENARIOS.md)
SHARMA_SLOW_DAY_TOTAL = 4_620       # 2 days ago: sales under Rs 5,000
SHARMA_YESTERDAY_VS_LAST_WEEK = 1.12
SELVI_GAP_DAYS, SELVI_STOPPED_DAYS_AGO = 4, 11
DAIRY_SHORTFALL = 4_000
MEGAMART_LAST_WEEK_VS_WEEK_BEFORE = 0.80


class Txn(NamedTuple):
    txn_id: str
    business_id: str
    ts: datetime
    amount: int
    direction: str          # credit | debit
    status: str             # success | failed
    payer_vpa: str
    payer_name: str
    counterparty_type: str  # customer | personal | supplier


class Planned(NamedTuple):
    business_id: str
    name: str
    amount: int
    schedule: str           # weekly | monthly
    weekday: Optional[int]
    day_of_month: Optional[int]


@dataclass
class Regular:
    name: str
    vpa: str
    gap: int                # usual days between visits
    spend: float            # multiplier on the shop's median ticket
    next_visit: date
    fixed: bool = False                 # planted: always exactly `gap` days apart
    last_visit: Optional[date] = None   # planted: stops coming after this day


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #
def generate(business_id: str, days: int = 365, seed: int = 42,
             now: Optional[datetime] = None) -> tuple[list[Txn], list[Planned]]:
    """All rows for one business: `days` days ending today (IST), today only up to the current hour."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    today = now.date()
    p = PROFILES[business_id]
    rng = random.Random(f"{seed}:{business_id}")
    first_day = today - timedelta(days=days - 1)
    regulars = _make_regulars(rng, p, business_id, first_day, today)

    txns: list[Txn] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        weights = [w if (day < today or h < now.hour) else 0 for h, w in enumerate(p["hours"])]
        share = sum(weights) / sum(p["hours"])
        expected = (p["daily_credits"] * p["weekday"][day.weekday()] * (1.1 if day.day <= 5 else 1.0)
                    * festival_multiplier(day) * rng.gauss(1.0, 0.08) * share)
        visitors = [r for r in regulars if _visits(rng, r, day)]
        seq = 0

        def add(amount: int, name: str, vpa: str, kind: str = "customer", status: str = "success") -> None:
            nonlocal seq
            hour = rng.choices(range(24), weights=weights)[0]
            ts = datetime(day.year, day.month, day.day, hour, rng.randrange(60), rng.randrange(60), tzinfo=TZ)
            txns.append(Txn(f"{p['code']}{day:%y%m%d}{seq:05d}", business_id, ts, amount, "credit", status,
                            vpa, name, kind))
            seq += 1

        if share == 0:
            continue  # today, before the shop opens
        for r in visitors:
            add(_amount(rng, p["median"] * r.spend, p["sigma"]), r.name, r.vpa, status=_status(rng, p))
        for _ in range(max(0, round(expected) - len(visitors))):
            name = rng.choice(TAMIL_NAMES + HINDI_NAMES)
            vpa = f"{name.lower()}{rng.randrange(100, 9999)}@{rng.choice(HANDLES)}"
            add(_amount(rng, p["median"], p["sigma"]), name, vpa, status=_status(rng, p))
        if rng.random() < 0.1:  # a few personal transfers a month, in round amounts
            name, vpa = rng.choice(p["family"])
            add(rng.choice([5000, 10000]), name, vpa, kind="personal")

    txns.sort(key=lambda t: t.ts)
    if days >= 35:  # the planted scenarios need a few weeks of history
        _plant(business_id, txns, today)
    planned = _planned(business_id, txns, today)
    txns += _supplier_debits(rng, p, planned, first_day, today)
    return txns, planned


def _make_regulars(rng: random.Random, p: dict, business_id: str, first_day: date, today: date) -> list[Regular]:
    regulars, used = [], set()
    if business_id == "biz_sharma":  # planted: Selvi came every 4 days, then stopped 11 days ago
        last = today - timedelta(days=SELVI_STOPPED_DAYS_AGO)
        start = last - timedelta(days=SELVI_GAP_DAYS * ((last - first_day).days // SELVI_GAP_DAYS))
        regulars.append(Regular("Selvi", "selvi.m@okdemo", SELVI_GAP_DAYS, 1.3, start, fixed=True, last_visit=last))
        used.add("selvi.m@okdemo")
    while len(regulars) < p["regulars"]:
        name = rng.choice(TAMIL_NAMES + HINDI_NAMES)
        vpa = f"{name.lower()}.{chr(97 + rng.randrange(26))}@{rng.choice(HANDLES)}"
        if vpa in used:
            continue
        used.add(vpa)
        gap = rng.choices(range(1, 8), weights=[4, 3, 2, 2, 1, 1, 1])[0]
        regulars.append(Regular(name, vpa, gap, rng.uniform(0.6, 1.8), first_day + timedelta(days=rng.randrange(gap))))
    return regulars


def _visits(rng: random.Random, r: Regular, day: date) -> bool:
    """Does this regular pay today? Their usual gap with a day of jitter (planted ones: exact)."""
    if day != r.next_visit or (r.last_visit and day > r.last_visit):
        return False
    jitter = 0 if r.fixed else rng.choice([-1, 0, 0, 0, 1])
    r.next_visit = day + timedelta(days=max(1, r.gap + jitter))
    return True


def _amount(rng: random.Random, median: float, sigma: float) -> int:
    return max(5, round(rng.lognormvariate(math.log(median), sigma)))


def _status(rng: random.Random, p: dict) -> str:
    return "failed" if rng.random() < p["failed_rate"] else "success"


# --------------------------------------------------------------------------- #
# Planted scenarios
# --------------------------------------------------------------------------- #
def is_sale(t: Txn) -> bool:
    return t.direction == "credit" and t.status == "success" and t.counterparty_type == "customer"


def daily_sales(txns: list[Txn]) -> dict[date, int]:
    totals: dict[date, int] = {}
    for t in txns:
        if is_sale(t):
            d = t.ts.astimezone(TZ).date()
            totals[d] = totals.get(d, 0) + t.amount
    return totals


def _sales_by_day(txns: list[Txn]) -> dict[date, list[int]]:
    """Positions of each day's sales in txns (scaling keeps dates, so this stays valid)."""
    index: dict[date, list[int]] = {}
    for i, t in enumerate(txns):
        if is_sale(t):
            index.setdefault(t.ts.astimezone(TZ).date(), []).append(i)
    return index


def _scale_day(txns: list[Txn], idx: list[int], target: int) -> None:
    """Scale one day's sales (positions idx) so they add up to exactly `target` (whole rupees)."""
    current = sum(txns[i].amount for i in idx)
    if not idx or current == 0:
        return
    for i in idx:
        txns[i] = txns[i]._replace(amount=max(1, round(txns[i].amount * target / current)))
    biggest = max(idx, key=lambda i: txns[i].amount)
    txns[biggest] = txns[biggest]._replace(amount=txns[biggest].amount + target - sum(txns[i].amount for i in idx))


def projected_collections(daily: dict[date, int], today: date) -> float:
    """Expected sales from today up to (not including) next Monday: for each of those days, the average
    of the same weekday over the previous 4 weeks. The same rule as the SQL in SCENARIOS.md."""
    ahead = [today + timedelta(days=i) for i in range(8 - today.isoweekday())]
    return sum(sum(daily.get(d - timedelta(days=7 * k), 0) for k in (1, 2, 3, 4)) / 4 for d in ahead)


def _plant(business_id: str, txns: list[Txn], today: date) -> None:
    day = lambda n: today - timedelta(days=n)  # noqa: E731  (n days ago)
    index, totals = _sales_by_day(txns), daily_sales(txns)
    if business_id == "biz_sharma":
        _scale_day(txns, index.get(day(2), []), SHARMA_SLOW_DAY_TOTAL)
        _scale_day(txns, index.get(day(1), []), round(totals.get(day(8), 0) * SHARMA_YESTERDAY_VS_LAST_WEEK))
    elif business_id == "biz_megamart":
        last = sum(totals.get(day(n), 0) for n in range(1, 8))
        before = sum(totals.get(day(n), 0) for n in range(8, 15))
        factor = MEGAMART_LAST_WEEK_VS_WEEK_BEFORE * before / last if last else 1
        for n in range(1, 8):
            _scale_day(txns, index.get(day(n), []), round(totals.get(day(n), 0) * factor))
    elif business_id == "biz_selvi_veg":
        window = [d for d in totals if d > today - timedelta(days=365)]
        factor = PROFILES[business_id]["twelve_month_total"] / sum(totals[d] for d in window)
        for d in window:
            _scale_day(txns, index[d], round(totals[d] * factor))


def _planned(business_id: str, txns: list[Txn], today: date) -> list[Planned]:
    rows = []
    for name, schedule, weekday, dom, amount in PROFILES[business_id]["planned"]:
        if amount is None:  # Sharma's dairy: about Rs 4,000 more than the projected collections until Monday
            amount = round(projected_collections(daily_sales(txns), today) + DAIRY_SHORTFALL)
        rows.append(Planned(business_id, name, amount, schedule, weekday, dom))
    return rows


def _supplier_debits(rng: random.Random, p: dict, planned: list[Planned], first_day: date, today: date) -> list[Txn]:
    """Past payments of the planned outflows, as UPI debits."""
    rows = []
    for n in range((today - first_day).days):
        day = first_day + timedelta(days=n)
        for i, pp in enumerate(planned):
            due = day.weekday() == pp.weekday if pp.schedule == "weekly" else day.day == pp.day_of_month
            if due:
                ts = datetime(day.year, day.month, day.day, 11, rng.randrange(60), tzinfo=TZ)
                slug = "".join(c for c in pp.name.lower() if c.isalnum())[:16]
                rows.append(Txn(f"{p['code']}{day:%y%m%d}D{i}", pp.business_id, ts,
                                round(pp.amount * rng.uniform(0.9, 1.1)), "debit", "success",
                                f"{slug}@okdemo", pp.name, "supplier"))
    return rows


# --------------------------------------------------------------------------- #
# Loading (psycopg COPY)
# --------------------------------------------------------------------------- #
COLUMNS = "txn_id, business_id, ts, amount, direction, status, payer_vpa, payer_name, counterparty_type"


def load(conn, business_id: str, txns: list[Txn], planned: list[Planned], reset: bool) -> None:
    if reset:
        conn.execute("DELETE FROM transactions WHERE business_id = %s AND is_synthetic", (business_id,))
        conn.execute("DELETE FROM planned_payments WHERE business_id = %s AND is_synthetic", (business_id,))
        # past days' UPI totals change, so the advisory history stored from them is out of date
        conn.execute("DELETE FROM daily_metrics WHERE business_id = %s AND metric IN ('collections', "
                     "'failed_payments')", (business_id,))
    elif conn.execute("SELECT 1 FROM transactions WHERE business_id = %s LIMIT 1", (business_id,)).fetchone():
        raise SystemExit(f"{business_id} already has transactions; add --reset to replace the synthetic ones.")
    with conn.cursor().copy(f"COPY transactions ({COLUMNS}) FROM STDIN") as copy:
        for t in txns:
            copy.write_row(t)
    conn.cursor().executemany(
        """INSERT INTO planned_payments (business_id, name, amount, schedule, weekday, day_of_month)
           VALUES (%s, %s, %s, %s, %s, %s)""", planned)


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--business", choices=sorted(PROFILES), help="default: all of them")
    ap.add_argument("--reset", action="store_true", help="delete this business's synthetic rows first")
    args = ap.parse_args(argv)

    from db import get_conn

    started = time.perf_counter()
    now = datetime.now(TZ)
    with get_conn() as conn:
        for business_id in [args.business] if args.business else list(PROFILES):
            if not conn.execute("SELECT 1 FROM businesses WHERE business_id = %s", (business_id,)).fetchone():
                raise SystemExit(f"{business_id} isn't in the database; run python -m db.seed first.")
            txns, planned = generate(business_id, args.days, args.seed, now)
            load(conn, business_id, txns, planned, args.reset)
            sales = sum(t.amount for t in txns if is_sale(t))
            print(f"{business_id}: {len(txns):,} rows, sales Rs {sales:,} over {args.days} days")
    print(f"done in {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    main()
