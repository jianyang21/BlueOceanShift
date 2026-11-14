"""Try the agent from a terminal (nothing is sent on WhatsApp):

    python -m agent --as 919800000001 "how much did I sell today and remind me at 6 pm to order rice"
    python -m agent --plan-only "nethu evlo vandhuchu, rice stock evlo irukku?"
"""
import argparse
import sys

from agent import run
from agent.planner import plan


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Run one message through the agent graph.")
    ap.add_argument("text")
    ap.add_argument("--as", dest="phone", default="919800000001", help="sender phone (a seeded user)")
    ap.add_argument("--plan-only", action="store_true", help="only show how the message is split")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if args.plan_only:
        for t in plan(args.text):
            print(f"{t.tool:13} {t.request}")
        return
    result = run(args.phone, args.text)
    print(f"category : {result.category}")
    for t in result.tasks:
        print(f"  task   : {t.tool:13} {t.request}")
    print(f"timing   : {' '.join(f'{k}={v}' for k, v in result.ms.items())}")
    if result.error:
        print(f"error    : {result.error}")
    print(f"reply    :\n{result.reply}")


if __name__ == "__main__":
    main()
