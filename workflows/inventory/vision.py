"""Bill photo -> structured JSON with a vision model (Gemini).

The shop's own product list (English, Tamil, shorthand seen before) goes into the prompt, so a hard-to-read
word is read as one of the shop's products ("Urulai", not "Urad"); the item name is still copied as written.
Results are cached by image hash: the same photo never costs a second API call.

Env:
    GEMINI_API_KEY        required for photos that are not cached yet
    GEMINI_MODEL          default gemini-3.5-flash-lite (free tier)
    INVENTORY_CACHE_DIR   default ~/.cache/blueoceanshift/bills
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import time
from pathlib import Path

from dotenv import load_dotenv

from workflows.inventory.catalog import load_catalog

load_dotenv()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
MIN_INTERVAL = float(os.environ.get("GEMINI_MIN_INTERVAL", "4"))
CACHE = Path(os.environ.get("INVENTORY_CACHE_DIR") or Path.home() / ".cache" / "blueoceanshift" / "bills")
_g: dict = {"last": 0.0}

SCHEMA_TXT = """{"bills": [ {
 "image_index": int,
 "lines": [every line of text exactly as written, top to bottom; keep Tamil in Tamil script],
 "seller": str|null, "buyer": str|null, "bill_no": str|null, "date": str|null,
 "items": [{"name_as_written": str, "qty_as_written": str|null, "qty": number|null, "unit": str|null,
            "rate": number|null, "amount": number|null, "batch": str|null, "expiry": str|null}],
 "subtotal": number|null, "discount": number|null, "tax_total": number|null, "total": number|null,
 "payment_note": str|null, "struck_out": [str], "legibility": "good"|"fair"|"poor"
} ]}"""


def vocabulary(merchant_id: str, max_alias: int = 3) -> str:
    rows = []
    for p in load_catalog(merchant_id).values():
        extra = sorted(a for a in p.aliases if a not in (p.name.lower(), p.tamil_name))[:max_alias]
        rows.append(f"{p.name} | {p.tamil_name}" + (f" | {', '.join(extra)}" if extra else ""))
    return "\n".join(rows)


def prompt(merchant_id: str) -> str:
    return f"""You are reading a photo of an Indian shop bill (image_index 0).
It may be a printed receipt, a printed bill book filled by hand, a handwritten slip, a supplier bill or a GST invoice,
in Tamil, English or both, with shopkeeper abbreviations.

The bill comes from a shop that sells ONLY the products listed below. Handwriting is often unclear: when a word is
ambiguous, prefer a reading that matches one of these products or their shorthand, but always copy the item name
exactly as it is written on the bill (do not replace it with the catalogue name, do not translate).

Products of this shop (English | Tamil | shorthand seen before):
{vocabulary(merchant_id)}

Rules:
- Read every digit carefully; 1/7, 4/9, 3/8, 0/6 are easy to confuse in handwriting. Fractions like ½ ¼ matter.
- If a figure is struck out and rewritten, use the final value and put the struck text in "struck_out".
- "qty_as_written" is the quantity exactly as written (e.g. "½ kg", "2 மூட்டை", "1kg 2pcs").
- Use null for anything not on the bill. Do not compute missing values.

Return JSON only:
{SCHEMA_TXT}"""


def load_image(path: Path, max_side: int = 2000):
    from PIL import Image
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(path))
        im = doc[0].render(scale=200 / 72).to_pil()
        doc.close()
    else:
        im = Image.open(path)
    im = im.convert("RGB")
    s = max_side / max(im.size)
    if s < 1:
        im = im.resize((int(im.width * s), int(im.height * s)), Image.LANCZOS)
    return im


def _gemini(path: Path, merchant_id: str) -> dict:
    from google import genai
    from google.genai import types
    if "client" not in _g:
        _g["client"] = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    buf = io.BytesIO()
    load_image(path).save(buf, "JPEG", quality=90)
    parts = ["image_index 0:", types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"), prompt(merchant_id)]
    cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0,
                                      media_resolution=types.MediaResolution.MEDIA_RESOLUTION_HIGH)
    for attempt in range(4):
        wait = _g["last"] + MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _g["last"] = time.time()
        try:
            data = json.loads(_g["client"].models.generate_content(model=MODEL, contents=parts, config=cfg).text)
            bills = data["bills"] if isinstance(data, dict) else data   # sometimes the bare list
            return (bills[0] if bills else None) or {"items": [], "lines": []}
        except Exception as e:
            msg = str(e)
            if "PerDay" in msg:
                raise RuntimeError("Gemini daily free quota exhausted") from e
            if any(x in msg for x in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "500")) and attempt < 3:
                time.sleep(10 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Gemini: too many retries")


def read_bill(path: Path, merchant_id: str) -> tuple[dict, str, str]:
    """-> (structured bill, engine, sha256 of the image)."""
    data = Path(path).read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    c = CACHE / f"{sha}.json"
    if c.exists():
        rec = json.loads(c.read_text(encoding="utf8"))
        return rec["structured"], rec.get("engine", "cache"), sha
    structured = _gemini(Path(path), merchant_id)
    CACHE.mkdir(parents=True, exist_ok=True)
    c.write_text(json.dumps({"structured": structured, "engine": MODEL}, ensure_ascii=False), encoding="utf8")
    return structured, MODEL, sha


def seed_cache(sha: str, structured: dict, engine: str) -> None:
    """Store a read we already have (demo samples, tests) so no API call is needed for that image."""
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / f"{sha}.json").write_text(json.dumps({"structured": structured, "engine": engine}, ensure_ascii=False),
                                       encoding="utf8")
