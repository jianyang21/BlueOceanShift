"""
Ask a money question from the command line, as a seeded phone number (run from the repo root):

    python -m workflows.finance --as 919800000001 "how much balance do I have?"
    python -m workflows.finance --as 919800000010 "this week vs last week"
"""
import sys

from workflows.finance import handle


def main(argv: list[str]) -> None:
    if "--as" not in argv or argv.index("--as") + 1 >= len(argv):
        sys.exit(__doc__)
    i = argv.index("--as")
    phone = argv[i + 1]
    del argv[i: i + 2]
    sys.stdout.reconfigure(errors="replace")  # a Windows console may not have "₹"
    print(handle(" ".join(argv) or "how much did I collect today?", phone))


if __name__ == "__main__":
    main(sys.argv[1:])
