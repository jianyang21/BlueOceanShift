"""Product search for the dashboard: whatever the owner types - English, Tamil script or Tanglish, any spelling.

    search(merchant_id, "paal")  -> [{sku, name, ta, score, why}, ...]   best first

    "paal" / "pal" / "paalu" / "பால்"   -> the shop's milk (its Tamil name says பால்), then other milk items
    "muttai" / "mutta" / "egg"          -> Egg
    "thakkali" / "takkali" / "tomato"   -> Tomato
    "arisi"                             -> every rice
    "dolo" / "tolo"                     -> Dolo 650

How:
1. Every product is known by many names: English name, the name without pack size, its Tamil name, that Tamil
   name in English letters (பூண்டு -> poondu), how it was written on past supplier bills, and what this shop
   taught the bot on WhatsApp (shop_memory).
2. Each name and the query become a "sound key" that ignores how Tanglish is spelt: long vowels are one vowel
   (paal = pal), th/t, dh/d, zh/l, ch/s, g/k, d/t, b/p are the same letter, doubled letters are single, and the
   Tamil closing "u" is dropped (paalu = paal, pundu = poondu). Matching is on whole words, then on word starts,
   then fuzzy for typos.
3. A Tamil word for a common shop item also searches its English word (paal -> milk), ranked below direct
   matches, so English-named products are found too ("paal" also finds Milk Bread, after the milk itself).
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz

from workflows.inventory.catalog import core_name, load_catalog, norm_name
from workflows.inventory.store import db
from workflows.inventory.translit import tanglish

TAMIL = re.compile(r"[஀-௿]")
MAX_RESULTS = 10
MIN_SCORE = 70

# Tanglish word -> English words it means. Keys are spellings people type; the sound key makes variants match.
WORDS = {
    "paal": ["milk"], "thayir": ["curd"], "mor": ["buttermilk"], "nei": ["ghee"], "vennai": ["butter"],
    "paneer": ["paneer"], "muttai": ["egg"], "poondu": ["garlic"], "vengayam": ["onion"],
    "chinna vengayam": ["small onion"], "thakkali": ["tomato"], "urulai": ["potato"], "urulaikizhangu": ["potato"],
    "inji": ["ginger"], "milagai": ["chilli"], "pachai milagai": ["green chilli"], "milagu": ["pepper"],
    "manjal": ["turmeric"], "kadugu": ["mustard"], "jeeragam": ["cumin", "jeera"], "seeragam": ["cumin", "jeera"],
    "vendhayam": ["fenugreek", "methi"], "elakkai": ["cardamom"], "pattai": ["cinnamon"], "kirambu": ["clove"],
    "kothamalli": ["coriander"], "karuveppilai": ["curry leaves"], "pudhina": ["mint"], "arisi": ["rice"],
    "pachai arisi": ["raw rice"], "puzhungal arisi": ["boiled rice"], "idli arisi": ["idli rice"],
    "paruppu": ["dal"], "thuvaram paruppu": ["toor dal"], "ulundhu": ["urad"], "ulundu": ["urad"],
    "kadalai paruppu": ["chana dal"], "pasi paruppu": ["moong dal"], "kadalai": ["gram", "chana", "groundnut"],
    "pottukadalai": ["fried gram"], "nilakadalai": ["groundnut", "peanut"], "ravai": ["rava", "sooji"],
    "rava": ["rava", "sooji"], "maavu": ["flour", "atta"], "kothumai": ["wheat", "atta"], "kadalai maavu": ["besan"],
    "sakkarai": ["sugar"], "sarkarai": ["sugar"], "vellam": ["jaggery"], "karupatti": ["palm jaggery"],
    "uppu": ["salt"], "ennai": ["oil"], "nallennai": ["gingelly oil", "sesame oil"], "thengai": ["coconut"],
    "thengai ennai": ["coconut oil"], "kadalai ennai": ["groundnut oil"], "puli": ["tamarind"], "aval": ["poha"],
    "semiya": ["vermicelli"], "kaapi": ["coffee"], "kapi": ["coffee"], "theeyilai": ["tea"], "tea thool": ["tea"],
    "sopu": ["soap"], "theepetti": ["matchbox", "match"], "mezhuguvarthi": ["candle"], "biscuit": ["biscuit"],
    "rotti": ["bread"], "bun": ["bun"], "thanni": ["water"], "thanneer": ["water"], "keerai": ["spinach"],
    "pazham": ["banana", "fruit"], "vazhaipazham": ["banana"], "elumichai": ["lemon"], "kathirikkai": ["brinjal"],
    "vendakkai": ["ladies finger", "okra"], "murungakkai": ["drumstick"], "mathirai": ["tablet"],
    "marundhu": ["syrup", "tablet"], "kaichal": ["paracetamol"], "irumal": ["cough"], "thailam": ["balm"],
    "saadham": ["rice"], "kozhi": ["chicken"], "kari": ["mutton"], "meen": ["fish"], "inippu": ["sweet"],
    "kaaram": ["mixture", "spicy"], "kalkandu": ["sugar candy"], "appalam": ["papad"], "oorugai": ["pickle"],
    # pharmacy: what a medicine is for / its generic name -> the brands a shop stocks
    "paracetamol": ["dolo", "crocin", "calpol"], "kaichal": ["dolo", "crocin", "calpol"], "fever": ["dolo", "crocin", "calpol"],
    "cetirizine": ["cetirizine", "okacet"], "allergy": ["cetirizine", "montair", "allegra"], "salidhosham": ["cetirizine", "sinarest"],
    "pain": ["combiflam", "volini", "moov"], "vali": ["combiflam", "volini", "moov"], "gas": ["pan", "eno", "digene", "gelusil"],
    "acidity": ["pan", "eno", "digene", "gelusil"], "sugar tablet": ["glycomet"], "diabetes": ["glycomet", "huminsulin", "accu chek"],
    "bp": ["telma", "amlong"], "pressure": ["telma", "amlong"], "thyroid": ["thyronorm"],
    "antibiotic": ["augmentin", "azithral"], "ors": ["electral"], "insulin": ["huminsulin"],
    "vitamin": ["becosules", "zincovit", "limcee", "shelcal"], "cough": ["cough", "benadryl", "ascoril"],
    # what people call products instead of their label name (nicknames, generic words for a kind of product)
    "coke": ["coca cola"], "pepsi": ["pepsi"], "thumbs up": ["thums up"], "limca": ["limca"],
    "cool drink": ["coca cola", "pepsi", "sprite", "fanta", "maaza", "bovonto", "kool", "frooti", "thums up"],
    "cooldrink": ["coca cola", "pepsi", "sprite", "fanta", "maaza", "bovonto", "kool", "frooti", "thums up"],
    "soft drink": ["coca cola", "pepsi", "sprite", "fanta", "maaza", "bovonto", "frooti", "thums up"],
    "cold drink": ["coca cola", "pepsi", "sprite", "fanta", "maaza", "bovonto", "kool", "frooti", "thums up"],
    "juice": ["maaza", "frooti", "real"], "soda": ["soda", "bovonto"], "water bottle": ["water"],
    "noodles": ["noodles", "maggi", "yippee"],
    "toothpaste": ["close up", "pepsodent", "colgate"], "paste": ["close up", "pepsodent", "colgate"],
    "shampoo": ["clinic plus", "shampoo"], "detergent": ["surf", "rin", "tide", "ariel"],
    "washing powder": ["surf", "tide", "ariel"], "dish wash": ["vim"], "chips": ["bingo", "lays"],
    "snacks": ["bingo", "lays", "mixture", "murukku", "samosa"], "chocolate": ["dark fantasy", "dairy milk"],
    "diaper": ["pampers"], "nappy": ["pampers"], "plaster": ["band aid"], "pregnancy test": ["prega news"],
    "glucose": ["glucon d"], "strips": ["accu chek"], "sugar test": ["accu chek"], "spray": ["volini"],
    "tea powder": ["tea powder", "red label"], "coffee powder": ["coffee powder", "bru"],
    "agarbatti": ["agarbathi"], "oodhuvathi": ["agarbathi"], "notebook": ["notebook"], "cake": ["cake"],
}


def key(text: str) -> str:
    """Sound key of a word or phrase (see the module doc)."""
    s = norm_name(text)
    if TAMIL.search(s):
        s = tanglish(s)
    s = s.lower()
    for a, b in (("zh", "l"), ("th", "t"), ("dh", "d"), ("ch", "s"), ("sh", "s"), ("ph", "f"), ("bh", "b"),
                 ("kh", "k"), ("gh", "g"), ("ee", "i"), ("oo", "u"), ("aa", "a"), ("ou", "u")):
        s = s.replace(a, b)
    # Tamil closing u (paalu = paal, poondu = pond). Done before o -> u below, so a brand ending in o keeps its
    # vowel: "Dolo" must not sound like தூள் (thool, "powder").
    s = re.sub(r"(.)\1+", r"\1", s)                    # first, so "uppu" is "upu" (salt), not "up"
    s = re.sub(r"(?<=[a-z]{3})u\b", "", s)
    # e/ee and o/oo are typed either way (paneer/paner, poondu/pondu): one vowel each
    s = s.translate(str.maketrans({"g": "k", "d": "t", "b": "p", "j": "s", "z": "s", "w": "v", "q": "k", "c": "k",
                                   "e": "i", "o": "u"}))
    s = re.sub(r"(.)\1+", r"\1", s)
    return " ".join(s.split())


_WORD_KEYS = {key(w) or w: [(key(e), e) for e in eng] for w, eng in WORDS.items()}


def _names(m: str) -> dict[str, set[str]]:
    """sku -> every sound key the product is known by in this shop."""
    out = {}
    for p in load_catalog(m).values():
        raw = {p.name, core_name(p.name), p.tamil_name, core_name(p.tamil_name), *p.aliases}
        keys = {k for k in (key(r) for r in raw if r) if k}
        keys |= {key(k.replace(" ", "")) for k in keys if " " in k}   # written as one word: "parleg", "uraddal"
        out[p.sku] = keys
    try:  # what this shop taught the bot (WhatsApp answers to bill questions)
        for k, sku in db().execute("SELECT key, value FROM shop_memory WHERE merchant_id=%s AND kind='item' "
                                   "AND confirmations > 0", (m,)).fetchall():
            if sku in out and key(k):
                out[sku].add(key(k))
    except Exception:
        pass
    return out


def _score(q: str, names: set[str]) -> tuple[int, str]:
    """How well query key q matches a product's name keys: (0-100, how). how = "exact" | "words" (every query
    word is a name word) | "start" (word starts: "toma" -> tomato) | "typo" (fuzzy) | "" (no match)."""
    qw = q.split()
    best = (0, "")
    for n in names:
        nw = n.split()
        if q == n:
            return 100, "exact"
        if all(w in nw for w in qw):
            best = max(best, (96 if len(qw) == len(nw) else 92, "words"))
        elif all(any(x.startswith(w) for x in nw) for w in qw if len(w) >= 3) and all(len(w) >= 3 for w in qw):
            best = max(best, (86, "start"))
        elif len(q) >= 3:
            r = max(fuzz.ratio(q, n), max((fuzz.ratio(q, x) for x in nw), default=0) if len(qw) == 1 else 0)
            if r >= (80 if len(q) >= 6 else 86):                         # short words need a closer match
                best = max(best, (int(r * 0.9), "typo"))                # 72-90
    return best


def search(m: str, text: str, limit: int = MAX_RESULTS) -> list[dict]:
    q = key(text)
    raw = norm_name(text)
    if len(q) < 2 and raw not in WORDS:              # "bp" is short but means something
        return []
    cat = load_catalog(m)
    code = text.strip().upper()
    names = _names(m)
    # the query itself, plus English words for a Tamil word in it ("paal" -> "milk"), ranked a little lower
    variants = [(q, 0, "")]
    single = " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in q.split())
    if single != q:                                   # plurals: "masks" -> mask, "biscuits" -> biscuit
        variants.append((single, 0, ""))
    for w, eng in _WORD_KEYS.items():
        if q == w or raw == w or (len(q) >= 5 and fuzz.ratio(q, w) >= 92):   # near-exact: ennai must not mean vennai
            variants += [(k, 8, e) for k, e in eng]
    hits = []
    for sku, keys in names.items():
        if sku == code:
            s, why, how = 100, "code", "exact"
        else:
            s, why, how = 0, "", ""
            for v, penalty, word in variants:
                sc, h = _score(v, keys)
                if penalty and sc < 92:              # a meaning match must hit a whole word: gas -> Pan 40, not Pants
                    continue
                sc -= penalty
                if sc > s:
                    s, why, how = sc, ("name" if not penalty else f"means {word}"), (h if not penalty else "meaning")
        if s >= MIN_SCORE:
            p = cat[sku]
            hits.append({"sku": sku, "name": p.name, "ta": p.tamil_name, "score": s, "why": why, "how": how})
    if any(h["score"] >= 86 for h in hits):          # real matches exist: drop look-alikes (uppu -> Close Up)
        hits = [h for h in hits if h["score"] >= 84]
    hits.sort(key=lambda h: (-h["score"], h["name"]))
    return hits[:limit]
