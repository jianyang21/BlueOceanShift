"""
Spoken replies: when someone sends a voice note, the bot answers with a voice note too (and the usual text).

    speak_reply(phone, reply_text, language_code)   # after the text reply went out; never raises

    reply text ──► speakable()      short and sayable: amounts as words-friendly digits, no lists, links, menus
               ──► translate()      into the language they spoke (Sarvam translate; English stays English)
               ──► synthesize()     Sarvam text-to-speech (bulbul) -> MP3
               ──► keep()           kept in memory for a few minutes, served at <PUBLIC_URL>/media/voice/<token>.mp3
               ──► send_audio()     Vonage sends that link as a WhatsApp audio message

Why serve the audio ourselves: Vonage needs a public link to fetch the file once, within seconds, and this
server already has one (the address the dashboard links use). No storage service to set up or to break.
The text reply always goes first: numbers, lists, links and "1a 2b" choices must be readable, not only heard.

Numbers are never changed: a translation whose numbers differ from the English reply is not used (the
English is spoken instead), the same rule the planner follows (agent/planner.py).

Env:
    VOICE_REPLIES          on (default) / off
    SARVAM_API_KEY         the same key as voice notes and the LLM
    SARVAM_TTS_MODEL       default bulbul:v3
    SARVAM_TTS_SPEAKER     default "" = Sarvam's default voice for the model
    SARVAM_TTS_PACE        default 1.0 (0.5 - 2.0)
    TTS_RATE_LIMIT / TTS_RATE_WINDOW   Sarvam speech + translate calls per window, shared through Redis
    DASHBOARD_URL          this server's public address (also used for the dashboard links)
"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from typing import Callable, Optional

import httpx
from dotenv import load_dotenv
from flask import Blueprint, Response, abort

from rate_limiter import RateLimited, env_limiter

load_dotenv()

TTS_URL = "https://api.sarvam.ai/text-to-speech"
TRANSLATE_URL = "https://api.sarvam.ai/translate"
TTS_LANGUAGES = {"bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN"}
MAX_SPOKEN_CHARS = 450          # about 30 seconds of speech; the full answer is in the text message
KEEP_SECONDS = 600              # how long a generated voice note can be fetched
WAIT_SECONDS = 15               # longest a reply waits for a free Sarvam slot
LIMITER = env_limiter("sarvam:tts", "TTS", limit=30, window_seconds=60)
SEE_TEXT = {"en-IN": "The details are in the message.", "ta-IN": "விவரங்கள் மெசேஜில் உள்ளன.",
            "hi-IN": "पूरी जानकारी मैसेज में है।"}


class SpeechError(Exception):
    """Text-to-speech or translation failed. For the log; the text reply already went out."""


def enabled() -> bool:
    return os.getenv("VOICE_REPLIES", "on").strip().lower() not in ("off", "0", "false", "no") \
        and bool(os.getenv("SARVAM_API_KEY"))


# --------------------------------------------------------------------------- #
# 1. What to say
# --------------------------------------------------------------------------- #
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️⃣]")
_URL = re.compile(r"https?://\S+|www\.\S+")


def numbers_in(text: str) -> list[str]:
    return sorted(n.replace(",", "") for n in _NUMBER.findall(text))


def speakable(text: str, max_chars: int = MAX_SPOKEN_CHARS) -> tuple[str, bool]:
    """(what to say, whether something was left out). Keeps the first lines that fit; drops links, menus
    ("a) ... b) ..."), bullets and symbols that a voice would read out literally."""
    lines, cut = [], False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _URL.search(line) or re.search(r"(^|\s)[a-h]\)\s", line) or line.lower().startswith("reply "):
            cut = True                                  # links and choices only make sense on screen
            continue
        if line.startswith("!!") or " !! = " in line:    # the order list's legend for its "!!" marks
            line = line.split("!! =")[0].strip()
        line = re.sub(r"\d️?⃣", "", line)              # keycap numbers: 1️⃣
        line = _EMOJI.sub("", line)
        line = line.replace("[OUT]", "Out of stock:").replace("!!", "urgent:")
        line = re.sub(r"₹\s?([\d,.]+)\s*(lakh|crore)", r"\1 \2 rupees", line)   # ₹1.89 lakh -> 1.89 lakh rupees
        line = re.sub(r"^[-•*]\s*|^\d+[.)]\s+", "", line)        # bullets and list numbers
        line = re.sub(r"[*_~`]", "", line)                       # WhatsApp bold/italics
        line = re.sub(r"₹\s?([\d,]+(?:\.\d+)?)", lambda m: m.group(1).replace(",", "") + " rupees", line)
        line = re.sub(r"\bRs\.?\s?([\d,]+(?:\.\d+)?)", lambda m: m.group(1).replace(",", "") + " rupees", line)
        line = re.sub(r"(?<=\d),(?=\d)", "", line)               # 1,23,456 -> 123456 (read as one number)
        line = (line.replace(" -> ", ", ").replace("->", ", ").replace(" · ", ", ").replace("·", ", ")
                .replace("/kg", " per kg")
                .replace("/day", " a day").replace(" x ", " times ").replace("pcs", "pieces").replace("%", " percent"))
        line = re.sub(r"\s+", " ", line).strip(" ,")
        if not line:
            continue
        if lines and len(" ".join(lines)) + 1 + len(line) > max_chars:
            cut = True
            break
        lines.append(line if line[-1] in ".?!।" else line + ".")
    said = " ".join(lines)
    if len(said) > max_chars:                           # one very long line: end at a sentence
        said, cut = said[:max_chars].rsplit(". ", 1)[0] + ".", True
    return said, cut


# --------------------------------------------------------------------------- #
# 2. Sarvam: translate and speak
# --------------------------------------------------------------------------- #
def _key() -> str:
    key = os.getenv("SARVAM_API_KEY")
    if not key:
        raise SpeechError("SARVAM_API_KEY is not set")
    return key


def _post(url: str, body: dict) -> dict:
    try:
        LIMITER.acquire(timeout=WAIT_SECONDS)
    except RateLimited as e:
        raise SpeechError(f"too many voice replies right now ({e})") from e
    try:
        r = httpx.post(url, json=body, headers={"api-subscription-key": _key()}, timeout=30)
    except httpx.HTTPError as e:
        raise SpeechError(f"Sarvam request failed: {e!r}") from e
    if r.status_code != 200:
        raise SpeechError(f"Sarvam HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError as e:
        raise SpeechError("Sarvam returned something that isn't JSON") from e


def translate(text: str, target: str) -> str:
    """English reply -> the language they spoke. Numbers stay digits; a translation that changed any number
    is not used."""
    if target == "en-IN":
        return text
    out = _post(TRANSLATE_URL, {"input": text, "source_language_code": "en-IN", "target_language_code": target,
                                "model": "mayura:v1", "mode": "modern-colloquial", "numerals_format": "international"})
    translated = (out.get("translated_text") or "").strip()
    if not translated:
        raise SpeechError("empty translation")
    if numbers_in(translated) != numbers_in(text):
        raise SpeechError("the translation changed a number")
    return translated


def synthesize(text: str, language: str) -> bytes:
    """Text -> MP3 bytes (Sarvam bulbul)."""
    import base64
    body = {"text": text, "language_code": language, "model": os.getenv("SARVAM_TTS_MODEL", "bulbul:v3"),
            "pace": float(os.getenv("SARVAM_TTS_PACE", "1.0")), "output_audio_codec": "mp3",
            "enable_preprocessing": True}
    if os.getenv("SARVAM_TTS_SPEAKER"):
        body["speaker"] = os.environ["SARVAM_TTS_SPEAKER"]
    audios = _post(TTS_URL, body).get("audios") or []
    if not audios:
        raise SpeechError("Sarvam returned no audio")
    try:
        return base64.b64decode("".join(audios))
    except ValueError as e:
        raise SpeechError("Sarvam audio isn't valid base64") from e


# --------------------------------------------------------------------------- #
# 3. Serve the file for a few minutes (Vonage fetches it once)
# --------------------------------------------------------------------------- #
_store: dict[str, tuple[float, bytes]] = {}
_lock = threading.Lock()
bp = Blueprint("voice_replies", __name__)


def keep(audio: bytes, now: Optional[float] = None) -> str:
    """Store the audio; returns its public URL. Old files are dropped as new ones arrive."""
    now = time.time() if now is None else now
    token = secrets.token_urlsafe(16)                       # unguessable: the link is the only key
    with _lock:
        for t in [t for t, (exp, _) in _store.items() if exp < now]:
            del _store[t]
        _store[token] = (now + KEEP_SECONDS, audio)
    base = os.getenv("DASHBOARD_URL", "http://localhost:3000").rstrip("/")
    return f"{base}/media/voice/{token}.mp3"


@bp.get("/media/voice/<token>.mp3")
def serve(token: str):
    with _lock:
        item = _store.get(token)
    if not item or item[0] < time.time():
        abort(404)
    return Response(item[1], mimetype="audio/mpeg", headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- #
# The whole thing
# --------------------------------------------------------------------------- #
def speak_reply(phone: str, reply: str, language: Optional[str] = None,
                send: Optional[Callable[[str, str], bool]] = None) -> bool:
    """Say `reply` back to `phone` as a voice note, in the language they spoke. True if it was sent.
    Never raises: the text reply already went out, so a failure here only costs the voice note."""
    if not enabled() or not (reply or "").strip():
        return False
    if send is None:
        from whatsapp.sender import send_audio as send
    lang = language if language in TTS_LANGUAGES else "en-IN"
    started = time.perf_counter()
    try:
        said, cut = speakable(reply)
        if not said:
            return False
        if cut:
            said += " " + SEE_TEXT["en-IN"]
        try:
            spoken = translate(said, lang)
        except SpeechError as e:                         # say it in English rather than not at all
            print(f"[voice reply] +{phone}: {lang} translation not used ({e}); speaking English", flush=True)
            spoken, lang = said, "en-IN"
        url = keep(synthesize(spoken, lang))
    except SpeechError as e:
        print(f"[voice reply] +{phone}: failed: {e}", flush=True)
        return False
    sent = send(phone, url)
    print(f"[voice reply] +{phone}: {lang}, {len(spoken)} chars, "
          f"{round((time.perf_counter() - started) * 1000)} ms{'' if sent else ' (NOT SENT)'}", flush=True)
    return sent
