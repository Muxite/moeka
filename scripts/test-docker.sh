#!/usr/bin/env bash
# Build the moeka test image and run the test suite inside Docker.
# Env: MOEKA_TEST_IMAGE (image tag, default moeka-test), MOEKA_TEST_TIMEOUT (seconds, default 3000).
# Extra args replace the default command, e.g.:
#   scripts/test-docker.sh pytest tests/agent/test_vec_store.py -v
# --fast runs the whole suite in parallel (-n auto, like CI) and leaves out tests marked slow;
# tests/cli/test_commands.py runs afterwards on its own because terminal width changes its output.
#   scripts/test-docker.sh --fast
# A full run (no arguments, or --fast) also enforces the skip budget in tests/skip_budget.txt.
#   scripts/test-docker.sh ruff check nanobot --select F
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
MODE=""
if [ "${1:-}" = "--fast" ]; then
  MODE="fast"
  shift
fi
IMAGE="${MOEKA_TEST_IMAGE:-moeka-test}"
# Skip budget: the first number in tests/skip_budget.txt (comments start with #).
BUDGET_ARGS=()
if [ "$#" -eq 0 ] && [ -f tests/skip_budget.txt ]; then
  BUDGET="$(grep -Eo '^[0-9]+' tests/skip_budget.txt | head -1 || true)"
  [ -n "$BUDGET" ] && BUDGET_ARGS=(-e "MOEKA_SKIP_BUDGET=$BUDGET")
fi
if [ "$MODE" = "fast" ] && [ "$#" -eq 0 ]; then
  set -- bash -c 'pytest -n auto --dist loadfile -m "not slow" --ignore=tests/cli/test_commands.py tests/ nanobot/channels/; a=$?; pytest tests/cli/test_commands.py; b=$?; [ $a -eq 0 ] && [ $b -eq 0 ]'
fi
# Wall-clock cap for the whole run (seconds); per-test caps live in pyproject.toml.
LIMIT="${MOEKA_TEST_TIMEOUT:-3000}"
NAME="moeka-test-$$"
docker build -f Dockerfile.test -t "$IMAGE" .
# --add-host: this sandbox has no outbound DNS/network egress at all, but a
# handful of tests (SSRF-guard behavior in nanobot/channels/dingtalk/tests/
# test_dingtalk_channel.py and tests/tools/test_tool_validation.py) only need
# example.com/example.org to *resolve* -- validate_url_target()'s DNS check,
# not an actual network round-trip; every real HTTP call in those tests goes
# through a fake in-test HTTP client. Baking a fixed hosts(5) entry into
# Dockerfile.test itself does not work: Docker regenerates each container's
# /etc/hosts at `docker run` time regardless of what a build-time RUN wrote
# there. --add-host is the mechanism Docker actually supports for this, so
# it lives here instead. The addresses are TEST-NET-3 (RFC 5737, permanently
# reserved for documentation/testing, never routable) -- not in
# nanobot/security/network.py's _BLOCKED_NETWORKS list, so the SSRF guard
# correctly treats them as ordinary public addresses, exactly like a real
# public hostname would resolve.
# Not `exec`: on a wall-clock timeout the named container is killed explicitly,
# since killing the docker client alone would leave the tests running.
trap 'docker kill "$NAME" >/dev/null 2>&1 || true' INT TERM
set +e
timeout --signal=TERM "$LIMIT" docker run --rm -t --name "$NAME" \
  --add-host example.com:203.0.113.10 \
  --add-host example.org:203.0.113.11 \
  "${BUDGET_ARGS[@]}" \
  "$IMAGE" "$@"
status=$?
if [ "$status" -eq 124 ]; then
  echo "test-docker.sh: timed out after ${LIMIT}s; killing $NAME" >&2
  docker kill "$NAME" >/dev/null 2>&1 || true
fi
exit "$status"
