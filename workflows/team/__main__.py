"""
Try team commands from the command line, as a seeded phone number (run from the repo root):

    python -m workflows.team --as 919800000010 "add Ravi K 919800000201 to Warehouse as staff"
    python -m workflows.team --as 919800000010 YES
    python -m workflows.team --as 919800000010 "list my team"
    python -m workflows.team --as 919800000020 "switch to megamart"

Welcome messages are printed here instead of being sent on WhatsApp.
"""
import sys

from rbac import get_principal
from workflows.team import handle_command


def main(argv: list[str]) -> None:
    if "--as" not in argv or argv.index("--as") + 1 >= len(argv):
        sys.exit(__doc__)
    i = argv.index("--as")
    phone = argv[i + 1]
    del argv[i: i + 2]
    principal = get_principal(phone)
    if principal is None:
        sys.exit(f"{phone} isn't registered (run python -m db.seed)")

    def show(to: str, text: str) -> bool:
        print(f"  [WhatsApp to +{to}] {text}")
        return True

    reply = handle_command(" ".join(argv), principal, send=show)
    print(reply if reply is not None else "(not a team command: the classifier would handle this message)")


if __name__ == "__main__":
    main(sys.argv[1:])
