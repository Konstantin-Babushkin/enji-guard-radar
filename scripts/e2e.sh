#!/usr/bin/env bash
# End-to-end check of the offline Compose stack (compose.yaml + compose.cf.yaml, service `radar`).
# Starts it under a unique project name, asserts what the offline run printed, always tears down.
# Needs Docker Compose v2.24+ and the Docker socket; no network at run time, no secret, no .env.
# Tunable from the environment: E2E_WAIT_TIMEOUT (seconds `up --wait` may take, default 300).
set -u -o pipefail

cd "$(dirname "$0")/.."

wait_timeout="${E2E_WAIT_TIMEOUT:-300}"
project="radar-e2e-$(date +%s)-$$"
compose=(docker compose -f compose.yaml -f compose.cf.yaml -p "$project")

# Exact lines of the dry-run report for fixtures/guard + config/radar.example.yaml.
# Nothing here depends on the clock: dates and ages are not asserted.
expected_lines=(
  "nothing is sent and no state is written."
  "Project D (Guard unreachable): Guard data unavailable (list_repositories failed: simulated Guard outage)"
  "summary: 5 evaluated, 4 stale, 1 never ran, 1 not checked, 0 message(s) would be sent, 6 baselined"
  "poll cost: 25 calls (get_audit_report 11, list_audit_runs 6, list_projects 1, list_repositories 7), 9 failed"
  "serve: ready file written path=/tmp/radar-ready"
  "serve: run finish exit=0"
)

teardown() {
  echo "e2e: tearing down project $project" >&2
  "${compose[@]}" down -v --rmi local >&2 || echo "e2e: teardown failed for project $project" >&2
}

show_stack() {
  echo "e2e: ---- compose ps ----" >&2
  "${compose[@]}" ps -a >&2
  echo "e2e: ---- radar logs ----" >&2
  "${compose[@]}" logs --no-color radar >&2
}

fail() {
  echo "e2e: FAIL: $1" >&2
  show_stack
  exit 1
}

# Signals end the script, and the EXIT trap then tears down, so a Ctrl-C leaves nothing running.
trap teardown EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "e2e: project $project, wait timeout ${wait_timeout}s" >&2
"${compose[@]}" up --wait --wait-timeout "$wait_timeout" >&2 \
  || fail "stack did not become healthy within ${wait_timeout}s"

logs="$("${compose[@]}" logs --no-color --no-log-prefix radar)" || fail "cannot read radar logs"
for line in "${expected_lines[@]}"; do
  grep -qF -- "$line" <<<"$logs" || fail "radar output lacks expected line: $line"
done
grep -qE '^DRY RUN at ' <<<"$logs" || fail "radar output lacks the DRY RUN header"

echo "e2e: OK, offline run polled the fixtures and printed the dry-run report" >&2
