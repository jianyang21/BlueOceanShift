"""
Try the inventory workflow from the command line (run from the repo root), acting as a registered number:

    python -m workflows.inventory --as 919003341209 path/to/bill.jpg     # a bill photo / PDF arrives
    python -m workflows.inventory --as 919003341209 "1a 2 poondu"        # reply to its questions
    python -m workflows.inventory --as 919841556677 "STOCK B004 12"      # owner corrects a count
    python -m workflows.inventory --as 919841556677 UNDO

Alerts are printed instead of sent unless --send is given (then they go out on WhatsApp via Vonage).
Numbers: see employees in the shop data (setup_db.py registers them with 91 in front).
"""
import sys
from pathlib import Path

from workflows.inventory import ask, bill_flow, stock_alerts


def main(argv: list[str]) -> None:
    if "--as" not in argv:
        sys.exit(__doc__)
    i = argv.index("--as")
    phone = argv[i + 1]
    del argv[i: i + 2]
    if "--send" in argv:
        argv.remove("--send")
    else:
        stock_alerts.SEND = lambda to, text: print(f"[alert -> +{to}] {text}") or True
    msg = " ".join(argv)
    if Path(msg).suffix.lower() in (".jpg", ".jpeg", ".png", ".pdf", ".webp") and Path(msg).exists():
        print(bill_flow.process_bill(Path(msg), phone))
    else:
        print(bill_flow.handle_message(phone, msg) or ask.answer(phone, msg) or "(not for the inventory workflow - it would go to the orchestrator)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1:])
