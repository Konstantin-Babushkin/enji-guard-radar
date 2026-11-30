# CLI `add_parser` functions take `commands: Any`

Severity: nice
Effort: low
<!-- Effort low = one focused change finishable in one run (a few files, existing patterns, no new decision, no operator action); high = anything else (a design choice or decision-log entry, several modules, infra or the container, an external account or an operator step). The filing agent sets both labels, never a human. -->
Status: resolved
Resolved in: ad80284
Date: 2026-11-28
Source: cf watcher night pass 2026-11-28T17:27Z (code review)
Related files:
- src/enji_guard_radar/cli_serve.py:38
- src/enji_guard_radar/cli_config.py:33
- src/enji_guard_radar/cli_probe.py:41
- src/enji_guard_radar/cli_doctor.py:71
- src/enji_guard_radar/cli_auth.py:57 (a fifth copy, found while fixing)

## Context
Each CLI subcommand module registers itself with `def add_parser(commands: Any) -> None`. The argument is the
`argparse` subparsers object; typing it `Any` switches off type checking for every `add_parser`/`add_argument` call
in those functions.

## Why it matters
The coding standard forbids `Any` at module boundaries; a typo in a parser call is not caught by mypy.

## Next step
Type the argument as `argparse._SubParsersAction[argparse.ArgumentParser]` (or a small Protocol with `add_parser`)
in all four modules; `make verify` stays green.
