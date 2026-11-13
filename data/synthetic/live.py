"""
Live replay for the demo: insert one realistic customer payment every N seconds, so threshold alerts
can fire while you watch.

    python -m data.synthetic.live --business biz_sharma --every 5 [--trend down|up] [--count 20]

--trend down makes payments small (40% of normal), so "daily sales below 5000" stays true;
--trend up makes them big (2.5x), so "sales above ..." crosses. Ctrl+C stops it.
"""
from __future__ import annotations

import argparse
import random
import time
from datetime import datetime
from typing import Optional

from data.synthetic.generate import HANDLES, HINDI_NAMES, PROFILES, TAMIL_NAMES, TZ, Txn, _amount

TREND = {"flat": 1.0, "down": 0.4, "up": 2.5}


def make_payment(business_id: str, rng: random.Random, trend: str = "flat", now: Optional[datetime] = None) -> Txn:
    p = PROFILES[business_id]
    now = (now or datetime.now(TZ)).astimezone(TZ)
    name = rng.choice(TAMIL_NAMES + HINDI_NAMES)
    amount = max(1, round(_amount(rng, p["median"], p["sigma"]) * TREND[trend]))
    return Txn(f"L{p['code']}{now:%y%m%d%H%M%S%f}", business_id, now, amount, "credit", "success",
               f"{name.lower()}{rng.randrange(100, 9999)}@{rng.choice(HANDLES)}", name, "customer")


def insert(conn, t: Txn) -> None:
    conn.execute(
        """INSERT INTO transactions (txn_id, business_id, ts, amount, direction, status, payer_vpa,
                                     payer_name, counterparty_type)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""", t)


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--business", choices=sorted(PROFILES), required=True)
    ap.add_argument("--every", type=float, default=5, help="seconds between payments")
    ap.add_argument("--trend", choices=sorted(TREND), default="flat")
    ap.add_argument("--count", type=int, help="stop after this many (default: run until Ctrl+C)")
    args = ap.parse_args(argv)

    from db import get_conn

    rng = random.Random()
    done = 0
    try:
        while args.count is None or done < args.count:
            t = make_payment(args.business, rng, args.trend)
            with get_conn() as conn:
                insert(conn, t)
            done += 1
            print(f"[{t.ts:%H:%M:%S}] {args.business}: Rs {t.amount} from {t.payer_name} ({t.payer_vpa})", flush=True)
            if args.count is None or done < args.count:
                time.sleep(args.every)
    except KeyboardInterrupt:
        pass
    print(f"inserted {done} payment(s)")


if __name__ == "__main__":
    main()
