"""Per-shop product catalogue + every name a product goes by (read from Postgres).

Aliases: product name / Tamil name, the name without pack size, the Tamil name typed in English letters
(பூண்டு -> poondu), and every `written_as` already seen on that shop's supplier bills. The shop's own
shorthand keeps growing through shop_memory (memory.py) as people confirm bills on WhatsApp.

merchant_id here is the RBAC business_id (setup_db.py links them one-to-one).
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

from workflows.inventory.store import db
from workflows.inventory.translit import tanglish

PACK = re.compile(r"\b\d+(?:\.\d+)?\s*(?:g|gm|gms|kg|ml|l|ltr|tab|tabs|cap|caps|pc|pcs|strips?)\b|\(\s*[^)]*\)")


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFC", s or "").lower()
    s = s.replace(".", " ").replace("-", " ").replace("/", " ")
    s = re.sub(r"[^\w஀-௿ ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def core_name(s: str) -> str:
    """Name without pack size / bracketed notes: 'Milk Bread 400g' -> 'milk bread'."""
    return norm_name(PACK.sub(" ", s or ""))


@dataclass
class Product:
    sku: str
    name: str
    tamil_name: str
    unit: str            # stock unit: kg | L | pcs
    sell_price: float | None
    landed_cost: float | None
    pack: float | None   # stock units per purchase pack (e.g. 26 kg per bag)
    supplier_id: str | None
    raw: bool
    gst: float = 0.0
    aliases: set = field(default_factory=set)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def clear_cache() -> None:
    for fn in (load_catalog, price_book, suppliers_of, merchant):
        fn.cache_clear()


@lru_cache(maxsize=32)
def load_catalog(merchant_id: str) -> dict:
    prods = {}
    rows = db().execute(
        "SELECT sku, name, coalesce(tamil_name,''), unit, sell_price, landed_cost, purchase_pack, supplier_id, "
        "coalesce(is_raw_material,false), gst_rate FROM products WHERE merchant_id=%s", (merchant_id,)).fetchall()
    for sku, name, ta, unit, sp, lc, pack, sup, raw, gst in rows:
        p = Product(sku, name, ta, unit, _f(sp), _f(lc), _f(pack), sup or None, bool(raw), _f(gst) or 0.0)
        for a in (p.name, p.tamil_name):
            p.aliases |= {norm_name(a), core_name(a)}
        if p.tamil_name:                       # how it is typed in English letters: பூண்டு -> poondu
            t = norm_name(tanglish(core_name(p.tamil_name) or p.tamil_name))
            p.aliases |= {t, t.replace(" ", "")}
        prods[sku] = p
    if os.environ.get("CATALOG_COLD") != "1":   # CATALOG_COLD=1: a brand-new shop, product list only
        for sku, w in db().execute("SELECT DISTINCT sku, written_as FROM purchase_items WHERE merchant_id=%s "
                                   "AND written_as IS NOT NULL", (merchant_id,)).fetchall():
            if sku in prods:
                prods[sku].aliases |= {norm_name(w), core_name(w)}
    for p in prods.values():
        p.aliases.discard("")
    return prods


@lru_cache(maxsize=32)
def price_book(merchant_id: str) -> dict:
    """sku -> sorted [(effective_from 'YYYY-MM-DD', sell_price, landed_cost)]"""
    out = {}
    for sku, d, sp, lc in db().execute("SELECT sku, effective_from, sell_price, landed_cost FROM price_history "
                                       "WHERE merchant_id=%s ORDER BY sku, effective_from", (merchant_id,)):
        out.setdefault(sku, []).append((str(d), _f(sp), _f(lc)))
    return out


def price_on(merchant_id: str, sku: str, day: str | None):
    """Selling price in force on `day` (latest if day unknown)."""
    rows = price_book(merchant_id).get(sku)
    if not rows:
        return None
    if not day:
        return rows[-1][1]
    cur = rows[0][1]
    for d, sp, _ in rows:
        if d <= day:
            cur = sp
    return cur


def cost_on(merchant_id: str, sku: str, day: str | None):
    """Landed cost in force on `day` (latest if unknown)."""
    rows = price_book(merchant_id).get(sku)
    if not rows:
        return None
    cur = rows[-1][2] if not day else rows[0][2]
    for d, _, lc in rows:
        if day and d <= day:
            cur = lc
    return cur


def list_prices(merchant_id: str, sku: str, day: str | None, kind: str = "sell", window_days: int = 30) -> set:
    """Every price in force during the `window_days` before `day` (bills get written with last month's price)."""
    rows = price_book(merchant_id).get(sku) or []
    idx = 1 if kind == "sell" else 2
    if not rows:
        return set()
    if not day:
        return {rows[-1][idx]}
    try:
        lo = (_dt.date.fromisoformat(day) - _dt.timedelta(days=window_days)).isoformat()
    except ValueError:
        return {rows[-1][idx]}
    out, cur = set(), rows[0][idx]
    for d, sp, lc in rows:
        v = sp if kind == "sell" else lc
        if d <= lo:
            cur = v
        elif d <= day:
            out.add(v)
    out.add(cur)
    return {x for x in out if x}


_SUP_COLS = ("supplier_id", "merchant_id", "name", "tamil_name", "kind", "doc_type", "order_weekdays", "lead_days",
             "payment_terms", "address", "phone", "gstin")


@lru_cache(maxsize=32)
def suppliers_of(merchant_id: str) -> list:
    rows = db().execute(f"SELECT {', '.join(_SUP_COLS)} FROM suppliers WHERE merchant_id=%s ORDER BY supplier_id",
                        (merchant_id,)).fetchall()
    return [{k: ("" if v is None else str(v)) for k, v in zip(_SUP_COLS, r)} for r in rows]


@lru_cache(maxsize=32)
def merchant(merchant_id: str) -> dict:
    r = db().execute("SELECT merchant_id, name, coalesce(tamil_name,''), category FROM merchants WHERE merchant_id=%s",
                     (merchant_id,)).fetchone()
    return dict(zip(("merchant_id", "name", "tamil_name", "category"), r)) if r else \
        {"merchant_id": merchant_id, "name": "", "tamil_name": "", "category": ""}
