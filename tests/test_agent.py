"""Offline: the agent graph (agent/), with every workflow, the planner LLM and RBAC faked out."""
import json
import threading

import pytest

import agent.tools as tools_mod
from agent import ERROR_REPLY, HELP_REPLY, Deps, Task, TaskResult, Tool, build_graph, compose_reply, run
from agent.graph import PART_ERROR_REPLY
from agent.planner import CATEGORY_TOOLS, PlanError, classify_fallback, parse_plan, plan, system_prompt
from agent.tools import CREATE_ALERT, HELP, RECORD_SALE, SALES_QUERY, STOCK_QUERY, TOOLS
from rbac import Principal
from workflows.alerts import AlertResult

PHONE = "919800000090"
ME = Principal(user_id="u1", phone=PHONE, name="Dev", is_active=True)
SALES = "Sales today: ₹12,340 from 86 payments."
ALERT = "Threshold alert created just for you."


def boom(*args, **kwargs):
    raise RuntimeError("connection to db-host:5432 refused")


def fake_tools(**replies):
    """Tools that answer with a fixed reply (or call the given function) and record what they were asked."""
    asked = []

    def tool(name, reply):
        def run_(request, phone):
            asked.append((name, request))
            return reply(request, phone) if callable(reply) else reply
        return Tool(name, f"{name} tool", run_)

    defaults = {SALES_QUERY: SALES, STOCK_QUERY: "Toor Dal: 42 kg.", RECORD_SALE: "Record it? Reply YES.",
                CREATE_ALERT: ALERT, HELP: HELP_REPLY}
    return {n: tool(n, r) for n, r in {**defaults, **replies}.items()}, asked


def make(plan_=None, principal=ME, **overrides):
    tools, asked = fake_tools(**overrides.pop("replies", {}))
    deps = dict(get_principal=lambda phone: principal, is_stop=lambda text: False,
                stop_latest=lambda phone: "Done - the alert has been removed.",
                team_command=lambda text, p: None, confirm_sale=lambda text, p: None,
                plan=plan_ or (lambda text: [Task(tool=HELP, request=text)]), tools=tools)
    deps.update(overrides)
    graph = build_graph(Deps(**deps))
    return (lambda text: run(PHONE, text, graph=graph)), asked


def tasks(*pairs):
    return lambda text: [Task(tool=t, request=r) for t, r in pairs]


# --------------------------------------------------------------------------- #
# The graph
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tool, expected", [
    (SALES_QUERY, SALES), (STOCK_QUERY, "Toor Dal: 42 kg."), (CREATE_ALERT, ALERT), (HELP, HELP_REPLY)])
def test_one_task_gets_its_tools_reply(tool, expected):
    send, asked = make(tasks((tool, "the message")))
    out = send("the message")
    assert (out.category, out.reply) == (f"plan: {tool}", expected)
    assert asked == [(tool, "the message")]


def test_two_tasks_in_one_message_both_answer_in_order():
    send, asked = make(tasks((SALES_QUERY, "aaj ki sale kitni hai"),
                             (CREATE_ALERT, "sale 5000 se kam ho to alert karo")))
    out = send("aaj ki sale kitni hai aur 5000 se kam ho to alert karo")
    assert out.category == "plan: sales_query + create_alert"
    assert out.reply == f"{SALES}\n\n{ALERT}"
    assert sorted(asked) == [(CREATE_ALERT, "sale 5000 se kam ho to alert karo"),
                             (SALES_QUERY, "aaj ki sale kitni hai")]
    assert {"identify", "commands", "plan", "task0:sales_query", "task1:create_alert"} <= set(out.ms)


def test_tasks_run_in_parallel():
    both_started = threading.Barrier(2, timeout=5)  # each tool waits for the other: deadlocks if run in turn

    def wait(reply):
        return lambda request, phone: (both_started.wait(), reply)[1]

    send, _ = make(tasks((SALES_QUERY, "a"), (STOCK_QUERY, "b")),
                   replies={SALES_QUERY: wait("one"), STOCK_QUERY: wait("two")})
    assert send("a and b").reply == "one\n\ntwo"


def test_one_failing_task_doesnt_stop_the_others():
    send, _ = make(tasks((SALES_QUERY, "sales?"), (CREATE_ALERT, "alert me")), replies={CREATE_ALERT: boom})
    out = send("sales? alert me")
    assert out.reply == SALES + "\n\n" + PART_ERROR_REPLY.format(request="alert me")
    assert "db-host" in out.error and "db-host" not in out.reply


def test_every_task_failing_gets_the_generic_error():
    send, _ = make(tasks((CREATE_ALERT, "alert me when rice is below 10 kg")), replies={CREATE_ALERT: boom})
    out = send("alert me when rice is below 10 kg")
    assert out.reply == ERROR_REPLY and "db-host" in out.error


