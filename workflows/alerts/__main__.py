"""
Try the alerts workflow from the command line (run from the repo root):

    python -m workflows.alerts "tell me when Maggi stock goes below 20"
        -> LLM extraction only, prints the JSON

    python -m workflows.alerts --as 919800000011 "alert my team when Maggi goes below 20"
        -> extraction + RBAC gate + save, acting as that seeded phone number
"""
import sys

from workflows.alerts.extractor import extract_alert, process_alert


def main(argv: list[str]) -> None:
    phone = None
    if "--as" in argv:
        i = argv.index("--as")
        phone = argv[i + 1]
        del argv[i : i + 2]
    msg = " ".join(argv) or "tell me when Maggi stock goes below 20"

    if not phone:
        print(extract_alert(msg).model_dump_json(indent=2))
        return

    r = process_alert(msg, phone=phone)
    print(f"[{r.status}] {r.message}")
    if r.decision and r.decision.allowed:
        d = r.decision
        print(f"  role={d.role.value} scope={d.scope.value} domain={d.domain.value}")
    if r.extraction and r.extraction.rule:
        print("  rule:", r.extraction.rule.model_dump_json())


if __name__ == "__main__":
    main(sys.argv[1:])
