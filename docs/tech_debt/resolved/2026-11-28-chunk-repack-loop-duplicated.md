# The "repack until the (k/n) suffix fits" loop is copied in two modules

Severity: nice
Effort: low
<!-- Effort low = one focused change finishable in one run (a few files, existing patterns, no new decision, no operator action); high = anything else (a design choice or decision-log entry, several modules, infra or the container, an external account or an operator step). The filing agent sets both labels, never a human. -->
Status: resolved
Resolved in: 0228bee
Date: 2026-11-28
Source: cf watcher night pass 2026-11-28T17:27Z (code review)
Related files:
- src/enji_guard_radar/digest.py:329
- src/enji_guard_radar/messages.py:297
- src/enji_guard_radar/reminders.py (a third copy, found while fixing)

## Context
`digest.py` and `messages.py` (`_summary_messages`) each carry the same block: pack items, and if there is more than
one chunk, reserve `telegram_length(f" ({count}/{count})")` and repack until the chunk count stops growing. Checked by
hand: the two blocks are line-for-line identical apart from the variable holding the items.

## Why it matters
A fix to the Telegram length rule or the suffix format has to be made twice; the two message kinds can drift apart.

## Next step
Move the loop next to `pack_items` as one function (items, head units, max chars) returning the stable chunks; use it
from both sites; keep the existing digest and summary tests green.
