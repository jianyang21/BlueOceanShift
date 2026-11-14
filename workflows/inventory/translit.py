"""Tamil script -> "Tanglish" (how shopkeepers spell Tamil words in English letters).

பூண்டு -> poondu, முட்டை -> muttai, கடுகு -> kadugu, தேங்காய் -> thengaai, உருளைக்கிழங்கு -> urulaikkizhangu

Tamil has one letter for k/g, t/d, p/b, s/ch, th/dh: it is voiced between vowels and after a nasal, hard at the
start of a word and when doubled. That one rule gives the spelling people actually write; fuzzy matching absorbs
the rest (thengai / thengaai / thenkai).
"""
from __future__ import annotations

VOWELS = {"அ": "a", "ஆ": "aa", "இ": "i", "ஈ": "ee", "உ": "u", "ஊ": "oo", "எ": "e", "ஏ": "e", "ஐ": "ai",
          "ஒ": "o", "ஓ": "o", "ஔ": "au"}
SIGNS = {"ா": "aa", "ி": "i", "ீ": "ee", "ு": "u", "ூ": "oo", "ெ": "e", "ே": "e", "ை": "ai", "ொ": "o", "ோ": "o",
         "ௌ": "au"}
PULLI = "்"
# consonant: (hard, soft)
CONS = {"க": ("k", "g"), "ச": ("ch", "s"), "ட": ("t", "d"), "த": ("th", "dh"), "ப": ("p", "b"), "ற": ("tr", "r"),
        "ங": ("ng", "ng"), "ஞ": ("nj", "nj"), "ண": ("n", "n"), "ந": ("n", "n"), "ம": ("m", "m"), "ன": ("n", "n"),
        "ய": ("y", "y"), "ர": ("r", "r"), "ல": ("l", "l"), "வ": ("v", "v"), "ழ": ("zh", "zh"), "ள": ("l", "l"),
        "ஜ": ("j", "j"), "ஷ": ("sh", "sh"), "ஸ": ("s", "s"), "ஹ": ("h", "h"),
        "": ("f", "f"), "": ("z", "z")}
# ஃ (aytham) before ப / ஜ writes the sounds Tamil has no letter for: பஃப் = puff, ஃபிரை = fry, ஃஜ = z
AYTHAM = {"ஃப": "", "ஃஜ": ""}
NASAL = set("ஙஞணநமன")
STOPS = set("கசடதபற")


def tanglish(text: str) -> str:
    out = []
    text = text or ""
    for k, v in AYTHAM.items():
        text = text.replace(k, v)
    text = text.replace("ஃ", "")                                # any other aytham: no sound of its own
    chars = list(text)
    prev_cons, prev_pulli, prev_vowel = None, False, False
    i = 0
    while i < len(chars):
        c = chars[i]
        if c in VOWELS:
            out.append(VOWELS[c])
            prev_cons, prev_pulli, prev_vowel = None, False, True
        elif c in CONS:
            hard, soft = CONS[c]
            if c in STOPS:
                if prev_pulli and prev_cons == c:          # doubled: க்க -> kk, ட்ட -> tt
                    r = hard[-1] if hard != "ch" else "ch"
                    r = {"th": "th", "tr": "tr"}.get(hard, r)
                elif prev_pulli and prev_cons in NASAL:     # after a nasal: ங்க -> ng, ண்ட -> nd
                    r = soft if c != "ச" else "j"
                elif prev_vowel:                            # between vowels
                    r = soft
                else:
                    r = hard
            else:
                r = hard
            if c == "ற" and prev_pulli and prev_cons == "ற":
                r = "r"
            nxt = chars[i + 1] if i + 1 < len(chars) else ""
            if c in STOPS and nxt == PULLI and i + 2 < len(chars) and chars[i + 2] == c:
                r = {"ச": "c", "த": "t", "ற": "t"}.get(c, hard)   # first of a doubled pair: க்க kk, ச்ச cch, த்த tth
            out.append(r)
            if nxt == PULLI:
                prev_cons, prev_pulli, prev_vowel = c, True, False
                i += 2
                continue
            if nxt in SIGNS:
                out.append(SIGNS[nxt])
                i += 1
            else:
                out.append("a")
            prev_cons, prev_pulli, prev_vowel = c, False, True
        else:
            out.append(c)
            prev_cons, prev_pulli, prev_vowel = None, False, False
        i += 1
    s = "".join(out)
    # "ng" from ங is already followed by "g/k" in the next letter: thengkaai -> thengaai
    s = s.replace("ngg", "ng").replace("ngk", "ng").replace("njs", "nj").replace("njch", "nj").replace("njj", "nj")
    s = s.replace("ttr", "tr").replace("trr", "tr")
    return " ".join(w[:-1] + "i" if w.endswith("aay") else w for w in s.split(" "))   # -aay is written -aai


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    for w in ["பூண்டு", "முட்டை", "கடுகு", "தேங்காய்", "உருளைக்கிழங்கு", "பொட்டுக்கடலை", "கடலை மாவு", "வெங்காயம்",
              "தக்காளி", "பச்சை மிளகாய்", "அரிசி", "சர்க்கரை", "துவரம் பருப்பு", "இஞ்சி", "பால்", "தயிர்", "ரொட்டி"]:
        print(w, "->", tanglish(w))
