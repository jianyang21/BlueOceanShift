"""Offline: voice notes are downloaded, transcribed and then handled like typed text.
Vonage, Sarvam, Redis and WhatsApp sending are all faked."""
import io
import wave
from types import SimpleNamespace

import httpx
import pytest

import whatsapp.server as srv
import whatsapp.voice as voice
from rate_limiter import RateLimited, RateLimiter
from rbac import Principal

PHONE = "919800000090"
URL = "https://api.nexmo.com/v3/media/abc"
AUDIO = {"message_uuid": "v-1", "message_type": "audio", "audio": {"url": URL}, "from": PHONE,
         "profile": {"name": "Dev"}, "channel": "whatsapp"}


# --------------------------------------------------------------------------- #
# Webhook route
# --------------------------------------------------------------------------- #
class FakePool:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append((fn.__name__, args))


@pytest.fixture
def web(monkeypatch):
    for name in ("VONAGE_SIGNATURE_SECRET", "WEBHOOK_TOKEN", "VONAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")
    pool = FakePool()
    monkeypatch.setattr(srv, "_pool", pool)
    monkeypatch.setattr(srv, "is_duplicate", lambda uuid: False)
    monkeypatch.setattr(srv, "check_rate", lambda phone, member=None: "allow")
    client = srv.app.test_client()
    client.pool = pool
    return client


def test_voice_note_is_queued_for_transcription(web):
    assert web.post("/webhooks/inbound", json=AUDIO).status_code == 200
    assert web.pool.jobs == [("handle_voice", (PHONE, "Dev", URL))]


def test_voice_note_goes_through_the_same_retry_and_rate_checks(web, monkeypatch):
    monkeypatch.setattr(srv, "is_duplicate", lambda uuid: True)
    web.post("/webhooks/inbound", json=AUDIO)
    monkeypatch.setattr(srv, "is_duplicate", lambda uuid: False)
    monkeypatch.setattr(srv, "check_rate", lambda phone, member=None: "drop")
    web.post("/webhooks/inbound", json=AUDIO)
    assert web.pool.jobs == []


# --------------------------------------------------------------------------- #
# handle_voice
# --------------------------------------------------------------------------- #
@pytest.fixture
def bot(monkeypatch):
    """handle_voice with a registered sender; records what's sent and what reaches handle_message."""
    sent, handled = [], []
    monkeypatch.setattr(srv, "send_text", lambda to, text: sent.append((to, text)) or True)
    monkeypatch.setattr(srv, "get_principal", lambda phone: Principal(
        user_id="u1", phone=phone, name="Dev", is_active=True))
    monkeypatch.setattr(srv, "handle_message", lambda s, n, t: handled.append((s, n, t)) or "outcome")
    return SimpleNamespace(sent=sent, handled=handled)


def test_transcript_takes_the_text_path(bot, monkeypatch):
    monkeypatch.setattr(srv, "transcribe_url_with_language", lambda url: ("How much did I collect today?", "en-IN"))
    assert srv.handle_voice(PHONE, "Dev", URL) == "outcome"
    assert bot.handled == [(PHONE, "Dev", "How much did I collect today?")]
    assert bot.sent == []  # the reply comes from handle_message


def test_unregistered_numbers_cost_nothing_and_get_no_reply(bot, monkeypatch):
    monkeypatch.setattr(srv, "get_principal", lambda phone: None)
    monkeypatch.setattr(srv, "transcribe_url_with_language", lambda url: pytest.fail("must not download or transcribe"))
    assert srv.handle_voice(PHONE, "Dev", URL) is None
    assert bot.sent == [] and bot.handled == []


def test_silence_gets_a_please_try_again(bot, monkeypatch):
    monkeypatch.setattr(srv, "transcribe_url_with_language", lambda url: ("", None))
    srv.handle_voice(PHONE, "Dev", URL)
    assert bot.sent == [(PHONE, srv.VOICE_EMPTY_REPLY)] and bot.handled == []


def test_failed_transcription_gets_a_polite_reply(bot, monkeypatch):
    def boom(url):
        raise voice.VoiceError("Gemini transcription failed: 503")
    monkeypatch.setattr(srv, "transcribe_url_with_language", boom)
    srv.handle_voice(PHONE, "Dev", URL)
    assert bot.sent == [(PHONE, srv.VOICE_ERROR_REPLY)] and bot.handled == []


