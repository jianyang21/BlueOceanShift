"""
WhatsApp voice notes -> text, so a voice message takes the same path as a typed one.

    text = transcribe_url(url)   # "" if there was no speech in it

Vonage gives us a media URL for each inbound audio message. We download it and send it to Sarvam's
speech-to-text API (model saaras:v4). In the default "translate" mode Saaras writes what was said as
English text, whatever Indian language was spoken; the caller (whatsapp/server.py) then handles that
text exactly like a typed message: STOP, team commands, the classifier and the workflows.

Sarvam's REST API takes at most 30 seconds of audio, so longer notes are refused before any API call
(VoiceTooLong) and the person is asked for a shorter one.

Environment:
    SARVAM_API_KEY     required
    SARVAM_STT_MODEL   optional, default saaras:v4
    SARVAM_STT_MODE    optional, default translate (English text). Also: transcribe, codemix, translit, verbatim
    STT_RATE_LIMIT     optional, transcriptions allowed per window (default 10)
    STT_RATE_WINDOW    optional, window in seconds (default 60)

Calls are spaced by the shared rate limiter (rate_limiter/), so every process together stays under the
key's quota. A voice note waits up to 20 s (STT_WAIT_SECONDS) for a free slot, then is refused politely.
"""
from __future__ import annotations

import os
from typing import Optional

import httpx
from dotenv import load_dotenv

from rate_limiter import RateLimited, env_limiter

load_dotenv()

SARVAM_URL = "https://api.sarvam.ai/speech-to-text"
DEFAULT_MODEL = "saaras:v4"
DEFAULT_MODE = "translate"
MAX_SECONDS = 30               # Sarvam's REST limit per request
MAX_BYTES = 10 * 1024 * 1024   # a sanity cap on what we download
DEFAULT_MIME = "audio/ogg"     # WhatsApp voice notes are Ogg/Opus
STT_LIMITER = env_limiter("sarvam:stt", "STT", limit=10, window_seconds=60)
STT_WAIT_SECONDS = 20          # the person is waiting for a reply; don't hold them longer than this
_EXTENSIONS = {"audio/ogg": "ogg", "audio/opus": "opus", "audio/wav": "wav", "audio/x-wav": "wav",
               "audio/wave": "wav", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac",
               "audio/amr": "amr", "audio/webm": "webm", "audio/flac": "flac"}


class VoiceError(Exception):
    """The voice note couldn't be fetched or transcribed. The message is for the log, not the user."""


class VoiceTooLong(VoiceError):
    """Longer than Sarvam's REST API accepts (MAX_SECONDS)."""


def _mime(content_type: Optional[str]) -> str:
    """'audio/ogg; codecs=opus' -> 'audio/ogg'. Anything that isn't audio falls back to Ogg."""
    base = (content_type or "").split(";")[0].strip().lower()
    return base if base.startswith("audio/") else DEFAULT_MIME


def download(url: str) -> tuple[bytes, str]:
    """Vonage media URL -> (audio bytes, mime type). Like the bill photos, tries without auth first,
    then with the API key and secret (some accounts need it)."""
    r = httpx.get(url, timeout=30, follow_redirects=True)
    if r.status_code in (401, 403) and os.getenv("VONAGE_API_KEY"):
        r = httpx.get(url, timeout=30, follow_redirects=True,
                      auth=(os.environ["VONAGE_API_KEY"], os.getenv("VONAGE_API_SECRET", "")))
    if r.status_code != 200:
        raise VoiceError(f"download failed: HTTP {r.status_code}")
    if len(r.content) > MAX_BYTES:
        raise VoiceError(f"voice note too large: {len(r.content)} bytes (max {MAX_BYTES})")
    if not r.content:
        raise VoiceError("voice note is empty")
    return r.content, _mime(r.headers.get("content-type"))


