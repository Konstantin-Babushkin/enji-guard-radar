"""`make e2e` (scripts/e2e.sh), checked statically: no Docker needed to run these."""

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "e2e.sh"


def script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_make_e2e_runs_the_script_and_is_phony() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^\.PHONY:.*\be2e\b", makefile, re.MULTILINE)
    assert re.search(r"^e2e:.*\n\t\./scripts/e2e\.sh$", makefile, re.MULTILINE)
    assert os.access(SCRIPT, os.X_OK)


def test_make_verify_does_not_start_the_stack() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    verify = next(line for line in makefile.splitlines() if line.startswith("verify:"))
    assert "e2e" not in verify


def test_script_uses_both_compose_files_and_a_unique_project() -> None:
    text = script_text()
    assert "-f compose.yaml -f compose.cf.yaml" in text
    assert re.search(r'project="radar-e2e-[^"]*\$\$', text)
    assert '-p "$project"' in text


def test_script_waits_with_a_bounded_timeout_and_always_tears_down() -> None:
    text = script_text()
    assert 'up --wait --wait-timeout "$wait_timeout"' in text
    assert "E2E_WAIT_TIMEOUT:-" in text
    assert "trap teardown EXIT" in text
    assert "down -v --rmi local" in text


def test_script_prints_the_service_logs_on_failure() -> None:
    text = script_text()
    assert re.search(r"fail\(\) \{.*show_stack.*exit 1", text, re.DOTALL)
    assert "logs --no-color radar" in text


def test_script_needs_no_env_file_and_never_prunes() -> None:
    code = "\n".join(
        line for line in script_text().splitlines() if not line.lstrip().startswith("#")
    )
    assert ".env" not in code
    assert "prune" not in code