def test_lookup_failure_sends_nothing(bot, monkeypatch):
    def down(phone):
        raise ConnectionError("redis down")
    monkeypatch.setattr(srv, "get_principal", down)  # can't tell if the sender is registered
    srv.handle_voice(PHONE, "Dev", URL)
    assert bot.sent == [] and bot.handled == []


# --------------------------------------------------------------------------- #
# whatsapp/voice.py
# --------------------------------------------------------------------------- #
def response(status=200, content=b"OggS...", ctype="audio/ogg; codecs=opus"):
    return httpx.Response(status, content=content, headers={"content-type": ctype})


def test_download_returns_audio_and_mime(monkeypatch):
    monkeypatch.setattr(voice.httpx, "get", lambda url, **kw: response())
    assert voice.download(URL) == (b"OggS...", "audio/ogg")


def test_download_retries_with_the_api_key(monkeypatch):
    monkeypatch.setenv("VONAGE_API_KEY", "key")
    monkeypatch.setenv("VONAGE_API_SECRET", "secret")
    auths = []

    def get(url, **kw):
        auths.append(kw.get("auth"))
        return response(401) if len(auths) == 1 else response()
    monkeypatch.setattr(voice.httpx, "get", get)
    assert voice.download(URL)[0] == b"OggS..."
    assert auths == [None, ("key", "secret")]


@pytest.mark.parametrize("resp, why", [
    (response(404), "HTTP 404"),
    (response(content=b"x" * (voice.MAX_BYTES + 1)), "too large"),
    (response(content=b""), "empty"),
])
def test_download_refuses_bad_media(monkeypatch, resp, why):
    monkeypatch.delenv("VONAGE_API_KEY", raising=False)
    monkeypatch.setattr(voice.httpx, "get", lambda url, **kw: resp)
    with pytest.raises(voice.VoiceError, match=why):
        voice.download(URL)


@pytest.mark.parametrize("ctype, mime", [
    ("audio/ogg; codecs=opus", "audio/ogg"), ("audio/mpeg", "audio/mpeg"),
    ("application/octet-stream", "audio/ogg"), (None, "audio/ogg"),
])
def test_mime(ctype, mime):
    assert voice._mime(ctype) == mime


class FreeLimiter:
    def __init__(self, full=False):
        self.full, self.calls = full, 0

    def acquire(self, key="all", timeout=None):
        self.calls += 1
        if self.full:
            raise RateLimited(RateLimiter("sarvam:stt", 10, 60), "all", 12.0)


def wav(seconds: float, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(2 * int(rate * seconds)))  # silence, 16-bit mono
    return buf.getvalue()


def ogg_opus(seconds: float, pre_skip: int = 312) -> bytes:
    """Just enough Ogg/Opus for the duration check: an OpusHead and a last page with a granule position."""
    head = b"OggS" + bytes(24) + b"OpusHead" + bytes([1, 1]) + pre_skip.to_bytes(2, "little") + bytes(8)
    granule = int(seconds * 48000) + pre_skip
    return head + b"...audio..." + b"OggS" + bytes(2) + granule.to_bytes(8, "little") + bytes(16)


@pytest.fixture
def sarvam(monkeypatch):
    """A fake Sarvam API: set .reply (status, json) and read .calls."""
    api = SimpleNamespace(calls=[], reply=(200, {"request_id": "r1", "transcript": "hello",
                                                 "language_code": "ta-IN"}))

    def post(url, headers, data, files, timeout):
        api.calls.append(SimpleNamespace(url=url, headers=headers, data=data, files=files))
        status, body = api.reply
        return httpx.Response(status, json=body)

    monkeypatch.setattr(voice.httpx, "post", post)
    monkeypatch.setattr(voice, "STT_LIMITER", FreeLimiter())
    monkeypatch.setenv("SARVAM_API_KEY", "sarvam-test-key")
    monkeypatch.delenv("SARVAM_STT_MODEL", raising=False)
    monkeypatch.delenv("SARVAM_STT_MODE", raising=False)
    return api


@pytest.mark.parametrize("said, text", [
    ("  Remind me at 3 pm,\n a consignment is coming today. ", "Remind me at 3 pm, a consignment is coming today."),
    ("", ""), (None, ""),
])
def test_transcribe(sarvam, said, text):
    sarvam.reply = (200, {"request_id": "r1", "transcript": said})
    assert voice.transcribe(b"OggS...", "audio/ogg") == text