# --------------------------------------------------------------------------- #
# Duration, read from the file header (no decoding), so long notes cost no API call
# --------------------------------------------------------------------------- #
def _ogg_opus_seconds(audio: bytes) -> Optional[float]:
    """Ogg/Opus: the last page's granule position counts 48 kHz samples, minus the header's pre-skip."""
    head = audio.find(b"OpusHead")
    last = audio.rfind(b"OggS")
    if head < 0 or last < 0 or len(audio) < last + 14 or len(audio) < head + 12:
        return None
    granule = int.from_bytes(audio[last + 6:last + 14], "little")
    pre_skip = int.from_bytes(audio[head + 10:head + 12], "little")
    return max(0, granule - pre_skip) / 48000


def _wav_seconds(audio: bytes) -> Optional[float]:
    """WAV: the data chunk's size divided by the fmt chunk's bytes per second."""
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    pos, byte_rate = 12, None
    while pos + 8 <= len(audio):
        chunk, size = audio[pos:pos + 4], int.from_bytes(audio[pos + 4:pos + 8], "little")
        if chunk == b"fmt " and size >= 12:
            byte_rate = int.from_bytes(audio[pos + 16:pos + 20], "little")
        elif chunk == b"data":
            return size / byte_rate if byte_rate else None
        pos += 8 + size + (size & 1)
    return None


def duration_seconds(audio: bytes) -> Optional[float]:
    """Length of an Ogg/Opus or WAV file, or None for other formats (those go to Sarvam unchecked)."""
    if audio[:4] == b"OggS":
        return _ogg_opus_seconds(audio)
    if audio[:4] == b"RIFF":
        return _wav_seconds(audio)
    return None


# --------------------------------------------------------------------------- #
# Sarvam
# --------------------------------------------------------------------------- #
def _error_message(r: httpx.Response) -> str:
    try:
        err = r.json().get("error") or {}
        return f"{err.get('code')}: {err.get('message')}"
    except ValueError:
        return r.text[:200]


def transcribe(audio: bytes, mime: str = DEFAULT_MIME) -> str:
    """Audio -> what was said (English text in the default translate mode), or "" if there was no speech."""
    return transcribe_with_language(audio, mime)[0]


def transcribe_with_language(audio: bytes, mime: str = DEFAULT_MIME) -> tuple[str, Optional[str]]:
    """Audio -> (what was said, the language spoken, e.g. "ta-IN"; None if Sarvam couldn't tell).
    The language is what the spoken reply is said in (whatsapp/speech.py)."""
    key = os.getenv("SARVAM_API_KEY")
    if not key:  # checked before taking a slot: a missing key shouldn't use up the budget
        raise VoiceError("SARVAM_API_KEY is not set")
    seconds = duration_seconds(audio)
    if seconds is not None and seconds > MAX_SECONDS:
        raise VoiceTooLong(f"voice note is {seconds:.0f} s (max {MAX_SECONDS} s)")
    try:
        STT_LIMITER.acquire(timeout=STT_WAIT_SECONDS)
    except RateLimited as e:
        raise VoiceError(f"too many voice notes right now ({e})") from e

    try:
        r = httpx.post(
            SARVAM_URL,
            headers={"api-subscription-key": key},
            data={"model": os.getenv("SARVAM_STT_MODEL", DEFAULT_MODEL),
                  "mode": os.getenv("SARVAM_STT_MODE", DEFAULT_MODE)},  # no language_code: auto-detect
            files={"file": (f"voice.{_EXTENSIONS.get(mime, 'ogg')}", audio, mime)},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise VoiceError(f"Sarvam request failed: {e!r}") from e
    if r.status_code != 200:
        raise VoiceError(f"Sarvam HTTP {r.status_code}: {_error_message(r)}")
    try:
        body = r.json()
    except ValueError as e:
        raise VoiceError("Sarvam returned something that isn't JSON") from e
    transcript = body.get("transcript") or ""
    return " ".join(transcript.split()), body.get("language_code") or None  # one line, no stray whitespace


def transcribe_url(url: str) -> str:
    return transcribe_url_with_language(url)[0]


def transcribe_url_with_language(url: str) -> tuple[str, Optional[str]]:
    audio, mime = download(url)
    return transcribe_with_language(audio, mime)
