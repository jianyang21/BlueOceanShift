"""Correction memory: each shop teaches the bot its own way of writing, so the same question is never asked twice.

Two states per mapping (written text -> sku / supplier):
    suggest  seen/confirmed once         -> pre-selected answer, but the bot still asks
    silent   >= TRUST confirmations and no competing value  -> used without asking
A correction that picks a different value resets the old one to 0 confirmations (one bad lesson can't stick).

Learned only from things a person confirmed: an answered question, or a bill saved without being undone.
Random digit misreads are not "learnable" - those are caught by the arithmetic/price checks instead.
"""
from __future__ import annotations

from collections import defaultdict

from workflows.inventory.catalog import norm_name

TRUST = 2


def key_of(text: str) -> str:
    return norm_name(text)


def _state(rows):
    """rows: [(value, confirmations)] for one key -> (value, state) or None."""
    rows = [r for r in rows if r[1] > 0]
    if not rows:
        return None
    rows.sort(key=lambda r: -r[1])
    v, c = rows[0]
    return v, ("silent" if c >= TRUST and len(rows) == 1 else "suggest")


class DictMemory:
    """In-process store (simulation / tests)."""

    def __init__(self):
        self.d = defaultdict(lambda: defaultdict(int))     # (m, kind, key) -> {value: confirmations}

    def table(self, merchant_id: str, kind: str) -> dict:
        out = {}
        for (m, k, key), vals in self.d.items():
            if m == merchant_id and k == kind and (st := _state(list(vals.items()))):
                out[key] = st
        return out

    def learn(self, merchant_id, kind, key, value, writer=None, corrected=False):
        if not key or not value:
            return
        vals = self.d[(merchant_id, kind, key)]
        if corrected:
            for v in list(vals):
                if v != value:
                    vals[v] = 0
        vals[value] += 1


class PgMemory:
    def __init__(self, conn):
        self.conn = conn

    def table(self, merchant_id: str, kind: str) -> dict:
        by = defaultdict(list)
        for key, value, c in self.conn.execute(
                "SELECT key, value, confirmations FROM shop_memory WHERE merchant_id=%s AND kind=%s",
                (merchant_id, kind)):
            by[key].append((value, c))
        return {k: st for k, rows in by.items() if (st := _state(rows))}

    def learn(self, merchant_id, kind, key, value, writer=None, corrected=False):
        if not key or not value:
            return
        if corrected:
            self.conn.execute("UPDATE shop_memory SET confirmations=0 WHERE merchant_id=%s AND kind=%s AND key=%s "
                              "AND value<>%s", (merchant_id, kind, key, value))
        self.conn.execute(
            """INSERT INTO shop_memory (merchant_id, kind, key, value, confirmations, corrections, last_writer)
               VALUES (%s,%s,%s,%s,1,%s,%s)
               ON CONFLICT (merchant_id, kind, key, value) DO UPDATE
               SET confirmations = shop_memory.confirmations + 1,
                   corrections = shop_memory.corrections + EXCLUDED.corrections,
                   last_writer = EXCLUDED.last_writer, last_seen = now()""",
            (merchant_id, kind, key, value, int(corrected), writer))


IMPLICIT_MIN_CONF = 90   # an unchecked loose match must not teach itself


def learn_from_bill(mem, merchant_id: str, parsed: dict, writer: str | None, answered_lines=(), corrected_lines=(),
                    supplier_answered=False, supplier_corrected=False):
    """Lines the merchant answered always teach (a changed answer counts as a correction); lines saved without a
    question teach only if the match was already strong."""
    for l in parsed["lines"]:
        if not (l.get("sku") and l.get("written_as")):
            continue
        if l["line"] in answered_lines or (l.get("confidence") or 0) >= IMPLICIT_MIN_CONF:
            mem.learn(merchant_id, "item", key_of(l["written_as"]), l["sku"], writer, l["line"] in corrected_lines)
    if parsed.get("direction") == "purchase" and parsed.get("supplier_id") and parsed.get("seller"):
        if supplier_answered or parsed.get("supplier_detected"):
            mem.learn(merchant_id, "supplier", key_of(parsed["seller"]), parsed["supplier_id"], writer, supplier_corrected)