def test_request_is_saaras_v4_translate_with_auto_language(sarvam):
    voice.transcribe(b"OggS...", "audio/ogg")
    call = sarvam.calls[0]
    assert call.url == "https://api.sarvam.ai/speech-to-text"
    assert call.headers == {"api-subscription-key": "sarvam-test-key"}
    assert call.data == {"model": "saaras:v4", "mode": "translate"}  # no language_code: Sarvam detects it
    assert call.files["file"] == ("voice.ogg", b"OggS...", "audio/ogg")


def test_model_and_mode_come_from_env(sarvam, monkeypatch):
    monkeypatch.setenv("SARVAM_STT_MODEL", "saaras:v3")
    monkeypatch.setenv("SARVAM_STT_MODE", "codemix")
    voice.transcribe(wav(1), "audio/wav")
    assert sarvam.calls[0].data == {"model": "saaras:v3", "mode": "codemix"}
    assert sarvam.calls[0].files["file"][0] == "voice.wav"


@pytest.mark.parametrize("status, code", [(403, "invalid_api_key_error"), (429, "insufficient_quota_error"),
                                          (500, "internal_server_error")])
def test_sarvam_errors_become_voice_errors(sarvam, status, code):
    sarvam.reply = (status, {"error": {"request_id": "r1", "message": "nope", "code": code}})
    with pytest.raises(voice.VoiceError, match=f"HTTP {status}: {code}"):
        voice.transcribe(b"OggS...")


def test_network_errors_become_voice_errors(sarvam, monkeypatch):
    def down(*a, **kw):
        raise httpx.ConnectError("no route")
    monkeypatch.setattr(voice.httpx, "post", down)
    with pytest.raises(voice.VoiceError, match="request failed"):
        voice.transcribe(b"OggS...")


def test_rate_limited_transcription_is_refused_without_calling_sarvam(sarvam, monkeypatch):
    monkeypatch.setattr(voice, "STT_LIMITER", FreeLimiter(full=True))
    with pytest.raises(voice.VoiceError, match="too many voice notes"):
        voice.transcribe(b"OggS...")
    assert sarvam.calls == []


def test_needs_the_sarvam_key_and_never_uses_gemini_keys(sarvam, monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY")
    monkeypatch.setenv("GEMINI_API_KEY", "bill-photo-key")
    limiter = FreeLimiter()
    monkeypatch.setattr(voice, "STT_LIMITER", limiter)
    with pytest.raises(voice.VoiceError, match="SARVAM_API_KEY is not set"):
        voice.transcribe(b"OggS...")
    assert sarvam.calls == [] and limiter.calls == 0  # a missing key doesn't use up a slot


@pytest.mark.parametrize("make, seconds", [
    (lambda: wav(8), 8), (lambda: wav(31, rate=8000), 31), (lambda: ogg_opus(12.5), 12.5),
    (lambda: ogg_opus(45), 45), (lambda: b"ID3 an mp3", None), (lambda: b"OggS but not opus", None),
], ids=["wav-8s", "wav-31s-8k", "ogg-12.5s", "ogg-45s", "mp3-unknown", "ogg-not-opus"])
def test_duration(make, seconds):
    got = voice.duration_seconds(make())
    assert got == (pytest.approx(seconds) if seconds is not None else None)


@pytest.mark.parametrize("make", [lambda: wav(31), lambda: ogg_opus(45)], ids=["wav-31s", "ogg-45s"])
def test_notes_over_30_seconds_are_refused_before_calling_sarvam(sarvam, make):
    with pytest.raises(voice.VoiceTooLong):
        voice.transcribe(make())
    assert sarvam.calls == []


def test_too_long_gets_its_own_reply(bot, monkeypatch):
    def too_long(url):
        raise voice.VoiceTooLong("voice note is 45 s (max 30 s)")
    monkeypatch.setattr(srv, "transcribe_url_with_language", too_long)
    srv.handle_voice(PHONE, "Dev", URL)
    assert bot.sent == [(PHONE, srv.VOICE_TOO_LONG_REPLY)] and "30 seconds" in srv.VOICE_TOO_LONG_REPLY
