"""Offline: what llm.chat_json sends to Sarvam (the client is a stub; live calls are in the *_llm tests)."""
from types import SimpleNamespace

import pytest

import llm


class FakeClient:
    def __init__(self, content='{"ok": true}'):
        self.calls, self.content = [], content
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def with_options(self, **kw):
        self.options = kw
        return self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))])


@pytest.fixture(autouse=True)
def no_limiter(monkeypatch):
    monkeypatch.setattr(llm.LIMITER, "acquire", lambda **kw: None)


def test_json_mode_at_temperature_zero_with_thinking_off(monkeypatch):
    monkeypatch.setattr(llm, "REASONING", "off")
    fake = FakeClient()
    assert llm.chat_json([{"role": "user", "content": "hi"}], fake) == '{"ok": true}'
    call = fake.calls[0]
    assert call["model"] == llm.MODEL and call["temperature"] == 0
    assert call["response_format"] == {"type": "json_object"}
    assert call["extra_body"] == {"reasoning_effort": None}  # Sarvam rejects "none"; null turns thinking off
    assert "reasoning_effort" not in call


def test_reasoning_level_is_passed_through(monkeypatch):
    monkeypatch.setattr(llm, "REASONING", "low")
    fake = FakeClient()
    llm.chat_json([], fake)
    assert fake.calls[0]["reasoning_effort"] == "low" and "extra_body" not in fake.calls[0]


def test_one_call_can_override_model_reasoning_and_room(monkeypatch):
    monkeypatch.setattr(llm, "REASONING", "off")
    fake = FakeClient()
    llm.chat_json([], fake, model="sarvam-105b", reasoning="low", max_tokens=8192)
    call = fake.calls[0]
    assert (call["model"], call["reasoning_effort"], call["max_tokens"]) == ("sarvam-105b", "low", 8192)


def test_one_call_can_wait_longer():
    fake = FakeClient()
    llm.chat_json([], fake, timeout=180)
    assert fake.options == {"timeout": 180}


def test_empty_reply_is_empty_text():
    assert llm.chat_json([], FakeClient(content=None)) == ""
