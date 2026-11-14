"""Live: the shop extractor on real Sarvam LLM calls."""
import pytest

from workflows.shop.extractor import extract_shop_message

pytestmark = [pytest.mark.llm, pytest.mark.usefixtures("llm_key")]


@pytest.mark.parametrize(
    "text, kind",
    [
        ("how much toor dal is left?", "item_stock"),
        ("sugar evlo irukku?", "item_stock"),
        ("what's running low?", "low_stock"),
        ("enna enna kammiya irukku?", "low_stock"),
        ("List me the inventory details", "overview"),
        ("hamam soap vilai enna?", "price"),
        ("how much did I sell today?", None),
    ],
)
def test_reads_stock_questions(text, kind):
    assert extract_shop_message(text).kind == kind


def test_reads_a_sale_told_in_tanglish():
    m = extract_shop_message("Suganya 5 hamam soap vaangunanga for 150")
    assert m.kind == "record_sale" and m.customer == "Suganya" and m.total == 150
    assert len(m.lines) == 1 and "hamam" in m.lines[0].item.lower() and m.lines[0].qty == 5


def test_sale_on_credit_by_upi():
    assert extract_shop_message("Ravi 2 kg toor dal kadan la vaanginaar 330").payment == "khata"
    assert extract_shop_message("Meena 3 lux soap vaangunanga 129 GPay la").payment == "upi"
