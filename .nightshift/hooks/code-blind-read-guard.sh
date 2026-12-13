#!/bin/sh
# SPEC293 role-only PreToolUse boundary. Missing tools/context always deny.
# The controller binds this exact script + policy only to first_time_user;
# global harness settings are never edited. Native OS agent tools are unsupported.
deny() {
  printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"first_user_guard_unavailable"}}'
  exit 2
}
[ "$#" -eq 1 ] || deny
command -v python3 >/dev/null 2>&1 || deny
kit=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P) || deny
[ -f "$kit/first_time_user.py" ] || deny
# Claude-style hooks reserve exit2 for denial. Map every helper/import/runtime
# failure to that blocking status; never propagate a nonblocking generic exit1.
decision=$(python3 "$kit/first_time_user.py" guard --policy "$1" 2>/dev/null) || deny
[ -n "$decision" ] || deny
# Even a broken helper which exits0 with garbage must not reopen the host's
# ordinary permission flow. This constant parser executes no supplied code.
decision=$(python3 -c '
import json, sys
def pairs(items):
    result = {}
    for key, value in items:
        if key in result: raise ValueError("duplicate")
        result[key] = value
    return result
value = json.loads(sys.argv[1], object_pairs_hook=pairs)
if type(value) is not dict or set(value) != {"hookSpecificOutput"}: raise ValueError("shape")
row = value["hookSpecificOutput"]
if type(row) is not dict or set(row) != {"hookEventName", "permissionDecision", "permissionDecisionReason"}: raise ValueError("shape")
if row["hookEventName"] != "PreToolUse" or row["permissionDecision"] != "allow" or type(row["permissionDecisionReason"]) is not str or not row["permissionDecisionReason"]: raise ValueError("decision")
print(json.dumps(value))
' "$decision" 2>/dev/null) || deny
printf '%s\n' "$decision"
