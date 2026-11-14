"""
workflows.inventory.handle(text, phone): the inventory workflow's entry point for whatsapp/server.py, and how the
bridge routes messages. Our stock answers come first; workflows.shop (used as it is) gets everything else.
No LLM calls: the shop workflow and the classifier are replaced by fakes where they would be reached.
"""
import uuid

import pytest

pytestmark = pytest.mark.integration

KIRANA_OWNER = "919840112233"      # M001 Sri Murugan Stores (shop data)


@pytest.fixture
def shop_data(seeded_db):
    from workflows.inventory.store import db
    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")


@pytest.fixture
def shop_fallback(monkeypatch):
    """workflows.shop.handle replaced by a fake that records what reached it (it would call the LLM)."""
    import workflows.shop as shop
    seen = []
    monkeypatch.setattr(shop, "handle", lambda text, phone: seen.append(text) or "SHOP REPLY")
    return seen


def test_our_stock_question_is_answered_without_the_shop_llm(shop_data, shop_fallback):
    from workflows.inventory import handle
    assert handle("how much poondu left?", KIRANA_OWNER).startswith("Garlic (பூண்டு): ")
    assert shop_fallback == []


def test_what_we_dont_cover_goes_to_the_shop_workflow(shop_data, shop_fallback):
    from workflows.inventory import handle
    assert handle("what's the price of toor dal", KIRANA_OWNER) == "SHOP REPLY"
    assert shop_fallback == ["what's the price of toor dal"]


def test_bill_commands_come_first(shop_data, shop_fallback):
    from workflows.inventory import handle
    assert handle("UNDO", KIRANA_OWNER) == "Nothing to undo."
    assert shop_fallback == []


def test_business_without_shop_data_gets_the_shop_reply(seeded_db, shop_fallback):
    """Dev-seed shop (no products): handled by workflows.shop without touching our tables (CI has none)."""
    from tests.conftest import KIRANA_OWNER as SHARMA_OWNER
    from workflows.inventory import handle
    assert handle("UNDO", SHARMA_OWNER) == "SHOP REPLY"
    assert handle("how much rice is left?", SHARMA_OWNER) == "SHOP REPLY"


def test_agent_sends_stock_questions_to_our_handle(shop_data, shop_fallback, monkeypatch):
    """The agent's stock_query tool (agent/tools.py) uses workflows.inventory.handle now that it exists."""
    from whatsapp import server as wa
    monkeypatch.setattr(wa, "send_text", lambda to, text: True)
    monkeypatch.setattr("llm.chat_json", lambda messages, **kw: '{"tasks": [{"tool": "stock_query", '
                                                                '"request": "how much poondu left?"}]}')
    out = wa.handle_message(KIRANA_OWNER, "owner", "how much poondu left?")
    assert out.category == "plan: stock_query" and out.reply.startswith("Garlic")
    assert shop_fallback == []


# --------------------------------------------------------------------------- #
# The bridge: what it takes before the classifier, with the server's own retry and rate-limit guards
# --------------------------------------------------------------------------- #
@pytest.fixture
def bridge(monkeypatch):
    from whatsapp import server as wa
    from workflows.inventory import whatsapp_bridge as wb
    calls, rate = [], {"verdict": "allow"}
    monkeypatch.setattr(wb, "handle_text", lambda s, t: calls.append(("inventory", t)))
    monkeypatch.setattr(wb, "handle_photo", lambda s, url, suf: calls.append(("photo", url)))
    monkeypatch.setattr(wa, "handle_message", lambda s, n, t: calls.append(("team", t)))
    monkeypatch.setattr(wa, "send_rate_limit_notice", lambda s: calls.append(("slow down", s)))
    for name in ("VONAGE_SIGNATURE_SECRET", "WEBHOOK_TOKEN", "VONAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")                                  # webhook auth: open dev mode
    monkeypatch.setattr(wa, "GUARD_PREFIX", f"test:{uuid.uuid4().hex}:")  # retry records of this test only
    monkeypatch.setattr(wa, "check_rate", lambda phone, member=None: rate["verdict"])

    class RunNow:
        def __init__(self, target, args=(), daemon=None, **_):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    class InlinePool:
        def submit(self, fn, *args):
            fn(*args)

    monkeypatch.setattr(wb.threading, "Thread", RunNow)
    monkeypatch.setattr(wa, "_pool", InlinePool())
    client = wb.app.test_client()

    def post(text=None, image=None, mid=None):
        body = {"from": KIRANA_OWNER, "message_uuid": mid or uuid.uuid4().hex}
        body.update({"message_type": "image", "image": {"url": image}} if image else
                    {"message_type": "text", "text": text})
        return client.post("/webhooks/inbound", json=body)

    return post, calls, rate


def test_bridge_takes_questions_and_photos_passes_alerts_on(shop_data, bridge):
    post, calls, _ = bridge
    post("how much poondu left?")
    post(image="https://x/bill.jpg")
    post("tell me when poondu goes below 2 kg")
    assert calls == [("inventory", "how much poondu left?"), ("photo", "https://x/bill.jpg"),
                     ("team", "tell me when poondu goes below 2 kg")]


def test_bridge_skips_vonage_retries(shop_data, bridge):
    post, calls, _ = bridge
    post("how much poondu left?", mid="same-id")
    post("how much poondu left?", mid="same-id")                       # Vonage re-sent it
    assert calls == [("inventory", "how much poondu left?")]


def test_message_we_pass_on_is_not_marked_as_seen(shop_data, bridge):
    """Our retry check must not run for messages the server handles, or the server would think it's a retry."""
    from whatsapp import server as wa
    post, calls, _ = bridge
    post("tell me when poondu goes below 2 kg", mid="passed-on")
    assert not wa.is_duplicate("other-id") and calls == [("team", "tell me when poondu goes below 2 kg")]


def test_bridge_applies_the_rate_limit(shop_data, bridge):
    post, calls, rate = bridge
    rate["verdict"] = "warn"
    post("how much poondu left?")
    rate["verdict"] = "drop"
    post("rice stock")
    assert calls == [("slow down", KIRANA_OWNER)]
