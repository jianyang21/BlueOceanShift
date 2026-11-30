"""Offline: a voice note gets a spoken reply in the language it was spoken in (whatsapp/speech.py).
Sarvam (translate + text-to-speech), Vonage and Redis are faked."""
import base64
from types import SimpleNamespace

import httpx
import pytest

import whatsapp.sender as sender
import whatsapp.server as srv
import whatsapp.speech as speech

PHONE = "919800000090"
MP3 = b"ID3\x04fake-mp3-bytes"


class FreeLimiter:
    def acquire(self, timeout=None):
        return None


@pytest.fixture
def sarvam(monkeypatch):
    """Fake Sarvam: /translate returns .translation (or the input), /text-to-speech returns MP3."""
    api = SimpleNamespace(calls=[], translation=None, tts_status=200)

    def post(url, json, headers, timeout):
        api.calls.append(SimpleNamespace(url=url, body=json, headers=headers))
        if url == speech.TRANSLATE_URL:
            return httpx.Response(200, json={"translated_text": api.translation or json["input"],
                                             "source_language_code": "en-IN"})
        if api.tts_status != 200:
            return httpx.Response(api.tts_status, json={"error": {"code": "x", "message": "down"}})
        return httpx.Response(200, json={"request_id": "r", "audios": [base64.b64encode(MP3).decode()]})

    monkeypatch.setattr(speech.httpx, "post", post)
    monkeypatch.setattr(speech, "LIMITER", FreeLimiter())
    monkeypatch.setenv("SARVAM_API_KEY", "sarvam-test-key")
    monkeypatch.setenv("DASHBOARD_URL", "https://bot.example.com")
    monkeypatch.delenv("VOICE_REPLIES", raising=False)
    monkeypatch.delenv("SARVAM_TTS_SPEAKER", raising=False)
    speech._store.clear()
    return api


# --------------------------------------------------------------------------- #
# What gets said
# --------------------------------------------------------------------------- #
def test_amounts_symbols_and_lists_are_made_sayable():
    said, cut = speech.speakable("*Sales today*: ₹1,23,456 from 96 bills.\n- Garlic: 7 kg left · ₹200/kg")
    assert said == "Sales today: 123456 rupees from 96 bills. Garlic: 7 kg left, 200 rupees per kg."
    assert not cut


def test_links_and_menus_stay_in_the_text_message():
    said, cut = speech.speakable("Your report is ready.\nhttps://bot.example.com/d/abc\n"
                                 '1. Line 3 "vathal" - which item?\n   a) Red Chilli *  b) remove line\n'
                                 'Reply like "1a 2b".')
    assert said == 'Your report is ready. Line 3 "vathal" - which item?' and cut


def test_long_replies_are_cut_to_about_30_seconds():
    said, cut = speech.speakable("\n".join(f"Item {i}: {i} pieces left." for i in range(200)))
    assert len(said) <= speech.MAX_SPOKEN_CHARS and cut


# --------------------------------------------------------------------------- #
# Sarvam calls
# --------------------------------------------------------------------------- #
def test_tamil_speaker_hears_tamil(sarvam):
    sent = []
    ok = speech.speak_reply(PHONE, "Garlic: 7 kg left.", "ta-IN", send=lambda to, url: sent.append((to, url)) or True)
    assert ok and sent[0][0] == PHONE and sent[0][1].startswith("https://bot.example.com/media/voice/")
    tr, tts = sarvam.calls
    assert tr.body["target_language_code"] == "ta-IN" and tr.body["numerals_format"] == "international"
    assert tts.body["language_code"] == "ta-IN" and tts.body["output_audio_codec"] == "mp3"
    assert tts.headers == {"api-subscription-key": "sarvam-test-key"}


def test_english_is_not_translated(sarvam):
    speech.speak_reply(PHONE, "Garlic: 7 kg left.", "en-IN", send=lambda to, url: True)
    assert [c.url for c in sarvam.calls] == [speech.TTS_URL]


