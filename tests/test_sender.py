"""Offline: sending paces through the shared limiter and retries Vonage's 429s."""
import httpx
import pytest

import whatsapp.sender as sender


class FakeLimiter:
    def __init__(self):
        self.calls = 0

    def acquire(self, timeout=None):
        self.calls += 1


@pytest.fixture
def vonage(monkeypatch):
    monkeypatch.setenv("VONAGE_API_KEY", "k")
    monkeypatch.setenv("VONAGE_API_SECRET", "s")
    limiter, slept, answers, posted = FakeLimiter(), [], [], []
    monkeypatch.setattr(sender, "LIMITER", limiter)
    monkeypatch.setattr(sender, "_sleep", slept.append)

    def post(url, json, auth, timeout):
        posted.append(json)
        code, headers = answers.pop(0)
        return httpx.Response(code, headers=headers, request=httpx.Request("POST", url))

    monkeypatch.setattr(sender.httpx, "post", post)
    return limiter, slept, answers, posted


def test_sent_once_through_the_limiter(vonage):
    limiter, slept, answers, posted = vonage
    answers.append((202, {}))
    assert sender.send_text("+919800000001", "hi") is True
    assert (limiter.calls, slept, posted[0]["to"]) == (1, [], "919800000001")


def test_429_is_retried(vonage):
    limiter, slept, answers, posted = vonage
    answers += [(429, {}), (429, {"Retry-After": "3"}), (202, {})]
    assert sender.send_text("919800000001", "hi") is True
    assert (len(posted), slept, limiter.calls) == (3, [1.0, 3.0], 3)


def test_429_gives_up_after_the_retries(vonage, capsys):
    _, slept, answers, posted = vonage
    answers += [(429, {})] * 4
    assert sender.send_text("919800000001", "hi") is False
    assert (len(posted), slept) == (4, [1.0, 2.0, 4.0])
    assert "failed: HTTP 429" in capsys.readouterr().out


def test_other_errors_are_not_retried(vonage):
    _, slept, answers, posted = vonage
    answers.append((401, {}))
    assert sender.send_text("919800000001", "hi") is False
    assert (len(posted), slept) == (1, [])


def test_busy_limiter_still_sends(vonage, monkeypatch):
    _, _, answers, posted = vonage

    def busy(timeout=None):
        raise sender.RateLimited(sender.LIMITER, "all", 5)

    monkeypatch.setattr(sender.LIMITER, "acquire", busy)
    answers.append((202, {}))
    assert sender.send_text("919800000001", "hi") is True and len(posted) == 1


@pytest.mark.parametrize("header, attempt, wait", [(None, 0, 1), (None, 2, 4), ("2.5", 0, 2.5), ("600", 0, 10),
                                                   ("soon", 1, 2), ("0", 1, 2)])
def test_retry_after(header, attempt, wait):
    resp = httpx.Response(429, headers={"Retry-After": header} if header else {})
    assert sender._retry_after(resp, attempt) == wait