def test_planning_failure_gets_the_generic_error():
    send, asked = make(boom)
    out = send("hello")
    assert (out.category, out.reply) == ("ERROR: plan", ERROR_REPLY)
    assert asked == []


@pytest.mark.parametrize("principal", [None, Principal(user_id="u1", phone=PHONE, name="Old", is_active=False)])
def test_unregistered_or_inactive_numbers_get_no_reply_and_no_llm(principal):
    send, asked = make(boom, principal=principal)
    out = send("hello")
    assert out.reply is None and out.category.startswith("DENIED") and asked == []


def test_lookup_failure_gets_no_reply():
    send, _ = make(get_principal=boom)
    out = send("hello")
    assert out.reply is None and "db-host" in out.error


def test_stop_skips_the_planner():
    send, _ = make(boom, is_stop=lambda text: text == "STOP")
    out = send("STOP")
    assert (out.category, out.reply) == ("STOP", "Done - the alert has been removed.")


def test_team_command_skips_the_planner():
    send, _ = make(boom, team_command=lambda text, p: "Done, you're now using B2.")
    assert (send("2").category, send("2").reply) == ("Team", "Done, you're now using B2.")


def test_sale_confirmation_skips_the_planner():
    send, _ = make(boom, confirm_sale=lambda text, p: "Saved: 5 Hamam soap to Suganya.")
    out = send("YES")
    assert (out.category, out.reply) == ("Shop", "Saved: 5 Hamam soap to Suganya.")


@pytest.mark.parametrize("text", ["report", "Report", "dashboard", "my report please", "weekly report?"])
def test_report_goes_straight_to_the_stock_tool(text):
    send, asked = make(boom, replies={STOCK_QUERY: "This week: Rs 42k sales.\nhttps://x/d/tok"})
    out = send(text)
    assert (out.category, out.reply) == ("Report", "This week: Rs 42k sales.\nhttps://x/d/tok")
    assert asked == [(STOCK_QUERY, text)]


@pytest.mark.parametrize("text", ["send me a report every sunday", "alert me with a report", "reports of rice"])
def test_report_inside_a_longer_message_is_planned(text):
    send, asked = make(replies={HELP: HELP_REPLY})
    assert send(text).category != "Report"


def test_command_step_failure_gets_the_generic_error():
    send, _ = make(team_command=boom)
    out = send("add Ravi")
    assert out.reply == ERROR_REPLY and "db-host" in out.error


# --------------------------------------------------------------------------- #
# compose_reply
# --------------------------------------------------------------------------- #
def test_help_text_only_when_nothing_else_answered():
    got = [TaskResult(0, HELP, "hi", reply=HELP_REPLY), TaskResult(1, SALES_QUERY, "sales?", reply=SALES)]
    assert compose_reply(got) == (SALES, None)
    assert compose_reply([TaskResult(0, HELP, "hi", reply=HELP_REPLY)]) == (HELP_REPLY, None)


def test_tools_with_nothing_to_say_get_help():
    assert compose_reply([TaskResult(0, CREATE_ALERT, "hello", reply=None)]) == (HELP_REPLY, None)


def test_replies_keep_the_message_order_and_say_repeats_once():
    got = [TaskResult(1, STOCK_QUERY, "b", reply="two"), TaskResult(0, SALES_QUERY, "a", reply="one"),
           TaskResult(2, SALES_QUERY, "c", reply="one")]
    assert compose_reply(got) == ("one\n\ntwo", None)


# --------------------------------------------------------------------------- #
# Planner
# --------------------------------------------------------------------------- #
NAMES = set(TOOLS)


def raw(*pairs):
    return json.dumps({"tasks": [{"tool": t, "request": r} for t, r in pairs]})


def test_plan_is_parsed():
    text = "how much did I sell today and remind me at 6 pm to order rice"
    got = parse_plan(raw((SALES_QUERY, "how much did I sell today"), (CREATE_ALERT, "remind me at 6 pm to order rice")),
                     text, NAMES)
    assert got == [Task(tool=SALES_QUERY, request="how much did I sell today"),
                   Task(tool=CREATE_ALERT, request="remind me at 6 pm to order rice")]


def test_unknown_tool_becomes_help_and_duplicates_and_blanks_go():
    got = parse_plan(raw(("weather", "hi"), (HELP, "hi"), (SALES_QUERY, "  ")), "hi", NAMES)
    assert got == [Task(tool=HELP, request="hi")]


def test_invented_number_gets_the_whole_message():
    text = "remind me at six to call the supplier"
    got = parse_plan(raw((CREATE_ALERT, "remind me at 6 to call the supplier")), text, NAMES)
    assert got == [Task(tool=CREATE_ALERT, request=text)]


