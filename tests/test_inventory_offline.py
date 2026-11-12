"""Inventory workflow: pure logic, no database (Tamil -> Tanglish names, reading the merchant's answers)."""
import pytest

from workflows.inventory.bill_flow import STOCK_RE, apply_answers, parse_picks
from workflows.inventory.translit import tanglish


@pytest.mark.parametrize("tamil, typed", [("பூண்டு", "poondu"), ("முட்டை", "muttai"), ("தேங்காய்", "thengaai")])
def test_tamil_names_as_typed_in_english_letters(tamil, typed):
    assert tanglish(tamil) == typed


QS = [
    {"type": "item", "line": 2, "name": "Blue", "options": [("R007", "Aavin Blue"), ("R008", "Aavin Green"),
                                                            ("__remove__", "remove")], "default": 0},
    {"type": "total", "options": [(410.0, "Rs.410"), (400.0, "Rs.400 (as written)")], "default": 1},
]


def test_letters_pick_options():
    assert parse_picks("1b 2a", QS, "M002") == {1: 1, 2: 0}


def test_missing_answers_take_the_starred_default():
    ov = apply_answers(QS, {}, {})
    assert ov["items"] == {"Blue": "R007"} and ov["total"] == 400.0
    assert ov["_answered"] == ["Blue"] and ov["_corrected"] == []


def test_changed_answer_counts_as_a_correction():
    ov = apply_answers(QS, {1: 1}, {})
    assert ov["items"] == {"Blue": "R008"} and ov["_corrected"] == ["Blue"]


def test_remove_line():
    assert apply_answers(QS, {1: 2}, {})["removed"] == [2]


def test_letter_out_of_range_is_refused():
    assert "no option" in apply_answers(QS, {2: 5}, {})


@pytest.mark.parametrize("text, item, qty", [("stock b004 12", "b004", "12"), ("stock poondu 2.5 kg", "poondu", "2.5")])
def test_stock_command(text, item, qty):
    m = STOCK_RE.fullmatch(text)
    assert m and m.group(1) == item and m.group(2) == qty
