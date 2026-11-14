"""
Builds the bill eval pack (evals/inventory_bills/) from the shop dataset. Run once, locally; the pack is committed
so the eval can replay it anywhere without the dataset or a Gemini key.

    python -m evals.inventory_eval.make_bill_pack --dataset ../merchant_bot_dataset_next
    python -m evals.inventory_eval.make_bill_pack --dataset ... --read-missing     # Gemini reads bills not cached

For each bill it copies the photo and writes one line of bills.jsonl:
    truth     what is really on the bill (from the dataset's ground truth): lines with SKU, quantity in stock
              units, amount; total; direction (sale / purchase) and supplier; slips the writer made on paper
    reading   what Gemini read from the photo (the cached answer of workflows/inventory/vision.read_bill), so
              the eval replays it; --live in the eval reads the photo again instead
    tuned     true if the parser was tuned on this bill (the Nov 2026 benchmark set): reported separately
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import shutil
from pathlib import Path

PACK = Path(__file__).resolve().parent.parent / "inventory_bills"
# (doc_type, shop) -> how many bills
QUOTA = {
    ("sales_slip", "M001"): 4, ("sales_slip", "M002"): 3,
    ("sales_thermal", "M001"): 2, ("sales_thermal", "M002"): 2, ("sales_thermal", "M003"): 3,
    ("sales_bookfill", "M001"): 3, ("sales_bookfill", "M002"): 2, ("sales_bookfill", "M003"): 2,
    ("handwritten", "M001"): 4, ("handwritten", "M002"): 4, ("handwritten", "M003"): 3,
    ("handwritten_chit", "M001"): 3, ("handwritten_chit", "M002"): 3,
    ("gst_invoice", "M001"): 2, ("gst_invoice", "M002"): 2, ("gst_invoice", "M003"): 2,
}
TAMIL = re.compile(r"[஀-௿]")


def truth_of(docs: Path, row: dict) -> dict:
    f = Path(row["file"])
    if row["doc_type"].startswith("sales"):
        g = json.loads((docs / "sales_bills" / "ground_truth" / f"{f.stem}.json").read_text(encoding="utf-8"))
        lines = [{"text": i["name_on_bill"], "sku": i["sku_id"], "qty": i["qty"], "amount": i["amount_on_bill"],
                  "script": i["script"]} for i in g["items"]]
        return {"direction": "sale", "supplier_id": None, "bill_no": g.get("bill_no"), "total": g["total_on_bill"],
                "slips": sorted({a["type"] for a in g.get("anomalies", [])}), "lines": lines}
    g = json.loads((docs / "ground_truth" / f"{f.stem}.json").read_text(encoding="utf-8"))
    lines = [{"text": i["written_as"], "sku": i["sku"], "qty": i["qty"], "amount": i["amount"],
              "script": "ta" if TAMIL.search(i["written_as"] or "") else "en"} for i in g["items"]]
    return {"direction": "purchase", "supplier_id": g["supplier_id"], "bill_no": g.get("bill_no"),
            "total": g["total"], "slips": [], "lines": lines}


def tuned_ids(dataset: Path) -> set[str]:
    bench = dataset.parent / "inventory" / "extraction" / "bench" / "set.json"
    if not bench.exists():
        return set()
    return {b["id"] for b in json.loads(bench.read_text(encoding="utf-8"))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--read-missing", action="store_true", help="read bills with no cached reading (Gemini)")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)

    from workflows.inventory import vision
    docs = Path(a.dataset) / "documents"
    tuned = tuned_ids(Path(a.dataset).resolve())
    rows = [r for man in ("manifest.csv", "sales_manifest.csv")
            for r in csv.DictReader(open(docs / man, encoding="utf-8"))]
    def has_truth(r):
        stem = Path(r["file"]).stem
        return (docs / "sales_bills" / "ground_truth" / f"{stem}.json").exists() if r["doc_type"].startswith("sales") \
            else (docs / "ground_truth" / f"{stem}.json").exists()

    by = {}
    for r in rows:
        if (docs / r["file"]).exists() and has_truth(r):
            by.setdefault((r["doc_type"], r["merchant_id"]), []).append(r)

    rng = random.Random(a.seed)
    (PACK / "photos").mkdir(parents=True, exist_ok=True)
    out, live = [], 0
    for (doc_type, shop), n in QUOTA.items():
        pool = sorted(by.get((doc_type, shop), []), key=lambda r: r["file"])
        rng.shuffle(pool)
        sha = {r["file"]: hashlib.sha256((docs / r["file"]).read_bytes()).hexdigest() for r in pool}
        # bills Gemini already read first (free), then new reads if allowed
        pool.sort(key=lambda r: not (vision.CACHE / f"{sha[r['file']]}.json").exists())
        took = 0
        for r in pool:
            if took == n:
                break
            src = docs / r["file"]
            cached = (vision.CACHE / f"{sha[r['file']]}.json").exists()
            if not cached and not a.read_missing:
                continue
            reading, engine, _ = vision.read_bill(src, shop)
            live += not cached
            dst = PACK / "photos" / src.name
            shutil.copyfile(src, dst)
            out.append({"id": src.stem, "photo": f"photos/{src.name}", "shop": shop, "doc_type": doc_type,
                        "handwritten": doc_type.startswith("handwritten") or r.get("handwritten") == "True",
                        "tuned": src.stem in tuned, "truth": truth_of(docs, r),
                        "reading": reading, "reading_engine": engine})
            took += 1
        print(f"{doc_type:16s} {shop}: {took}/{n}")
    (PACK / "bills.jsonl").write_text("\n".join(json.dumps(b, ensure_ascii=False) for b in out) + "\n", encoding="utf-8")
    size = sum(p.stat().st_size for p in (PACK / "photos").iterdir())
    print(f"{len(out)} bills, {live} new Gemini reads, photos {size / 1e6:.1f} MB -> {PACK}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
