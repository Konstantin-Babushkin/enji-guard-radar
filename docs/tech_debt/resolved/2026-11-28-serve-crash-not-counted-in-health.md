# A poll that raises is logged by `serve` but never counted as a failure

Severity: must
Effort: low
<!-- Effort low = one focused change finishable in one run (a few files, existing patterns, no new decision, no operator action); high = anything else (a design choice or decision-log entry, several modules, infra or the container, an external account or an operator step). The filing agent sets both labels, never a human. -->
Status: resolved
Resolved in: T-0225 (the squash commit of this change; its sha is not known before it is made)
Date: 2026-11-28
Source: cf watcher night pass 2026-11-28T17:27Z (code review)
Related files:
- src/enji_guard_radar/cli_serve.py:153
- src/enji_guard_radar/health.py:104
- src/enji_guard_radar/pipeline.py:313

## Context
The serve loop catches any exception from `poll()`, logs `serve: run crashed; the loop continues` and sets exit 2
(`cli_serve.py:153-156`). Poll health (`consecutive_failures`, `health.py:104`) is only advanced inside the
pipeline for failures it handles (`pipeline.py:313`); an exception that escapes the pipeline leaves the health record
untouched, and the ready file is simply not touched. Nothing else counts crashes.

## Why it matters
A bug that makes every poll raise turns the service into a loop that logs a traceback each slot and never reaches the
failure alerting that health drives: the radar goes silent while looking alive.

## Next step
Count a crashed run as a failed poll (advance the same health record, or a crash counter on durable state) so the
existing failure alert fires after the same threshold; add a serve-loop test where `poll` raises on every slot.
