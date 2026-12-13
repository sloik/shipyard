#!/bin/sh
# SPEC255: stdin hook payload is consumed privately, never echoed or retained.
kit_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd) || {
  echo 'WARNING: harness session capture unavailable' >&2
  exit 0
}
if ! command -v python3 >/dev/null 2>&1; then
  echo 'WARNING: harness session capture unavailable' >&2
  exit 0
fi
capture_message=$(python3 "$kit_dir/harness_sessions.py" hook "$@" 2>&1)
capture_exit=$?
if [ "$capture_exit" -ne 0 ] || [ -n "$capture_message" ]; then
  echo 'WARNING: harness session capture unavailable' >&2
fi
exit 0
