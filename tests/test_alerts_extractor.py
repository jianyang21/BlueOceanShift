"""Offline: the alert extractor's checks on the model's answer (the LLM is a stub returning given JSON)."""
import json

import pytest

import workflows.alerts.extractor as ex
from workflows.alerts import process_alert


@pytest.fixture
def llm_says(monkeypatch):
    """llm_says(answer, ...) -> the extractor gets these answers in order; returns the list of prompts sent."""
    def set_answers(*answers):
        calls, queue = [], [json.dumps(a) if isinstance(a, dict) else a for a in answers]
        monkeypatch.setattr(ex, "chat_json", lambda messages, client=None: calls.append(messages) or queue.pop(0))
        return calls
    return set_answers


def threshold(metric="stock", entity="maggi", value=20, domain="inventory", **kw):
    return {"is_alert": True, "domain": domain, "rule": {"alert_type": "threshold", "metric": metric,
                                                         "entity": entity, "operator": "lt", "value": value}, **kw}


def reminder(run_at="2026-11-15T09:00:00+05:30"):
    return {"is_alert": True, "domain": "finance",
            "rule": {"alert_type": "scheduled", "action": "reminder", "subject": "pay rent", "frequency": "once",
                     "run_at": run_at}}


def test_a_good_answer_is_kept(llm_says):
    llm_says(threshold())
    e = ex.extract_alert("alert me when Maggi stock goes below 20")
    assert e.rule.value == 20 and e.clarification is None


def test_weekly_report_without_day_or_time_asks_instead_of_failing(llm_says):
    calls = llm_says({"is_alert": True, "domain": "finance",
                      "rule": {"alert_type": "scheduled", "action": "report", "subject": "sales", "frequency": "weekly"}})
    e = ex.extract_alert("send me the sales report every week")
    assert e.is_alert and e.rule is None and e.domain == "finance"
    assert e.clarification.startswith("When should I send this report?") and "day of the week" in e.clarification
    assert len(calls) == 1  # no repair retry: that's where the model would invent a time


def test_a_made_up_time_is_dropped_and_asked_for(llm_says):
    llm_says(reminder())
    e = ex.extract_alert("remind me to pay the electricity bill")
    assert e.rule is None and e.clarification.startswith("When should I remind you?")


@pytest.mark.parametrize("text", ["remind me tomorrow at 9 am to pay rent", "naalai kaalai rent kattanum nu remind pannu",
                                  "remind me tonight to pay rent", "rent ku 9 manikku remind pannu"])
def test_a_time_the_user_gave_is_kept(llm_says, text):
    llm_says(reminder())
    assert ex.extract_alert(text).rule is not None


def test_a_made_up_threshold_number_is_asked_for(llm_says):
    llm_says(threshold(value=0))
    e = ex.extract_alert("alert me when Maggi stock goes below")
    assert e.rule is None and "At what number" in e.clarification and "maggi stock" in e.clarification


@pytest.mark.parametrize("text, value", [("tell me if sales cross 50,000", 50000), ("sales 10k thaandina sollu", 10000),
                                         ("alert me if balance goes under 1.5 lakh", 150000)])
def test_numbers_written_the_indian_way_count(llm_says, text, value):
    llm_says(threshold(metric="sales", entity=None, value=value, domain="finance"))
    assert ex.extract_alert(text).rule.value == value


def test_a_rule_that_comes_with_a_question_is_not_saved(llm_says):
    llm_says(threshold(clarification="What level should Maggi stock go below?"))
    e = ex.extract_alert("alert me when Maggi stock goes below 20")
    assert e.rule is None and e.clarification == "What level should Maggi stock go below?"


@pytest.mark.parametrize("metric, said, expected", [("price", "finance", "inventory"), ("cost", "general", "inventory"),
                                                    ("balance", "general", "finance"), ("sales", "inventory", "inventory")])
def test_domain_follows_metrics_with_a_fixed_home(llm_says, metric, said, expected):
    llm_says(threshold(metric=metric, entity="oil" if metric != "balance" else None, value=200, domain=said))
    assert ex.extract_alert("oil vilai 200 ku mela pona sollu").domain == expected


def test_a_sales_trend_is_finance(llm_says):
    llm_says({"is_alert": True, "domain": "inventory",
              "rule": {"alert_type": "advisory", "metric": "sales", "pattern": "declining"}})
    assert ex.extract_alert("sales kammi aana ellarukkum sollu").domain == "finance"
    llm_says({"is_alert": True, "domain": "inventory",
              "rule": {"alert_type": "advisory", "metric": "sales", "entity": "maggi", "pattern": "declining"}})
    assert ex.extract_alert("let me know if Maggi sales keep dropping").domain == "inventory"  # one item: kept


def test_a_metric_we_cant_watch_is_asked_about_not_saved(llm_says):
    llm_says(threshold(metric="footfall", entity=None, value=100, domain="general"))
    r = process_alert("tell me if footfall goes above 100", phone="919800000010")
    assert r.status == "needs_clarification" and "footfall" in r.message and r.alert_id is None


def test_broken_json_still_gets_one_repair_retry(llm_says):
    calls = llm_says("not json", threshold())
    assert ex.extract_alert("alert me when Maggi stock goes below 20").rule is not None
    assert len(calls) == 2 and "failed validation" in calls[1][-1]["content"]


def test_numbers_in():
    assert ex.numbers_in("1,00,000 or 5kg or 2.5 lakh") >= {100000.0, 5.0, 250000.0}
    assert ex.numbers_in("goes below") == set()
