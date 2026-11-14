"""
The agent: a LangGraph that handles every WhatsApp message, with the workflows as its tools.

    from agent import run
    result = run(phone, "aaj ki sale kitni hai, aur 5000 se kam ho to alert karo")
    result.reply      # both answers, in the message's order (None = send nothing)
    result.category   # "plan: sales_query + create_alert"

One message can ask for several things; they run in parallel. See agent/graph.py for the steps,
agent/planner.py for how a message is split and agent/tools.py for the tools.

    python -m agent --as 919800000001 "how much did I sell today and remind me at 6 pm to order rice"
"""
from agent.graph import ERROR_REPLY, Deps, build_graph, compose_reply, default_deps, run
from agent.state import AgentResult, Task, TaskResult
from agent.tools import HELP_REPLY, TOOLS, Tool

__all__ = ["run", "build_graph", "Deps", "default_deps", "compose_reply", "AgentResult", "Task", "TaskResult",
           "Tool", "TOOLS", "HELP_REPLY", "ERROR_REPLY"]
