"""Offline: .env.example, the README table and the code agree on which env vars exist."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {"venv", "env", "__pycache__"}
RUNNER_VARS = {"GITHUB_SHA", "GITHUB_STEP_SUMMARY"}  # set by GitHub Actions, not by .env

# Matches os.getenv, os.environ[...] and os.environ.get called with a quoted name.
CODE_VAR = re.compile(r"""os\.(?:getenv\(|environ\[|environ\.get\()\s*["'](\w+)["']""")
COMPOSE_VAR = re.compile(r"\$\{(\w+)")
README_ROW = re.compile(r"^\| `([A-Z][A-Z0-9_]*)` \|", re.MULTILINE)  # env var rows, not other tables


def _example_keys() -> set[str]:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    return {line.split("=", 1)[0].strip() for line in lines if "=" in line and not line.lstrip().startswith("#")}


def _code_vars() -> set[str]:
    found = set()
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).parts
        if any(p in SKIP_DIRS or p.startswith(".") for p in rel):
            continue
        found |= set(CODE_VAR.findall(path.read_text(encoding="utf-8")))
    return found


def test_every_var_the_code_reads_is_in_env_example():
    missing = _code_vars() - _example_keys() - RUNNER_VARS
    assert not missing, f"add these to .env.example and the README table: {sorted(missing)}"


def test_every_compose_var_is_in_env_example():
    compose = (ROOT / "docker-compose.example.yml").read_text(encoding="utf-8")
    assert set(COMPOSE_VAR.findall(compose)) <= _example_keys()


def test_readme_table_matches_env_example():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Environment variables", 1)[1].split("\n#", 1)[0]  # other tables don't count
    assert set(README_ROW.findall(section)) == _example_keys()