def test_unknown_language_is_spoken_in_english(sarvam):
    speech.speak_reply(PHONE, "Garlic: 7 kg left.", None, send=lambda to, url: True)
    assert sarvam.calls[-1].body["language_code"] == "en-IN"


def test_a_translation_that_changes_a_number_is_not_used(sarvam):
    sarvam.translation = "பூண்டு 9 கிலோ உள்ளது."          # 7 became 9
    speech.speak_reply(PHONE, "Garlic: 7 kg left.", "ta-IN", send=lambda to, url: True)
    tts = sarvam.calls[-1].body
    assert tts["language_code"] == "en-IN" and tts["text"] == "Garlic: 7 kg left."


def test_speech_failure_never_breaks_the_reply(sarvam):
    sarvam.tts_status = 500
    sent = []
    assert speech.speak_reply(PHONE, "Garlic: 7 kg left.", "en-IN", send=lambda to, url: sent.append(url)) is False
    assert sent == []


def test_voice_replies_can_be_switched_off(sarvam, monkeypatch):
    monkeypatch.setenv("VOICE_REPLIES", "off")
    assert speech.speak_reply(PHONE, "Garlic: 7 kg left.", "en-IN", send=lambda to, url: True) is False
    assert sarvam.calls == []


# --------------------------------------------------------------------------- #
# Serving the file to Vonage, and sending it
# --------------------------------------------------------------------------- #
def test_the_audio_link_works_once_and_expires(sarvam):
    url = speech.keep(MP3)
    path = url.removeprefix("https://bot.example.com")
    client = srv.app.test_client()
    r = client.get(path)
    assert r.status_code == 200 and r.data == MP3 and r.mimetype == "audio/mpeg"
    assert client.get("/media/voice/not-a-token.mp3").status_code == 404
    speech._store[path.split("/")[-1].removesuffix(".mp3")] = (0, MP3)     # expired
    assert client.get(path).status_code == 404


def test_send_audio_posts_a_whatsapp_audio_message(monkeypatch):
    posted = []
    monkeypatch.setenv("VONAGE_API_KEY", "k")
    monkeypatch.setenv("VONAGE_API_SECRET", "s")
    monkeypatch.setattr(sender, "LIMITER", FreeLimiter())
    monkeypatch.setattr(sender.httpx, "post", lambda url, json, auth, timeout: posted.append(json)
                        or httpx.Response(202, json={"message_uuid": "m"}))
    assert sender.send_audio("+" + PHONE, "https://bot.example.com/media/voice/t.mp3")
    assert posted == [{"from": sender.SANDBOX_NUMBER, "to": PHONE, "message_type": "audio",
                       "audio": {"url": "https://bot.example.com/media/voice/t.mp3"}, "channel": "whatsapp"}]


# --------------------------------------------------------------------------- #
# The voice-note path in the server
# --------------------------------------------------------------------------- #
@pytest.fixture
def heard(monkeypatch):
    spoken = []
    monkeypatch.setattr(srv, "get_principal", lambda phone: SimpleNamespace(is_active=True))
    monkeypatch.setattr(srv, "transcribe_url_with_language", lambda url: ("poondu evlo irukku", "ta-IN"))
    monkeypatch.setattr(srv.speech, "speak_reply", lambda phone, reply, lang: spoken.append((phone, reply, lang)))
    return spoken


def test_a_voice_note_is_answered_in_text_then_in_voice(heard, monkeypatch):
    monkeypatch.setattr(srv, "handle_message", lambda s, n, t: srv.Outcome(reply="Garlic: 7 kg left.", sent=True))
    srv.handle_voice(PHONE, "Dev", "https://api.nexmo.com/v3/media/a")
    assert heard == [(PHONE, "Garlic: 7 kg left.", "ta-IN")]


def test_no_voice_when_the_text_reply_did_not_go_out(heard, monkeypatch):
    monkeypatch.setattr(srv, "handle_message", lambda s, n, t: srv.Outcome(reply="Garlic: 7 kg left.", sent=False))
    srv.handle_voice(PHONE, "Dev", "https://api.nexmo.com/v3/media/a")
    assert heard == []