def test_numbers_with_commas_count_as_written():
    text = "alert me if sales go below 5,000"
    assert parse_plan(raw((CREATE_ALERT, "alert me if sales go below 5000")), text, NAMES)[0].request != text


def test_too_many_tasks_are_capped():
    got = parse_plan(raw(*[(HELP, f"part {c}") for c in "abcdef"]), "part a b c d e f", NAMES)
    assert len(got) == 4


@pytest.mark.parametrize("answer", ["not json", "{}", '{"tasks": []}', '{"tasks": [{"tool": "help"}]}'])
def test_unusable_plans_are_errors(answer):
    with pytest.raises(PlanError):
        parse_plan(answer, "hi", NAMES)


def test_plan_falls_back_to_the_classifier():
    fallback_tasks = [Task(tool=SALES_QUERY, request="sales?")]
    assert plan("sales?", chat=boom, fallback=lambda text: fallback_tasks) == fallback_tasks
    assert plan("sales?", chat=lambda m: "nonsense", fallback=lambda text: fallback_tasks) == fallback_tasks


def test_plan_sends_the_tools_to_the_llm():
    seen = []
    plan("sales?", chat=lambda messages: seen.append(messages) or raw((SALES_QUERY, "sales?")))
    assert seen[0][0]["content"] == system_prompt() and seen[0][1] == {"role": "user", "content": "sales?"}
    assert all(name in system_prompt() for name in TOOLS)


@pytest.mark.parametrize("category, tool", [*CATEGORY_TOOLS.items(), ("Fallback", HELP), ("Something-new", HELP)])
def test_classifier_fallback_maps_categories(category, tool):
    assert classify_fallback("how are things", classify=lambda text: category) == [Task(tool=tool, request="how are things")]


def test_classifier_fallback_spots_a_reported_sale():
    got = classify_fallback("Suganya bought 5 hamam soap for 150", classify=boom)
    assert got == [Task(tool=RECORD_SALE, request="Suganya bought 5 hamam soap for 150")]


# --------------------------------------------------------------------------- #
# Tools (the workflows themselves are faked)
# --------------------------------------------------------------------------- #
def test_alert_tool(monkeypatch):
    import workflows.alerts as alerts
    monkeypatch.setattr(alerts, "process_alert", lambda text, phone: AlertResult("created", ALERT))
    assert TOOLS[CREATE_ALERT].run("alert me", PHONE) == ALERT
    monkeypatch.setattr(alerts, "process_alert", lambda text, phone: AlertResult("not_alert", "Not an alert."))
    assert TOOLS[CREATE_ALERT].run("hello", PHONE) is None
    monkeypatch.setattr(alerts, "process_alert", lambda text, phone: AlertResult("needs_clarification", ""))
    assert TOOLS[CREATE_ALERT].run("alert me", PHONE) is None


def test_stock_tool_uses_the_teammates_handle_when_it_exists(monkeypatch):
    import workflows.inventory as inventory
    import workflows.shop as shop
    monkeypatch.setattr(inventory, "handle", lambda text, phone: "Sugar: 8 kg left.", raising=False)
    assert TOOLS[STOCK_QUERY].run("sugar stock?", PHONE) == "Sugar: 8 kg left."
    monkeypatch.delattr(inventory, "handle")
    monkeypatch.setattr(shop, "handle", lambda text, phone: "Toor Dal: 42 kg.")
    assert TOOLS[STOCK_QUERY].run("dal stock?", PHONE) == "Toor Dal: 42 kg."


def test_help_tool_tries_money_and_stock_questions_first(monkeypatch):
    import workflows.finance.handler as finance
    import workflows.shop as shop
    monkeypatch.setattr(shop, "answer_if_shop_question", lambda text, phone: None)
    monkeypatch.setattr(finance, "answer_if_money_question", lambda text, phone: "Top customers: Selvi")
    assert TOOLS[HELP].run("Who are my top customers?", PHONE) == "Top customers: Selvi"
    monkeypatch.setattr(finance, "answer_if_money_question", lambda text, phone: None)
    assert TOOLS[HELP].run("hi", PHONE) == HELP_REPLY
    monkeypatch.setattr(finance, "answer_if_money_question", boom)
    assert TOOLS[HELP].run("hi", PHONE) == HELP_REPLY


def test_every_tool_is_described():
    assert set(TOOLS) == {SALES_QUERY, STOCK_QUERY, RECORD_SALE, CREATE_ALERT, HELP}
    assert all(t.description and t.name == name for name, t in TOOLS.items())
    assert tools_mod.HELP_REPLY == HELP_REPLY
