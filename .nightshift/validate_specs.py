#!/usr/bin/env python3
"""
Nightshift Spec Frontmatter Validator

Validates that spec .md files in a Nightshift specs/ directory have well-formed
frontmatter and use only canonical lifecycle status values.

Exit codes:
  0 — All validated files pass
  1 — One or more files have validation errors

Usage:
  python3 validate_specs.py <file_or_directory> [--format json|text]
"""

import argparse
import functools
import hashlib
import json
import math
import re
from verify_cli import ReceiptSourceContext
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from dependency_registry import DependencyRegistryResolver, parse_requires_specs, reference_findings
import spec_id as spec_id_grammar
from deployment_tiers import deployment_block_findings, resolve_deployment_policy
from lifecycle import migrate_legacy_planning, validate_blocked
import lifecycle
import spec_artifacts
import spec_frontmatter

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

import artifact_reachability
import release_handoff

try:
    from experiment_protocol import ExperimentProtocolError, load_descriptor
except ImportError:  # portable older project kit
    ExperimentProtocolError = ValueError
    load_descriptor = None

try:
    from spec_frontmatter import VALID_SPEC_STATUSES
    from spec_frontmatter import (
        NFR_FAMILY_STATUSES,
        FrontmatterError,
        parse_spec_file,
        status_error_for_spec,
        check_column_override as _check_column_override,
        is_nfr_family,
        nfr_is_bound_or_waived,
        nfr_match_reasons,
        PROMOTION_GAP_KINDS,
        promotion_gap_summary,
    )
except ImportError:
    # Fallback when run outside the canonical package (e.g. from a project's
    # .nightshift/ copy without spec_frontmatter.py on the path).
    VALID_SPEC_STATUSES = frozenset({
        "draft", "planned", "ready", "in_progress", "blocked", "done", "superseded", "closed",
        "active", "retired",   # type: nfr specs only
    })
    NFR_FAMILY_STATUSES = frozenset({"active", "retired"})
    _VALID_COLUMN_STATES_FB = frozenset({"expanded", "collapsed", "hidden"})

    class FrontmatterError(ValueError):
        pass

    def parse_spec_file(path):
        raise ImportError("spec_frontmatter not available")

    def _is_nfr_family(frontmatter):
        spec_id = frontmatter.get("id") if isinstance(frontmatter, dict) else None
        spec_type = frontmatter.get("type") if isinstance(frontmatter, dict) else None
        return (isinstance(spec_id, str) and spec_id.startswith("NFR-")) or spec_type == "nfr"

    is_nfr_family = _is_nfr_family

    def nfr_match_reasons(spec, nfr):
        return []

    def nfr_is_bound_or_waived(spec, nfr):
        return True

    PROMOTION_GAP_KINDS = frozenset({
        "awaiting_upstream_spec", "awaiting_authorization",
        "awaiting_external_precondition", "incomplete_content", "awaiting_decision",
    })

    def promotion_gap_summary(frontmatters):
        return {"denominator": 0, "by_kind": {}}

    def status_error_for_spec(frontmatter, status):
        if _is_nfr_family(frontmatter) and status not in NFR_FAMILY_STATUSES:
            return (
                "NFR-family specs (id starts with NFR- or type is nfr) must use "
                f"status active or retired; got {status}"
            )
        if status not in VALID_SPEC_STATUSES:
            valid_sorted = sorted(VALID_SPEC_STATUSES)
            return f"invalid status {status!r} — valid values: {', '.join(valid_sorted)}"
        return None

    def _check_column_override(override):
        """Fallback when spec_frontmatter is unavailable."""
        problems = []
        if not isinstance(override, dict):
            problems.append("board_column_defaults must be a mapping")
            return problems
        raw_states = override.get("default_state")
        if raw_states is not None:
            if not isinstance(raw_states, dict):
                problems.append("board_column_defaults.default_state must be a mapping")
            else:
                for col_id, state in raw_states.items():
                    if col_id not in VALID_SPEC_STATUSES:
                        problems.append(
                            f"board_column_defaults.default_state has unknown status {col_id!r}"
                        )
                    elif state not in _VALID_COLUMN_STATES_FB:
                        problems.append(
                            f"board_column_defaults.default_state[{col_id!r}] has invalid"
                            f" value {state!r} — must be one of: expanded, collapsed, hidden"
                        )
        raw_order = override.get("order")
        if raw_order is not None:
            if not isinstance(raw_order, list):
                problems.append("board_column_defaults.order must be a list")
            elif set(raw_order) != set(VALID_SPEC_STATUSES) or len(raw_order) != len(VALID_SPEC_STATUSES):
                missing = sorted(set(VALID_SPEC_STATUSES) - set(raw_order))
                extra = sorted(set(raw_order) - set(VALID_SPEC_STATUSES))
                problems.append(
                    f"board_column_defaults.order must be a full permutation"
                    f" (missing={missing}, extra={extra})"
                )
        return problems


_NFRS_REQUIRED_TYPES = frozenset({"feature", "bugfix", "refactor"})
_HISTORICAL_CHECKBOX_DISPOSITIONS = "historical-checkbox-status-dispositions.json"
_ALLOWED_HISTORICAL_CHECKBOX_DISPOSITIONS = frozenset({
    "intentional_historical_record",
    "unresolved_evidence_gap",
})


_SCOPE_ANCHOR_RE = re.compile(r"\{\{[^}]*\}\}")


def _validate_scope_glob_list(key: str, value: object) -> list[str]:
    """Shared glob-list checks for scope.write/deny/read (SPEC-300-001 R6)."""
    if value is None:
        return []
    if not isinstance(value, list):
        return [f"scope.{key} must be a list of strings"]
    errors: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            errors.append(f"scope.{key}[{index}] must be a string")
            continue
        if item.startswith("/") or item.startswith("~"):
            errors.append(f"scope.{key}[{index}] must not be an absolute path: {item!r}")
        if ".." in Path(item).parts:
            errors.append(f"scope.{key}[{index}] must not contain '..': {item!r}")
        if _SCOPE_ANCHOR_RE.search(item):
            errors.append(f"scope.{key}[{index}] must not use a {{{{...}}}} anchor: {item!r}")
    return errors


def validate_resolved_blocker_fields(fm: dict) -> list[str]:
    """SPEC-355 R2: a spec outside ``status: blocked`` should never carry a
    live top-level blocker field.

    ``unblock_spec.py::finalize()`` relocates these six fields into
    ``unblock_history[-1].resolved_blocker`` on a successful ``blocked ->
    ready`` transition (SPEC-355 R1); this is the mechanical, non-model
    backstop that catches any other path (a hand-edit, a different tool, a
    prior version of this kit before SPEC-355) that left them live instead.

    ``WARNING``, not a hard error (SPEC-244 lesson: a check compared against
    historical state, not the policy in force when it was written, can never
    be satisfied — 37 already-``done`` specs in this repository alone predate
    this fix and would otherwise fail pre-commit the moment anyone touches
    them for an unrelated reason). Every *new* ``blocked -> ready`` transition
    is clean by construction as of SPEC-355; this warning exists to surface
    the pre-existing backlog for a future mechanical repair (``doctor.py
    --fix``), not to block unrelated work on old specs.
    """
    if fm.get("status") == "blocked":
        return []
    from unblock_spec import RESOLVED_BLOCKER_FIELDS

    present = [key for key in RESOLVED_BLOCKER_FIELDS if key in fm]
    if not present:
        return []
    return [
        "WARNING: resolved blocker field(s) still present at status "
        f"{fm.get('status')!r}: {', '.join(present)} "
        "(unblock_spec.py::finalize() should have relocated these into "
        "unblock_history[-1].resolved_blocker on the blocked -> ready "
        "transition — SPEC-355)"
    ]


def validate_scope(fm: dict) -> list[str]:
    """Validate the optional ``scope:`` block (SPEC-300-001 R6).

    ``scope:`` is entirely optional — absent means the project-root default
    (SPEC-300 § Defaults). When present, ``write``/``deny`` must be lists of
    project-root-relative strings with no absolute paths, no ``..``
    components, and no ``{{...}}`` anchors (scope must never reach outside
    the project via a path_vars anchor). ``read`` is either the literal
    string ``unrestricted`` or the same kind of list.
    """
    scope = fm.get("scope")
    if scope is None:
        return []
    if not isinstance(scope, dict):
        return ["scope must be a mapping"]
    errors: list[str] = []
    allowed_keys = {"write", "deny", "read"}
    unknown = sorted(set(scope) - allowed_keys)
    if unknown:
        errors.append("scope has unknown fields: " + ", ".join(unknown))
    errors.extend(_validate_scope_glob_list("write", scope.get("write")))
    errors.extend(_validate_scope_glob_list("deny", scope.get("deny")))
    read = scope.get("read", "unrestricted")
    if read != "unrestricted":
        errors.extend(_validate_scope_glob_list("read", read))
        if not isinstance(read, list):
            errors.append("scope.read must be 'unrestricted' or a list of strings")
    return errors


_SCOPE_AMENDMENTS_HEADING = re.compile(r"^## Scope Amendments\s*$([\s\S]*?)(?=^## |\Z)", re.MULTILINE)
_SCOPE_AMENDMENTS_SEPARATOR = re.compile(r"^\|[\s:|-]*\|?$")


def scope_amendment_cells(content: str) -> list[list[str]]:
    """One raw table parser for BUG304 matching and stricter SPEC312 style."""
    match = _SCOPE_AMENDMENTS_HEADING.search(content)
    if not match:
        return []
    rows = []
    for line in match.group(1).split('\n'):
        stripped = line.strip()
        if not stripped.startswith('|') or _SCOPE_AMENDMENTS_SEPARATOR.match(stripped):
            continue
        cells = [cell.strip() for cell in stripped.strip('|').split('|')]
        if any(cells) and cells[0] != 'Date':
            rows.append(cells)
    return rows


def validate_scope_amendments(content: str, frontmatter: dict | None = None, *, exists=None) -> list[str]:
    """Validate ``## Scope Amendments`` rows (SPEC-300-001 R7).

    Columns: ``Date | Path or glob | Change (old -> new) | Reason |
    Approved by``. Every non-empty row's ``Approved by`` cell must be
    exactly ``human`` or ``human:<name>``; the table may be empty. With the
    spec's frontmatter, report cells matching no declared write entry. Done
    diagnostics are advisory; all other states refuse silent amendment no-ops.

    BUG-NS-KIT-329: with the frontmatter, a path cell that names several
    entries (or is ambiguous) is explained through scope_guard's shared
    classifier, in the same path-invalid refusal class; ``exists`` is the
    literal-file view that keeps one existing punctuated path a single path.
    The explanation grants nothing and replaces no other check.
    """
    match = _SCOPE_AMENDMENTS_HEADING.search(content)
    if not match:
        return []
    from scope_guard import (amendment_path_matches_write, classify_scope_amendment_cell,
                             explain_scope_amendment_cell, normalize_scope_amendment_path)

    errors: list[str] = []
    scope = (frontmatter or {}).get("scope")
    write = scope.get("write", []) if isinstance(scope, dict) else []
    write = write if isinstance(write, list) else []
    prefix = "WARNING: " if (frontmatter or {}).get("status") == "done" else ""
    for number, cells in enumerate(scope_amendment_cells(content), start=1):
        if len(cells) < 5:
            continue  # malformed row shape is not this validator's concern
        kind = classify_scope_amendment_cell(cells[1], write, exists) if frontmatter is not None else None
        if kind in ("multi_entry", "ambiguous"):
            errors.append(f"{prefix}scope_amendment_path_invalid: ## Scope Amendments row {number} Path or glob "
                          f"{cells[1]!r}: {explain_scope_amendment_cell(kind, cells[1])}")
        else:
            try:
                path = normalize_scope_amendment_path(cells[1])
            except ValueError as error:
                errors.append(f"{prefix}scope_amendment_path_invalid: ## Scope Amendments path {cells[1]!r}: {error}")
            else:
                if frontmatter is not None and not amendment_path_matches_write(path, write):
                    errors.append(f"{prefix}scope_amendment_unmatched: ## Scope Amendments path {path!r} matches no scope.write entry")
        approved_by = cells[4]
        if not approved_by:
            continue
        if approved_by != "human" and not re.fullmatch(r"human:.+", approved_by):
            errors.append(
                f"## Scope Amendments row 'Approved by' must be 'human' or 'human:<name>', got {approved_by!r}"
            )
    return errors


def scope_amendment_exists(spec_file: Path, git_root: Path | None = None):
    """BUG-NS-KIT-329: the literal-file view for amendment cell classification.

    Scope paths are project-relative: the project root holds the kit that holds
    ``specs/`` (``<root>/<kit>/specs/<spec>.md``). A staged run validates an index
    snapshot, so its real repository (``git_root``) is the view instead.
    """
    from scope_guard import scope_amendment_path_exists

    if git_root is not None:
        return scope_amendment_path_exists(Path(git_root))
    resolved = Path(spec_file).resolve()
    if resolved.parent.name == "specs" and len(resolved.parents) > 2:
        return scope_amendment_path_exists(resolved.parents[2])
    return None


def ready_ac_baseline(spec_file: Path) -> dict[str, str]:
    """Resolve the actual ready object, including a transition which removed ready."""
    root = Path(subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=spec_file.parent.parent,
                               text=True, capture_output=True, check=True).stdout.strip())
    relative = spec_file.resolve().relative_to(root).as_posix()
    rows = subprocess.run(['git', 'log', '--max-count=1', '--full-history', '-m', '-G', r'^status: ready$', '--format=%H %P', '--', relative],
                          cwd=root, text=True, capture_output=True, check=True).stdout.splitlines()
    if not rows:
        raise ValueError('ready baseline missing')
    identities = rows[0].split()
    def read(revision):
        result = subprocess.run(['git', 'show', f'{revision}:{relative}'], cwd=root, text=True, capture_output=True)
        if result.returncode:
            return None
        block = re.match(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)', result.stdout, re.S)
        if block is None:
            return None
        parsed = yaml.safe_load(block.group(1))
        return result.stdout if isinstance(parsed, dict) and parsed.get('status') == 'ready' else None
    current = read(identities[0])
    if current is not None:
        return {'revision': identities[0], 'text': current}
    parents = [(revision, read(revision)) for revision in identities[1:]]
    ready = [(revision, text) for revision, text in parents if text is not None]
    if len(ready) != 1:
        raise ValueError('ready baseline missing or ambiguous')
    return {'revision': ready[0][0], 'text': ready[0][1]}


def validate_ac_amendments(content: str, spec_file: Path) -> list[str]:
    """Detect changed AC text against the actual last ready object, when available."""
    try:
        baseline = ready_ac_baseline(spec_file)
    except (OSError, subprocess.SubprocessError, ValueError, yaml.YAMLError):
        return []  # Existing validator's history-unavailable policy remains unchanged.
    def acs(text: str) -> dict[str, str]:
        block = re.search(r"^## Acceptance Criteria\s*$([\s\S]*?)(?=^## |\Z)", text, re.MULTILINE)
        items = re.findall(r"^- \[[ x]\]\s*(AC\d+[^\n]*)", block.group(1), re.MULTILINE) if block else []
        return {re.match(r"AC\d+", item).group(0): item for item in items}
    current, previous = acs(content), acs(baseline["text"])
    deleted = sorted(set(previous) - set(current))
    changed = [key for key in sorted(set(previous) & set(current)) if previous[key] != current[key]]
    amendment = re.search(r"^## AC Amendments\s*$([\s\S]*?)(?=^## |\Z)", content, re.MULTILINE)
    table = amendment.group(1) if amendment else ""
    findings = [f"ac_amendment_deleted: {previous[key]}" for key in deleted]
    for key in changed:
        old_text, new_text = previous[key], current[key]
        if old_text not in table or new_text not in table:
            findings.append(f"ac_amendment_undocumented: {new_text}")
    return findings


# BUG-NS-KIT-140 R3/D2(i): only rows dated on or after this day are checked (warning only).
AC_AMENDMENT_UNAPPLIED_SINCE = "2026-10-09"


def validate_ac_amendment_unapplied(content: str) -> list[str]:
    """Warn when an AC Amendments row's new wording never reached its AC line.

    The latest eligible row per AC id is checked: its Change cell's new side (after the
    first ``->`` or arrow character) must appear, whitespace-normalised, in the AC item.
    Rows whose AC cell is not a single ``AC<n>`` id, rows with no arrow or an empty new
    side, and rows dated before the cutoff are skipped.
    """
    def squash(text: str) -> str:
        return " ".join(text.split())

    block = re.search(r"^## Acceptance Criteria\s*$([\s\S]*?)(?=^## |\Z)", content, re.MULTILINE)
    table = re.search(r"^## AC Amendments\s*$([\s\S]*?)(?=^## |\Z)", content, re.MULTILINE)
    if not block or not table:
        return []
    lines: dict[str, str] = {}
    for item in re.split(r"(?m)^(?=- \[[ xX]\])", block.group(1)):
        found = re.match(r"- \[[ xX]\]\s*(AC\d+)\b", item)
        if found:
            lines[found.group(1)] = squash(item)
    latest: dict[str, tuple[str, str]] = {}
    for row in table.group(1).splitlines():
        row = row.strip()
        if not row.startswith("|"):
            continue
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if len(cells) < 3 or not re.fullmatch(r"AC\d+", cells[1]):
            continue
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[0]) or cells[0] < AC_AMENDMENT_UNAPPLIED_SINCE:
            continue
        parts = re.split(r"\s*(?:->|\u2192)\s*", cells[2], maxsplit=1)
        new_side = squash(parts[1]) if len(parts) == 2 else ""
        if new_side:
            latest[cells[1]] = (new_side, cells[0])
    return [
        f"WARNING: ac_amendment_unapplied: {ac} row dated {date} names new wording that its AC line does not carry"
        for ac, (new_side, date) in sorted(latest.items())
        if ac in lines and new_side not in lines[ac]
    ]


def _historical_checkbox_disposition(
    spec_file: Path, findings: list[dict]
) -> str | None:
    """Return a disposition only when project-owned evidence matches exactly.

    The optional inventory records unresolved historical checkbox text rather
    than changing it. Any absent, malformed, stale, partial, or reordered data
    is non-authoritative and leaves the ordinary terminal-state errors intact.
    """
    inventory = spec_file.parent.parent / _HISTORICAL_CHECKBOX_DISPOSITIONS
    try:
        payload = json.loads(inventory.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return None
    entry = entries.get(spec_file.name)
    if not isinstance(entry, dict):
        return None
    disposition = entry.get("disposition")
    if disposition not in _ALLOWED_HISTORICAL_CHECKBOX_DISPOSITIONS:
        return None
    expected = entry.get("findings")
    if not isinstance(expected, list) or expected != findings:
        return None
    return str(disposition)


# SPEC-163: material decision briefs live in the existing QUESTIONS spec.  This
# validator deliberately checks only the mechanical contract; evidence quality
# and recommendation logic are reviewed by an independent role in the skill.
_DECISION_BRIEF_REQUIRED_FIELDS = (
    "Question",
    "Measured facts",
    "Reproduction",
    "Evidence",
    "Options",
    "Consequences",
    "Recommendation",
    "Assumptions",
    "Neighbouring questions",
    "Evidence timestamp",
    "Proposed authority",
)
_DECISION_BRIEF_HEADING = re.compile(r"^##\s+Decision Brief\s*$", re.MULTILINE)
_BRIEF_FIELD = re.compile(r"^\*\*(.+?):\*\*\s*(.+)$", re.MULTILINE)
_EVIDENCE_REFERENCE = re.compile(r"\[[^\]]+\]\(([^)]+)\)|`([^`]+)`")


def validate_decision_briefs(content: str, project_root: Path) -> list[str]:
    """Return mechanical findings for every `## Decision Brief` block.

    The block terminates at the next level-two heading.  A missing block is
    valid: ordinary questions retain the lightweight address-issues flow.
    """
    findings: list[str] = []
    starts = list(_DECISION_BRIEF_HEADING.finditer(content))
    for number, start in enumerate(starts, start=1):
        next_heading = re.search(r"^##\s+", content[start.end():], re.MULTILINE)
        end = start.end() + next_heading.start() if next_heading else len(content)
        block = content[start.end():end]
        fields = {match.group(1).strip(): match.group(2).strip() for match in _BRIEF_FIELD.finditer(block)}
        prefix = f"decision brief {number}"
        for field in _DECISION_BRIEF_REQUIRED_FIELDS:
            if not fields.get(field):
                findings.append(f"{prefix}: missing required field: {field}")

        reproduction = fields.get("Reproduction", "")
        if reproduction and not re.search(r"`[^`]+`|\b(?:python3?|pytest|rg|git|find|ls)\b", reproduction):
            findings.append(f"{prefix}: Reproduction must include a reproducible command or query")

        timestamp = fields.get("Evidence timestamp", "")
        if timestamp:
            try:
                from datetime import datetime
                datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                findings.append(f"{prefix}: Evidence timestamp must be ISO-8601")

        evidence = fields.get("Evidence", "")
        if evidence:
            references = [a or b for a, b in _EVIDENCE_REFERENCE.findall(evidence)]
            if not references:
                findings.append(f"{prefix}: Evidence must include a resolvable artifact reference")
            for reference in references:
                candidate = project_root / reference
                if reference.startswith(("http://", "https://")):
                    continue
                if not candidate.is_file():
                    findings.append(f"{prefix}: unresolvable evidence reference: {reference}")
    return findings


# SPEC-299 R2/R3: a `## Report Action Log` table records, per scanned report,
# what happened to its own `## Open Questions` / `## Blocked Specs` content.
# Mirrors the decision-brief validator's shape (mechanical contract only): a
# closed-vocabulary Action column, checked against a fixed prefix set rather
# than free text. Heading match is deliberately exact-case (`Report Action
# Log`, capitalized) -- that is the canonical form this spec introduces.
# `SPEC-QUESTIONS-005.md`'s pre-existing `## Report action log` (lowercase
# "action log") predates this spec, is its named reference for the *table
# shape* only (not the validated heading spelling), and is explicitly out of
# scope for rewriting (see SPEC-299's Out of Scope). A case-insensitive match
# would retroactively fail every free-prose "Action taken" cell in that file;
# `test_spec_299_report_questions_flow.py::test_spec_questions_005_is_exempt_from_the_new_closed_vocabulary`
# pins this boundary so it cannot regress silently.
_REPORT_ACTION_LOG_HEADING = re.compile(r"^##\s+Report Action Log\s*$", re.MULTILINE)
_REPORT_ACTION_LOG_ALLOWED_PREFIXES = (
    "none_found",
    "consolidated_into ",
    "resolved_in_report",
    "deferred: ",
)
_TABLE_SEPARATOR_ROW = re.compile(r"^\|[\s:|-]+\|$")

# SPEC-317: gates `validate_report_headings` by report filename date so it
# never retroactively flags a report predating the coordinator-authored-
# report contract (LOOP.md Step 14a). Set to SPEC-317's own `created` date;
# a report dated on or before this is silently exempt, which covers every
# report SPEC-QUESTIONS-006 swept (2026-09-04 through 2026-09-07 inclusive),
# including its two 2026-09-07 entries.
_REPORT_HEADINGS_MIN_DATE = "2026-09-07"
_REPORT_FILENAME_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})-nightshift-report")
_REQUIRED_REPORT_HEADINGS = ("## Blocked Specs", "## Open Questions")


# SPEC283 fixed implementation cutover; never today's clock.
_HANDOFF_FIELDS_MIN_DATE = "2026-11-08"
_HANDOFF_FIELDS = ("testing", "risk", "how_to_revert")


def handoff_fields_required(created, *, source_birth=None):
    """Use parent metadata; absent dates use the committed source birth."""
    from datetime import date
    value = created if created is not None else source_birth
    if value is None:
        return False
    if isinstance(value, datetime):
        selected = value.date()
    elif isinstance(value, date):
        selected = value
    elif isinstance(value, str):
        try:
            selected = (datetime.fromisoformat(value.replace('Z', '+00:00')).date()
                        if 'T' in value else date.fromisoformat(value))
        except ValueError as error:
            raise ValueError('handoff created date is invalid') from error
    else:
        raise ValueError('handoff created date is invalid')
    return selected.isoformat() >= _HANDOFF_FIELDS_MIN_DATE


def validate_handoff_field_presence(payload):
    return [f'handoff {name} must be a non-empty string' for name in _HANDOFF_FIELDS
            if not isinstance(payload.get(name), str) or not payload[name].strip()]


def validate_handoff_revert_concreteness(text, recorded_head):
    if not isinstance(recorded_head, str) or not re.fullmatch('[0-9a-f]{40}', recorded_head):
        return ['handoff head must be the recorded full commit SHA']
    if not isinstance(text, str) or not text.strip():
        return ['handoff how_to_revert must be a non-empty string']
    heads = re.findall(r'(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])', text)
    if any(head != recorded_head for head in heads):
        return ['handoff how_to_revert names a head other than the recorded head']
    if text.startswith('irreversible:'):
        return [] if text[len('irreversible:'):].strip() else ['handoff how_to_revert irreversible: needs a reason']
    procedure = r'(?:revert|restore|roll\s*back|rollback|reset|checkout)'
    # A prohibition or an explicit absence is not an undo instruction. Keep
    # ordinary procedures broad; irreversible changes have their explicit route.
    unavailable = (
        rf'\b(?:do\s+not|don[’\']t|never|cannot|can[’\']t|must\s+not|should\s+not)\s+(?:\w+\s+){{0,3}}{procedure}\b',
        rf'\bno\s+{procedure}\b',
        rf'\b{procedure}\b[^.\n;]{{0,100}}\b(?:unavailable|impossible|unsupported|not\s+(?:available|possible|supported|provided|defined))\b',
        rf'\b(?:unable|not\s+able)\s+to\s+{procedure}\b',
    )
    if (recorded_head not in heads or not re.search(rf'\b{procedure}\b', text, re.I)
        or any(re.search(pattern, text, re.I) for pattern in unavailable)):
        return ['handoff how_to_revert must name the recorded head and a revert procedure']
    return []


def validate_handoff_revert_lines(payload, *, created, recorded_head, parent_direction=None, source_birth=None):
    """Worker claims are not parent attribution authority."""
    try:
        required = handoff_fields_required(created, source_birth=source_birth)
    except ValueError as error:
        return [str(error)]
    if not isinstance(payload, dict):
        return ['handoff payload must be an object']
    if not required and not any(name in payload for name in (*_HANDOFF_FIELDS, 'directed_by')):
        return []
    errors = validate_handoff_field_presence(payload)
    errors.extend(validate_handoff_revert_concreteness(payload.get('how_to_revert'), recorded_head))
    if payload.get('head') != recorded_head:
        errors.append('handoff head differs from the recorded head')
    if (not isinstance(parent_direction, dict)
        or parent_direction.get('actor_role') not in {'owner', 'parent'}
        or not isinstance(parent_direction.get('directed_by'), str)
        or not parent_direction['directed_by'].strip()
        or parent_direction.get('directed_by') == parent_direction.get('worker_identity')):
        errors.append('handoff directed_by requires separate parent or owner authority')
    elif payload.get('directed_by') != parent_direction['directed_by']:
        errors.append('handoff directed_by differs from the parent-issued identity')
    return errors


def validate_report_headings(report_path: Path, min_date: str = _REPORT_HEADINGS_MIN_DATE) -> list[str]:
    """Flag a coordinator-authored report (SPEC-317) missing the
    `## Blocked Specs` / `## Open Questions` headings LOOP.md Step 14 (and
    Step 14a, for coordinator-authored reports) require.

    Gated by the report's filename date, not by who wrote it — mechanical
    enforcement has no way to tell a dispatched-worker report from a
    coordinator-authored one, and doesn't need to: both paths owe the same
    three sections as of `min_date`. A report dated on or before `min_date`
    (SPEC-317's own `created` date) predates this mechanical check and is
    never flagged, so it cannot retroactively fail any of
    `SPEC-QUESTIONS-006`'s 10 historical gap reports (or the 3 that already
    carry the headings).
    """
    match = _REPORT_FILENAME_DATE.match(report_path.name)
    if not match or match.group(1) <= min_date:
        return []
    content = report_path.read_text(encoding="utf-8")
    findings = []
    for heading in _REQUIRED_REPORT_HEADINGS:
        if not re.search(rf"^{re.escape(heading)}\s*$", content, re.MULTILINE):
            findings.append(f"missing required heading: {heading!r}")
    return findings


def validate_report_action_log(content: str) -> list[str]:
    """Return mechanical findings for every `## Report Action Log` table
    (SPEC-299). Enumerates every occurrence of the heading, mirroring
    ``validate_decision_briefs``'s multi-block handling.

    Each table's last column is the Action; every data row's Action must be
    exactly ``none_found``/``resolved_in_report`` or start with
    ``consolidated_into ``/``deferred: ``. A missing section is valid — not
    every report or spec carries one.
    """
    findings: list[str] = []
    starts = list(_REPORT_ACTION_LOG_HEADING.finditer(content))
    for block_number, start in enumerate(starts, start=1):
        next_heading = re.search(r"^##\s+", content[start.end():], re.MULTILINE)
        end = start.end() + next_heading.start() if next_heading else len(content)
        block = content[start.end():end]
        table_rows = [
            line.strip() for line in block.splitlines()
            if line.strip().startswith("|") and line.strip().endswith("|")
        ]
        # A well-formed table is header, then a `|---|---|` separator, then
        # data rows. Drop the separator row(s) first, then the header (the
        # first remaining row) — this only discards a real data row if the
        # table omits its header, which is not a shape this spec's format
        # produces.
        non_separator_rows = [row for row in table_rows if not _TABLE_SEPARATOR_ROW.fullmatch(row)]
        data_rows = non_separator_rows[1:] if non_separator_rows else []
        prefix = f"report action log {block_number}" if len(starts) > 1 else "report action log"
        for row_number, row in enumerate(data_rows, start=1):
            cells = [cell.strip() for cell in row.strip("|").split("|")]
            action = cells[-1] if cells else ""
            if not action.startswith(_REPORT_ACTION_LOG_ALLOWED_PREFIXES):
                findings.append(
                    f"{prefix} row {row_number}: unrecognized action value: {action!r}"
                )
    return findings


def validate_reuse_gate(content: str) -> list[str]:
    """Reject unsubstantiated parallel command/store plans (SPEC-163 R12)."""
    plan_match = re.search(r"^##\s+Implementation Plan\s*$([\s\S]*?)(?=^##\s+|\Z)", content, re.MULTILINE)
    if not plan_match:
        return []
    lowered = plan_match.group(1).lower()
    introduces_parallel = bool(
        re.search(r"(?:new|separate|parallel)\s+(?:\w+\s+){0,2}(?:command|ledger|store)", lowered)
    )
    if not introduces_parallel:
        return []
    required = ("measurable gap", "reuse", "acceptance criteria")
    missing = [item for item in required if item not in lowered]
    if missing:
        return [
            "reuse gate: parallel command/store requires measurable gap evidence, "
            "a smaller reuse-based alternative, and an acceptance criterion; missing "
            + ", ".join(missing)
        ]
    return []


# ──────────────────────────────────────────────────────────────────────
# SPEC-071: portable path-variable validation (R9)
# ──────────────────────────────────────────────────────────────────────

# Shared code-span masking + known anchor names. path_vars is a canonical
# protocol file synced alongside this validator; fall back gracefully if a
# project .nightshift/ copy lacks it (then code-span masking is conservative).
try:
    import path_vars as _path_vars
    _ANCHOR_NAMES = set(_path_vars.ANCHOR_NAMES)
    _code_spans = _path_vars.code_spans
except ImportError:  # pragma: no cover - project-copy fallback
    _path_vars = None
    _ANCHOR_NAMES = {"PROJECT_ROOT", "ARGO_HOME", "HOME"}

    def _code_spans(text):  # minimal fence/inline-span detector
        spans = []
        for m in re.finditer(r"```.*?```|~~~.*?~~~", text, re.DOTALL):
            spans.append((m.start(), m.end()))
        for m in re.finditer(r"`[^`\n]+`", text):
            if not any(s <= m.start() < e for s, e in spans):
                spans.append((m.start(), m.end()))
        return spans

# Known lowercase prompt vars (prompt_engine namespace) that may legitimately
# appear as {{lower}} tokens in spec prose without being "unknown".
_KNOWN_PROMPT_VARS = frozenset({
    "spec_content", "spec_id", "spec_title", "project_root", "argo_home",
    "model", "agent", "phase", "version", "created",
})

# Home-style absolute roots that leak host/VM layout (R9c). Anchor-scoped, NOT a
# raw /segment regex — fires only on these known-leak prefixes so the detector
# catches /home/ and VM /sessions/ leaks the old /Users/-only grep missed
# WITHOUT flagging /api/v1/... route docs.
_LEAK_ROOTS = ("/Users/", "/home/", "/sessions/", "/var/folders/", "/private/var/folders/")

# kit_version at/after which prose absolute-path leaks flip from WARN -> ERROR.
# Until every project has synced the migrated kit, prose leaks are a transition
# WARNING (auto-fixable by the one-shot migration); the registry ERROR (R9a) is
# immediate because regen auto-fixes it.
PROSE_ERROR_KIT_VERSION = "2.24.0"


def _read_kit_version(config_path: Path) -> str | None:
    """Read kit_version from a config.yaml file.  Returns None on any failure.

    Canonical config files are YAML streams, with top-level sections separated
    by ``---``.  Merge mapping documents so a version in a later section is
    read just like a single-document project config.  All exceptions are
    silently caught so a missing or malformed config always produces the safe
    default (R3).
    """
    if config_path is None or not config_path.is_file():
        return None
    try:
        raw = config_path.read_text(encoding="utf-8")
        cfg = {}
        for document in yaml.safe_load_all(raw):
            if isinstance(document, dict):
                cfg.update(document)
        val = cfg.get("kit_version")
        return str(val) if val is not None else None
    except Exception:
        return None


def _kit_version_gte(version_str: str | None, threshold: str) -> bool:
    """Return True if version_str >= threshold (both dotted-int semver strings).

    Returns False on any parse failure so the caller degrades to the safe
    default (WARNING).  The comparison is inclusive: ``2.24.0 >= 2.24.0``
    is True (AC2 boundary).
    """
    if version_str is None:
        return False
    try:
        def _to_tuple(s: str):
            return tuple(int(x) for x in s.strip().split("."))
        return _to_tuple(version_str) >= _to_tuple(threshold)
    except Exception:
        return False


def _in_any_span(idx: int, spans: list) -> bool:
    return any(s <= idx < e for s, e in spans)


def _detect_leak_paths(text: str) -> list[str]:
    """R9c: anchor-scoped residual-absolute-path detector.

    Return the leaked path-like strings that start with a known home-style root
    and are NOT inside a code fence/span. Does not flag /api/v1/... route docs
    (those don't start with a _LEAK_ROOTS prefix).
    """
    spans = _code_spans(text)
    found = []
    # Match a leak root followed by path chars (stop at whitespace/quote/paren).
    pat = re.compile(
        r"(?:" + "|".join(re.escape(r) for r in _LEAK_ROOTS) + r")[^\s\"'`)\]]*"
    )
    for m in pat.finditer(text):
        if _in_any_span(m.start(), spans):
            continue
        found.append(m.group(0))
    return found


def _detect_unknown_tokens(text: str) -> list[str]:
    """R9e: {{...}} tokens that are neither a known UPPER path-var, a known
    lowercase prompt var, nor inside a code span. Returns the offending tokens."""
    spans = _code_spans(text)
    bad = []
    for m in re.finditer(r"\{\{\s*([^{}]*?)\s*\}\}", text):
        if _in_any_span(m.start(), spans):
            continue
        name = m.group(1)
        if name in _ANCHOR_NAMES:
            continue
        if name in _KNOWN_PROMPT_VARS:
            continue
        # Also accept a well-formed lower_snake token (prompt namespace) so we
        # don't flag every prompt var; flag only clearly-malformed/unknown ones.
        if re.fullmatch(r"[a-z][a-z0-9_]*", name):
            continue
        bad.append(m.group(0))
    return bad


def _detect_unquoted_yaml_token(fm_text: str) -> list[str]:
    """R9d: reject unquoted {{ }} values in YAML frontmatter (they break YAML
    flow-mapping parsing or are silently misread). Returns offending lines."""
    bad = []
    for line in fm_text.split("\n"):
        # key: {{TOKEN}}...   without surrounding quotes
        m = re.match(r"\s*[\w.-]+:\s*(.+)$", line)
        if not m:
            continue
        value = m.group(1).strip()
        if value.startswith("{{") and not (
            value.startswith('"') or value.startswith("'")
        ):
            bad.append(line.strip())
    return bad


def _detect_traversal(text: str) -> list[str]:
    """R9f: forbid `..` traversal in {{PROJECT_ROOT}}-anchored path tokens.
    Cross-project refs must route by spec name, never `../` arithmetic."""
    spans = _code_spans(text)
    bad = []
    for m in re.finditer(r"\{\{PROJECT_ROOT\}\}/([^\s\"'`)\]]*)", text):
        if _in_any_span(m.start(), spans):
            continue
        rel = m.group(1)
        parts = rel.split("/")
        if ".." in parts:
            bad.append(m.group(0))
    return bad


def _load_directory_frontmatters(specs_dir: Path) -> list[dict]:
    """Load valid frontmatters for cross-spec static checks."""
    loaded = []
    for path in sorted(specs_dir.glob("*.md")):
        if path.name.startswith("_"):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8").split("\n---", 1)[0][3:]) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(parsed, dict) and parsed.get("id"):
            loaded.append(parsed)
    return loaded


# SPEC-270 R1: findings whose message already carries a named
# ``release_handoff`` constant are keyed on that constant's exact string —
# checked first so they never fall through to the shorter ad-hoc markers
# below.  These constants appear as a substring of the rendered message
# (e.g. ``f"{relative}: {ORPHANED_HANDOFF_ARTIFACT_ERROR}"``), never the whole
# message, so matching is substring containment, not equality.
_NAMED_FINDING_FAMILIES: tuple[str, ...] = (
    "state_rationale_required_missing", "state_rationale_malformed",
    "state_rationale_reason_invalid", "state_rationale_reconsider_required",
    "state_rationale_schema", "state_rationale_placeholder_reason",
    "state_rationale_placeholder_reconsider_when", "state_rationale_status_mismatch",
    "state_rationale_unverified_external", "state_rationale_evidence_path_escape",
    "state_rationale_broken_evidence_link", "state_rationale_broken_evidence_anchor",
    "state_rationale_index_malformed", "state_rationale_record_not_indexed",
    "state_rationale_record_wrong_type", "state_rationale_record_wrong_owner",
    "state_rationale_record_path_escape", "state_rationale_record_unreadable",
    "state_rationale_stale_snapshot", "state_rationale_transition_target_mismatch",
    "state_rationale_legacy_missing", "state_rationale_record_required",
    "state_rationale_record_pending", "state_rationale_adoption_regressed",
    "state_rationale_adoption_required", "state_rationale_validation_unavailable",
    release_handoff.MISSING_RELEASE_HANDOFF_DECLARATION_ERROR,
    release_handoff.STRANDED_PENDING_HANDOFF_ERROR,
    release_handoff.ORPHANED_HANDOFF_ARTIFACT_ERROR,
    release_handoff.AMBIGUOUS_HANDOFF_ARTIFACT_ERROR,
    release_handoff.UNTRACKED_HANDOFF_ARTIFACT_ERROR,
    release_handoff.MISSING_STRANDED_DISPOSITION_ERROR,
    release_handoff.INVALID_STRANDED_DISPOSITION_ERROR,
)

# SPEC-270 R1: ad-hoc findings have no named constant in code. Each entry
# pairs a stable, short family key with the fixed marker phrase that
# identifies it in the rendered message — the "fixed, non-parameterized
# portion" the spec requires. Never the raw message: most of these messages
# interpolate a spec ID, file path, line number, or arbitrary prose (e.g. the
# text of an unchecked checkbox), and keying on the raw message would explode
# one conceptual finding into many singleton "families". Ordered; first match
# wins, evaluated only after the named constants above.
_AD_HOC_FINDING_FAMILIES: tuple[tuple[str, str], ...] = (
    # SPEC-NS-KIT-352: superseded_by findings. First, so no shorter marker can shadow them; each
    # message starts with its own code, which no older message contains.
    ("superseded-by-missing", "superseded-by-missing:"),
    ("superseded-by-wrong-status", "superseded-by-wrong-status:"),
    ("superseded-by-unknown-target", "superseded-by-unknown-target:"),
    ("superseded-by-self", "superseded-by-self:"),
    ("superseded-by-duplicate", "superseded-by-duplicate:"),
    ("superseded-by-cycle", "superseded-by-cycle:"),
    ("superseded-by-closed-target", "superseded-by-closed-target:"),
    ("superseded-by-unresolved-project", "superseded-by-unresolved-project:"),
    ("superseded-by-dangling-chain", "superseded-by-dangling-chain:"),
    ("superseded-by-malformed", "superseded-by-malformed:"),
    ("superseded-by-replacement-mismatch", "superseded-by-replacement-mismatch:"),
    ("after-names-superseded", "after-names-superseded:"),
    ("project-spec-rule-invalid", "project-spec-rule-invalid:"),
    ("project-spec-rule-source-changed", "project-spec-rule-source-changed:"),
    ("project-spec-rule", "project-spec-rule:"),
    ('ac-literal-pin-allow-invalid', 'ac-literal-pin-allow-invalid:'),
    ('ac-literal-pin-allowed', 'ac-literal-pin-allowed:'),
    ('ac-literal-pin', 'ac-literal-pin:'),
    ('live-item-format', 'live-item-format:'),
    ('scope-amendment-style', 'scope-amendment-style:'),
    ("unregistered-type", "unregistered type:"),
    ("unknown-dependency", "unknown dependency:"),
    ("spec-metadata-policy", "spec metadata:"),
    ("spec-metadata-config", "spec_metadata policy:"),
    ("done-spec-unchecked-checkbox", "but has an unchecked checkbox in"),
    ("missing-required-field-id", "missing required field: id"),
    ("missing-required-field-status", "missing required field: status"),
    ("missing-required-field-nfrs", "missing required field: nfrs"),
    ("invalid-status-value", "valid values:"),
    ("legacy-planning-status", "legacy status 'planning'"),
    # attachments — two distinct fixed shapes; "attachments[" (not bare
    # "attachments") avoids swallowing unrelated messages that merely mention
    # the word in passing.
    ("attachments-list-shape", "attachments must be a list of mappings"),
    ("attachments-item-shape", "attachments["),
    ("followup-shape", "followup."),
    # promotion_gap — kept as four distinct families (not one broad
    # "promotion_gap" marker) because each is a materially different failure:
    # wrong shape, invalid kind, missing reason, missing upstream_spec. The
    # more specific real_use_evidence marker below is checked first so it
    # cannot be shadowed by the shorter "requires a non-empty reason" marker.
    ("promotion-gap-not-mapping", "promotion_gap must be a mapping with kind and reason"),
    ("promotion-gap-kind-invalid", "promotion_gap kind must be one of:"),
    ("promotion-gap-upstream-required", "promotion_gap awaiting_upstream_spec requires upstream_spec"),
    ("real-use-evidence-reason-required", "real_use_evidence.not_applicable requires a non-empty reason"),
    ("promotion-gap-reason-required", "requires a non-empty reason"),
    ("nfr-waivers-shape", "nfr_waivers"),
    ("known-limitations-shape", "known_limitations"),
    ("nfr-reconciliation-required", "NFR reconciliation required"),
    ("scope-tags-shape", "scope_tags"),
    ("transfer-refusal-shape", "transfer_refusal must be a non-empty string"),
    ("unquoted-template-token", "unquoted {{ }} token in frontmatter value"),
    ("unknown-template-token", "unknown template token"),
    ("path-traversal-token", "traverses past PROJECT_ROOT"),
    ("absolute-path-leak", "absolute path leak"),
    ("missing-body-h1", "missing body H1 title"),
    ("block-reason-as-title", "first body H1 is 'Block Reason'"),
    ("missing-frontmatter-open-delimiter", "missing opening frontmatter delimiter"),
    ("missing-frontmatter-close-delimiter", "missing closing frontmatter delimiter"),
    ("release-plan-required", "release-impact spec requires a valid release_plan before Ready"),
    ("release-plan-invalid", "release_plan "),
    ("release-handoff-artifact-required", "release-impact spec requires a release handoff artifact"),
    ("release-handoff-awaiting-repin", "release handoff awaits coordinator re-pin"),
    # SPEC-332: delivered-but-not-closed and board/file status divergence.
    ("release-handoff-completed-spec-not-done", "release handoff completed"),
    ("status-sync-mismatch", "status-sync mismatch"),
    ("ac-amendment-undocumented", "ac_amendment_undocumented:"),
    ("attestation-approval-mismatch", "attestation_approval_mismatch:"),
    ("known-flaky", "known_flaky:"),
    ("state-change-readback", "state_change_readback:"),
    # BUG-NS-KIT-119: families that predate the table but were landing in
    # ``unclassified-finding``. Owner = the spec that introduced the emitter.
    ("resolved-blocker-field-residual", "resolved blocker field(s) still present"),  # SPEC-355
    ("real-use-evidence-live-execution-incomplete", "requires completed live execution"),  # real-use experiments (6c17db23)
    ("live-item-evidence-reference-missing", "is missing a valid evidence reference"),  # real_use_evidence LE evidence rule
    ("artifact-orphan-unindexed", "orphan artifact file not listed in index.json"),  # SPEC-291
    ("artifact-index-missing", "exists with no index.json"),  # SPEC-291
    ("artifact-index-path-invalid", "path must be a safe relative artifacts/<file> path"),
    ("ac-amendment-deleted", "ac_amendment_deleted:"),  # SPEC-260
    ("ac-amendment-unapplied", "ac_amendment_unapplied:"),  # BUG-NS-KIT-140
    ("blocker-evidence-unresolved", "blocker_evidence_unresolved:"),  # BUG-NS-KIT-142
    ("spec-id-not-fleet-unique", "not fleet-unique"),  # fleet ID uniqueness (warning only)
    ("untracked-report-artifact", "untracked report artifact:"),  # artifact_reachability.py
    ("untracked-run", "untracked run:"),  # artifact_reachability.py
    ("artifact-index-untracked-file", "references an untracked artifact file"),  # SPEC-291 spec_artifacts.py
    # SPEC-416 spec-ID grammar family (spec_id.py emits spec_id_kind_type).
    ("spec-id-grammar", "spec_id_grammar:"),
    ("spec-id-code-mismatch", "spec_id_code_mismatch:"),
    ("spec-id-kind-type", "spec_id_kind_type:"),
    ("spec-id-collision", "spec_id_collision:"),
    ("spec-id-enforcement-inactive", "spec_id_enforcement_inactive:"),
    ("spec-id-legacy-list-invalid", "spec_id_legacy_list_invalid:"),
    ("registry-code-invalid", "registry code:"),
    ("staged-configuration-invalid", "staged_configuration_invalid:"),  # SPEC-397-001
    ("deploy-environment", "deploy_environment:"),
    ("board-column-defaults", "board_column_defaults"),  # SPEC-080
    ("formal-coherence", "formal-coherence:"),  # SPEC-NS-KIT-302, advisory only
    ("scope-amendment-path-invalid", "scope_amendment_path_invalid:"),  # BUG-NS-KIT-304
    ("scope-amendment-unmatched", "scope_amendment_unmatched:"),  # BUG-NS-KIT-304
    # Catch-all for the remaining real_use_evidence sub-findings; deliberately last so every
    # more specific real-use marker above keeps its own family.
    ("real-use-evidence", "real_use_evidence:"),
)

# A finding matching neither table above still needs a stable, machine-
# comparable key rather than silently disappearing from the summary or being
# merged into an unrelated bucket.
_UNCLASSIFIED_FINDING_FAMILY = "unclassified-finding"

# SPEC-270: only a non-terminal spec can currently own a finding family — a
# finished or retired spec's historical claim does not keep future findings
# owned once the spec itself is closed.
_TERMINAL_SPEC_STATUSES = frozenset({"done", "superseded", "closed", "retired"})


def load_spec_type_registry(guide_path: Path | None = None) -> set[str] | None:
    """The ``type:`` values in SPEC-GUIDE.md ``## Spec Types`` (BUG-NS-KIT-100 R1); ``None`` when no guide is installed.

    The one registry reader: ``board_ctl.py rules check`` calls it too, so the validator
    and the rules pre-flight cannot disagree about which types exist.
    """
    path = guide_path or Path(__file__).resolve().parent / "SPEC-GUIDE.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    start = text.find("\n## Spec Types")
    if start < 0:
        return None
    end = text.find("\n### Rules", start)
    section = text[start:end if end > 0 else len(text)]
    return set(re.findall(r"^\|\s*`([a-z][a-z-]*)`\s*\|", section, re.MULTILINE))


# BUG-NS-KIT-118: an unregistered type is an audit WARNING only for these finished statuses.
UNREGISTERED_TYPE_AUDIT_STATUSES = frozenset({"done", "superseded", "closed", "retired", "blocked"})


def spec_type_registry_finding(fm: dict, registry: set[str] | None) -> str | None:
    """An unregistered-type message for ``fm``, or ``None`` (NFR- ids may use any registered type's slot).

    An error for draft/planned/ready/in_progress; an audit WARNING for done/superseded/retired/blocked.
    """
    if registry is None or "type" not in fm:
        return None
    spec_type = fm.get("type")
    if isinstance(spec_type, str) and spec_type in registry:
        return None
    if str(fm.get("id", "")).startswith("NFR-"):
        return None  # SPEC-GUIDE "Spec Types / Rules": an NFR- id is NFR-family whatever dated-run type it uses
    message = (f"unregistered type: {spec_type!r} is not in the SPEC-GUIDE.md Spec Types registry: "
               + ", ".join(sorted(registry)))
    status = fm.get("status")
    if isinstance(status, str) and status in UNREGISTERED_TYPE_AUDIT_STATUSES:
        # BUG-NS-KIT-118: finished specs are history nobody edits; same audit wording as the dangling-`after:` case.
        return f"WARNING: audit: {message} (status {status}; history is not rewritten)"
    return message


_OPEN_DEPENDENCY_STATUSES = frozenset({"planned", "ready", "in_progress"})


def _dependency_severity(message: str, status) -> str:
    """Keep BUG100's existing severity matrix, including history audit wording."""
    if status in _OPEN_DEPENDENCY_STATUSES:
        return message
    if status == "draft":
        return "WARNING: " + message
    return f"WARNING: audit: {message} (status {status}; history is not rewritten)"


def _dependency_candidates(finding: dict | None) -> str:
    """Render advisory253 rankings without changing existence or severity."""
    candidates = finding["candidates"] if finding else []
    rendered = [f"{row['project']} {row['spec']}" + (" (recommended)" if row['recommended'] else "")
                for row in candidates[:3]]
    suffix = "; candidates: " + (", ".join(rendered) if rendered else "none")
    recommended = next((row for row in candidates if row['recommended']), None)
    if recommended:
        suffix += "; requires_specs: " + json.dumps(
            [{"project": recommended['project'], "spec": recommended['spec']}], sort_keys=True)
    return suffix


def dependency_existence_findings(fm: dict, corpus: list[dict], *,
                                  resolver: DependencyRegistryResolver, body: str = "") -> list[str]:
    """Local dangling-after findings and one shared-parser declaration finding.

    The supplied corpus alone decides after existence. The run-owned resolver
    supplies253 hints; qualified target existence remains the start gate's job.
    No bare requires_specs member enters the dangling-ID path (SPEC254).
    """
    known = {str(item.get("id")) for item in corpus if isinstance(item, dict)}
    after = fm.get("after")
    dangling = [str(dep) for dep in after if str(dep) not in known] if isinstance(after, list) else []
    _, malformed = parse_requires_specs(fm)
    if not dangling and malformed is None:
        return []
    # One captured structural scan per validation run. Current/staged frontmatter
    # and body are supplied explicitly, never replaced by the resolver's disk copy.
    hints = reference_findings(resolver.specs_dir,
        specs=[{"frontmatter": fm, "body": body}], resolver=resolver)
    status = fm.get("status") if isinstance(fm.get("status"), str) else None
    spec_id = fm.get("id", "?")
    findings = []
    for dep in dangling:
        hint = next((row for row in hints if row['field'] == 'after' and row['raw'] == dep), None)
        message = f"unknown dependency: {spec_id} after names {dep!r}, which is not a spec in this specs directory"
        findings.append(_dependency_severity(message, status) + _dependency_candidates(hint))
    if malformed is not None:
        hint = next(row for row in hints if row['kind'] == 'malformed' and row['field'] == 'requires_specs')
        message = (f"unknown dependency: {spec_id} malformed requires_specs {fm.get('requires_specs')!r}: "
                   f"{malformed}; suggested_fix: {json.dumps(hint['suggested_fix'], sort_keys=True)}")
        findings.append(_dependency_severity(message, status))
    return findings


# -- SPEC-NS-KIT-352: superseded_by --------------------------------------------------------
#
# The pointer's findings reuse the after/requires_specs severity matrix (_dependency_severity)
# with one extra, change-sensitive branch for terminal specs: an error when this change sets the
# status or edits superseded_by, otherwise a history audit warning. Local target existence is
# decided by the validated corpus alone; a qualified entry is resolved through the registry and an
# unavailable registry or unlisted project is only a warning.

def _superseded_by_severity(message: str, status, changed: bool, *, warning: bool = False) -> str:
    if status in _OPEN_DEPENDENCY_STATUSES or status == "draft" or changed:
        if status == "draft" or warning:
            return "WARNING: " + message
        return message
    return _dependency_severity(message, status)


def _superseded_by_baseline(spec_file: Path, base_revision: str, prove_source_context) -> tuple[dict | None, bool]:
    """HEAD's (or the staged run's baseline) frontmatter for this spec, and whether a baseline exists.

    No Git baseline at all is reported as unavailable, which the severity matrix treats as
    unchanged history (never as a new supersession).
    """
    try:
        if prove_source_context is not None:
            revision = getattr(prove_source_context, "revision", None)
            if not isinstance(revision, str):
                return None, True  # first commit: everything staged is new
            shown = subprocess.run(["git", "-C", str(prove_source_context.repository), "show",
                                    revision + ":" + str(prove_source_context.spec_path)], capture_output=True)
            text = shown.stdout.decode("utf-8") if shown.returncode == 0 else None
            available = True
        else:
            text, available = _working_baseline(spec_file, base_revision)
    except (OSError, UnicodeError, ValueError, StagedValidationError):
        return None, False
    if text is None:
        return None, available
    base_fm = parse_frontmatter_and_body(text)[0]
    return (base_fm if isinstance(base_fm, dict) else None), available


def _superseded_by_suggestion(mentions, resolver) -> str:
    rows = []
    try:
        owners, _error = resolver.records_for(mentions) if resolver is not None else ({}, None)
    except Exception:  # noqa: BLE001 - a hint never decides validity
        owners = {}
    for spec_id in mentions:
        records = owners.get(spec_id) or ()
        projects = sorted({record.project.name for record in records})
        rows.append({"project": projects[0] if len(projects) == 1 else "<PROJECT>", "spec": spec_id})
    return "; suggested_fix: superseded_by: " + json.dumps(rows, sort_keys=True)


def _superseded_by_own_project(resolver) -> str | None:
    """The registered name of the project owning the validated specs, if the registry knows it."""
    try:
        current = resolver.current_project() if resolver is not None else None
    except Exception:  # noqa: BLE001 - an unavailable registry only means "no own-project alias"
        return None
    return current.name.upper() if current is not None and current.name else None


def _superseded_by_local(targets, own: str | None) -> list:
    """R4: a {project, spec} entry naming this spec's own project is the local ID it names."""
    return [(None if own is not None and project == own else project, spec) for project, spec in targets]


def superseded_by_findings(fm: dict, corpus: list[dict], *, resolver=None, baseline_fm: dict | None = None,
                           baseline_available: bool = False) -> list[str]:
    """R2-R6/R8 findings for `superseded_by` and the specs that depend on a superseded spec."""
    spec_id = str(fm.get("id", "?"))
    status = fm.get("status") if isinstance(fm.get("status"), str) else None
    by_id: dict[str, dict] = {}
    for item in corpus:
        if isinstance(item, dict) and item.get("id") is not None:
            by_id.setdefault(str(item.get("id")), item)
    by_id[spec_id] = fm
    parsed = spec_frontmatter.parse_superseded_by(fm)
    if baseline_available:
        new = baseline_fm is None
        status_changed = new or baseline_fm.get("status") != fm.get("status")
        pointer_changed = new or (spec_frontmatter.parse_superseded_by(baseline_fm) != parsed)
    else:
        status_changed = pointer_changed = False
    changed = status_changed or pointer_changed
    findings: list[str] = []

    def add(message: str, *, warning: bool = False, change: bool = changed) -> None:
        findings.append(_superseded_by_severity(message, status, change, warning=warning))

    if not parsed.present:
        if status == "superseded":
            add(f"superseded-by-missing: {spec_id} is superseded but has no superseded_by naming its successor; "
                "add superseded_by: <ID> (or a {project, spec} entry for another project's spec), or use status "
                "closed for a spec dropped without a replacement")
    else:
        if not spec_frontmatter.superseded_by_allowed(fm, status):
            add(f"superseded-by-wrong-status: {spec_id} has superseded_by but status {status!r}; the pointer belongs "
                "only on a superseded spec (or a retired NFR-family spec)")
        if parsed.error is not None:
            raw = repr(fm.get(spec_frontmatter.SUPERSEDED_BY_FIELD))
            raw = raw if len(raw) <= 160 else raw[:157] + "..."
            message = f"superseded-by-malformed: {spec_id} superseded_by {raw}: {parsed.error}"
            if parsed.mentioned_ids:
                message += _superseded_by_suggestion(parsed.mentioned_ids, resolver)
            add(message)
        seen: set = set()
        graph: dict[str, list[str]] = {}
        own = _superseded_by_own_project(resolver)
        for item_id, item in by_id.items():
            if spec_frontmatter.SUPERSEDED_BY_FIELD in item:
                graph[item_id] = [spec for project, spec in _superseded_by_local(
                    spec_frontmatter.parse_superseded_by(item).targets, own) if project is None]
        for target in _superseded_by_local(parsed.targets, own):
            project, target_id = target
            shown = spec_frontmatter.superseded_by_text(target)
            if target in seen:
                add(f"superseded-by-duplicate: {spec_id} superseded_by names {shown} more than once")
                continue
            seen.add(target)
            if project is None and target_id == spec_id:
                add(f"superseded-by-self: {spec_id} superseded_by names the spec itself")
                continue
            if project is None:
                record = by_id.get(target_id)
                if record is None:
                    add(f"superseded-by-unknown-target: {spec_id} superseded_by names {target_id!r}, "
                        "which is not a spec in this specs directory")
                    continue
                target_status, target_fm = record.get("status"), record
            else:
                try:
                    found, error = resolver.resolve_in_project(project, target_id) if resolver is not None \
                        else (None, "no project registry")
                except Exception as exc:  # noqa: BLE001 - an unavailable registry is never an error
                    found, error = None, f"registry unavailable: {exc}"
                if found is None:
                    error = str(error or "")
                    if error.startswith(("missing spec", "ambiguous spec")):
                        add(f"superseded-by-unknown-target: {spec_id} superseded_by names {shown}, "
                            f"which project {project} does not resolve: {error}")
                    else:
                        add(f"superseded-by-unresolved-project: {spec_id} superseded_by names {shown}; "
                            f"project {project} cannot be resolved here ({error or 'no project registry'}), "
                            "so the target was not checked", warning=True)
                    continue
                target_status, target_fm = found.status, found.frontmatter
            if target_status == "closed":
                add(f"superseded-by-closed-target: {spec_id} superseded_by names {shown}, which is closed "
                    "(settled without delivery); name the spec that actually replaced it")
            elif target_status == "superseded" and not spec_frontmatter.parse_superseded_by(target_fm).targets:
                add(f"superseded-by-dangling-chain: {spec_id} superseded_by names {shown}, which is itself "
                    "superseded but names no successor", warning=True)
            if project is None:
                path, stack, visited = None, [(target_id, [spec_id, target_id])], set()
                while stack and path is None:
                    node, trail = stack.pop()
                    if node in visited:
                        continue
                    visited.add(node)
                    for nxt in graph.get(node, ()):
                        if nxt == spec_id:
                            path = trail + [spec_id]
                            break
                        stack.append((nxt, trail + [nxt]))
                if path is not None:
                    add(f"superseded-by-cycle: {spec_id} superseded_by {target_id} closes a cycle: "
                        + " -> ".join(path))

    # R6: a dependent waits forever on a superseded spec; point it at the successor.
    after = fm.get("after")
    if status not in _TERMINAL_SPEC_STATUSES and isinstance(after, list):
        for dep in after:
            record = by_id.get(str(dep))
            if not isinstance(record, dict) or record.get("status") != "superseded":
                continue
            successors = spec_frontmatter.parse_superseded_by(record).targets
            tail = ("its successor(s): " + ", ".join(spec_frontmatter.superseded_by_text(t) for t in successors)
                    if successors else "it names no successor in superseded_by")
            findings.append(f"WARNING: after-names-superseded: {spec_id} after names {str(dep)!r}, which is superseded; "
                            + tail + "; admission still waits on the after entry as written")
    # R8: a replacement child names its source; the source should list the child.
    source_id = fm.get("replacement_source")
    if isinstance(source_id, str) and source_id in by_id and source_id != spec_id:
        source = by_id[source_id]
        if source.get("status") == "superseded" and \
                (None, spec_id) not in spec_frontmatter.parse_superseded_by(source).targets:
            findings.append(_superseded_by_severity(
                f"superseded-by-replacement-mismatch: {spec_id} replacement_source names {source_id!r}, which is "
                f"superseded but its superseded_by does not list {spec_id}", status, changed, warning=True))
    return findings


def classify_finding_family(message: str) -> str:
    """Return the stable finding-family key for a rendered validator message.

    Severity is not family identity: a ``WARNING: `` prefix is stripped
    before classification. See the two pattern tables above for the
    derivation rule (SPEC-270 R1).
    """
    msg = message[len("WARNING: "):] if message.startswith("WARNING: ") else message
    for constant in _NAMED_FINDING_FAMILIES:
        if constant in msg:
            return constant
    for family_key, marker in _AD_HOC_FINDING_FAMILIES:
        if marker in msg:
            return family_key
    return _UNCLASSIFIED_FINDING_FAMILY


def _open_spec_family_owners(frontmatters: list[dict]) -> dict[str, list[str]]:
    """Map finding-family key -> sorted open spec IDs claiming ownership.

    Matching is exact string equality between a finding's derived family key
    and a spec's ``owns_findings`` entries — never fuzzy or substring (SPEC-270
    matching rule). Multiple open specs may declare the same family; both are
    recorded (R2's "owning spec IDs", plural — a collision is not a conflict).
    """
    owners: dict[str, set[str]] = {}
    for fm in frontmatters:
        if not isinstance(fm, dict):
            continue
        status = str(fm.get("status", "")).lower()
        if status in _TERMINAL_SPEC_STATUSES:
            continue
        spec_id = fm.get("id")
        if not isinstance(spec_id, str) or not spec_id.strip():
            continue
        owns = fm.get("owns_findings")
        if not isinstance(owns, list):
            continue
        for family in owns:
            if isinstance(family, str) and family.strip():
                owners.setdefault(family, set()).add(spec_id)
    return {family: sorted(ids) for family, ids in owners.items()}


def finding_family_summary(results: dict, frontmatters: list[dict]) -> dict:
    """SPEC-270 R2/R4: per-family finding counts with owning open spec IDs.

    ``results`` is the ``{filename: [message, ...]}`` shape ``validate_directory``
    / ``validate_file`` already produce. Output is sorted by family key with
    sorted owner lists so two runs are byte-diffable (AC2), and each family
    carries an explicit ``unowned`` flag — growth in the unowned set is the
    signal a reviewer needs; growth in the owned set is not (R4).
    """
    owners_by_family = _open_spec_family_owners(frontmatters)
    counts: dict[str, int] = {}
    for errors in results.values():
        for msg in errors:
            # Status and commit gates deliberately expose advisory diagnostics.
            # They cannot participate in the failure floor: otherwise a valid
            # pending handoff that the status gate accepts as Done becomes an
            # unowned fatal finding at commit time.
            if _is_warning(msg):
                continue
            key = classify_finding_family(msg)
            counts[key] = counts.get(key, 0) + 1

    families = []
    for family in sorted(counts):
        owners = owners_by_family.get(family, [])
        families.append({
            "family": family,
            "count": counts[family],
            "owners": owners,
            "unowned": len(owners) == 0,
        })

    total = sum(counts.values())
    unowned_total = sum(f["count"] for f in families if f["unowned"])
    return {
        "total_findings": total,
        "unowned_findings": unowned_total,
        "owned_findings": total - unowned_total,
        "families": families,
    }


def diff_finding_family_summaries(baseline: dict, current: dict) -> dict:
    """SPEC-270 R3: compare two ``finding_family_summary`` outputs.

    A family whose count is unchanged but whose owners changed, or an overall
    total that stays flat while one family shrinks and a different family
    grows by the same amount, is still reported as a change — never collapsed
    into "no-op" by comparing only the grand total.
    """
    before = {f["family"]: f for f in baseline.get("families", [])}
    after = {f["family"]: f for f in current.get("families", [])}
    changes = []
    for family in sorted(set(before) | set(after)):
        b = before.get(family)
        a = after.get(family)
        if b is None:
            changes.append({
                "family": family, "change": "added",
                "count": a["count"], "owners": a["owners"],
            })
        elif a is None:
            changes.append({
                "family": family, "change": "removed",
                "count": b["count"], "owners": b["owners"],
            })
        elif b["count"] != a["count"] or b["owners"] != a["owners"]:
            changes.append({
                "family": family,
                "change": "changed",
                "before": {"count": b["count"], "owners": b["owners"]},
                "after": {"count": a["count"], "owners": a["owners"]},
            })
    return {
        "changed": bool(changes),
        "changes": changes,
        "total_before": baseline.get("total_findings", 0),
        "total_after": current.get("total_findings", 0),
    }


def declaring_handoff_spec_ids(frontmatters: list[dict]) -> list[str]:
    """Return the spec IDs whose declaration resolves a handoff artifact.

    Only ``impact: required`` reaches ``validate_artifact``; an ``exempt``
    declaration names no artifact, so an artifact sitting beside an exempt spec
    is still validated by nothing.  IDs repeat when two spec files share one
    ``id`` — fleet uniqueness is warning-only — and the sweep needs that count.
    """
    ids = []
    for frontmatter in frontmatters:
        declaration = frontmatter.get("release_handoff")
        if isinstance(declaration, dict) and declaration.get("impact") == "required":
            ids.append(str(frontmatter.get("id", "")))
    return ids


def _git(canonical: Path, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", str(canonical), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def handoff_tracked_paths(canonical: Path) -> set[str] | None:
    """Return canonical-relative tracked artifact paths, or None if unjudgeable.

    Returning ``None`` is deliberate rather than an empty set: outside a
    repository, or under a path git is told to ignore — which is every private
    install, whose kit directory is never committed — "untracked" is the
    designed state and reporting it against every artifact would be noise.
    """
    if not (canonical / release_handoff.HANDOFF_DIR).is_dir():
        return None
    inside = _git(canonical, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    ignored = _git(canonical, "check-ignore", "-q", release_handoff.HANDOFF_DIR)
    if ignored is None or ignored.returncode == 0:
        return None
    listed = _git(canonical, "ls-files", "-z", "--", release_handoff.HANDOFF_DIR)
    if listed is None or listed.returncode != 0:
        return None
    return {path for path in listed.stdout.split("\0") if path}


def _tracked_paths_for(canonical: Path, dirname: str) -> set[str] | None:
    """Return canonical-relative tracked paths under ``dirname``, or None.

    Shared generic form of ``handoff_tracked_paths`` (SPEC-252) used by the
    SPEC-272 reports/runs sweeps. ``None`` is deliberate rather than an empty
    set — see ``handoff_tracked_paths``'s docstring for why.
    """
    if not (canonical / dirname).is_dir():
        return None
    inside = _git(canonical, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    ignored = _git(canonical, "check-ignore", "-q", dirname)
    if ignored is None or ignored.returncode == 0:
        return None
    listed = _git(canonical, "ls-files", "-z", "--", dirname)
    if listed is None or listed.returncode != 0:
        return None
    return {path for path in listed.stdout.split("\0") if path}


def reports_tracked_paths(canonical: Path) -> set[str] | None:
    return _tracked_paths_for(canonical, artifact_reachability.REPORTS_DIR)


def runs_tracked_paths(canonical: Path) -> set[str] | None:
    return _tracked_paths_for(canonical, artifact_reachability.RUNS_DIR)


def all_corpus_spec_ids(frontmatters: list[dict]) -> list[str]:
    """Return every spec ID in the corpus regardless of status (SPEC-272).

    Reports and runs reachability is judged against a spec that "exists in
    the corpus, in any status" -- a ``done`` spec still legitimately owns its
    historical reports and runs. Unlike ``declaring_handoff_spec_ids`` this
    does not filter by ``release_handoff`` declaration.
    """
    return [str(fm.get("id", "")) for fm in frontmatters if fm.get("id")]


# BUG-023: matches a clean `(evidence: <path>)` or `(evidence: `<path>`)`
# annotation -- the parens may contain ONLY the (optionally backtick-quoted)
# path token, nothing else, so the reference is unambiguous and
# machine-parseable (R1). A path with surrounding prose (e.g. an explanatory
# aside before the closing paren) deliberately does not match.
_EVIDENCE_REF_RE = re.compile(r"\((?:evidence|prove-receipt):\s*`?([^\s`()]+)`?\s*\)")

# BUG-023: template_version at/above this threshold must back every checked LE
# item with an `(evidence: <path>)` reference that resolves to a real file.
# Chosen as one past the current template ceiling (v10, SPEC-300-001) so that
# no spec authored under an existing template version is retroactively broken
# -- see R4/AC3 and the corpus-wide count reported in the completion report.
EVIDENCE_REFERENCE_TEMPLATE_VERSION = 11


def _live_execution_items(body_lines: list[str], *, historical=False) -> tuple[set[str], set[str], dict[str, str | None]]:
    """Compatibility view of the shared rich parser (bold and unbold current IDs).

    Historical mode is supplied only from actual captured Done baseline, never
    spec metadata or a worker legacy flag. It preserves the original bold view.
    """
    from le_contract import items_tuple
    return items_tuple('\n'.join(body_lines), historical=historical)


def _evidence_reference_exists(reference: str, spec_file: Path) -> bool:
    """Resolve an evidence reference relative to the spec file, kit dir or project root."""
    if not lifecycle.is_safe_relative_posix_path(reference):
        return False
    # SPEC-NS-KIT-004 R4: a committed project file outside the kit directory
    # (the kit dir's parent is the project root); symlinks may not escape it.
    project_root = spec_file.parent.parent.parent
    for root in (spec_file.parent, spec_file.parent.parent, project_root):
        candidate = root / reference
        try:
            if candidate.is_file() and candidate.resolve().is_relative_to(project_root.resolve()):
                return True
        except OSError:
            continue
    return False


def validate_real_use_evidence(
    fm: dict,
    body_lines: list[str],
    spec_file: Path,
    all_specs: list[dict] | None,
    *, prove_source_context=None, historical_done=False,
) -> list[str]:
    """Validate explicit live-proof completion or prospective delegation."""
    declaration = fm.get("real_use_evidence")
    if declaration is None:
        # Existing specs are intentionally grandfathered. Corpus migration is a
        # coverage metric, not a retroactive lifecycle failure.
        if fm.get("type") == "feature" and isinstance(fm.get("template_version"), int) and fm["template_version"] >= 8:
            message = "template v8 feature requires real_use_evidence policy"
            return [f"WARNING: {message}" if fm.get("status") == "draft" else message]
        return []
    errors: list[str] = []
    if not isinstance(declaration, dict):
        return ["real_use_evidence must be a mapping"]
    allowed = {"policy", "deferred", "reason"}
    unknown = sorted(set(declaration) - allowed)
    if unknown:
        errors.append("real_use_evidence has unknown fields: " + ", ".join(unknown))
    policy = declaration.get("policy")
    policies = {"required_before_done", "delegated_experiment", "not_applicable"}
    if policy not in policies:
        errors.append("real_use_evidence.policy must be required_before_done, delegated_experiment, or not_applicable")
        return errors
    checked, unchecked, evidence_refs = _live_execution_items(body_lines, historical=historical_done)
    # Receipt claims are checked whenever the LE item is checked, including
    # pre-Done authoring. Ordinary evidence citations retain their prior behavior.
    receipt_only = [line.replace('(evidence:', '(ordinary-evidence:') for line in body_lines]
    _, _, prove_refs = _live_execution_items(receipt_only, historical=historical_done)
    for le_id, reference in prove_refs.items():
        if not reference:
            continue
        from verify_cli import validate_live_receipt, VerifyRefusal
        candidate_head = None
        try:
            rationale = lifecycle.parse_state_rationale('\n'.join(body_lines))
            record = rationale.get('record') if isinstance(rationale, dict) else None
            if isinstance(record, str) and lifecycle.is_safe_relative_posix_path(record):
                artifact = spec_file.parent.parent / 'reports' / str(fm.get('id')) / record
                binding = json.loads(artifact.read_text()).get('completion_binding', {})
                candidate_head = binding.get('candidate_revision') if isinstance(binding, dict) else None
            validate_live_receipt(reference, spec_file, candidate_head=candidate_head, source_context=prove_source_context)
        except (VerifyRefusal, OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(f'real_use_evidence: {le_id} prove receipt refused: {error}')

    status = str(fm.get("status", ""))
    deferred = declaration.get("deferred", [])
    if policy == "not_applicable":
        reason = declaration.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            errors.append("real_use_evidence.not_applicable requires a non-empty reason")
        if deferred:
            errors.append("real_use_evidence.not_applicable may not defer live items")
        touches = fm.get("touches")
        if not (
            isinstance(touches, list) and len(touches) == 1
            and isinstance(touches[0], str)
            and Path(touches[0]).suffix.lower() in {".css", ".md", ".txt"}
        ):
            errors.append("real_use_evidence.not_applicable is limited to one CSS/text file")
        return errors
    if declaration.get("reason") is not None:
        errors.append("real_use_evidence.reason is allowed only for not_applicable")
    if policy == "required_before_done":
        if deferred:
            errors.append("required_before_done may not contain deferred mappings")
        if status == "done":
            from le_contract import completeness
            errors.extend(completeness(fm, '\n'.join(body_lines), historical=historical_done))
        # BUG-023: a checked LE item is proof of nothing on its own -- require an
        # evidence-artifact reference that actually exists on disk. Grandfathered
        # by template_version so no pre-existing spec is retroactively broken
        # (see EVIDENCE_REFERENCE_TEMPLATE_VERSION and the completion report's
        # corpus count for AC3/R4).
        template_version = fm.get("template_version")
        evidence_required = isinstance(template_version, int) and template_version >= EVIDENCE_REFERENCE_TEMPLATE_VERSION
        if status == "done" and evidence_required:
            for le_id in sorted(checked):
                reference = evidence_refs.get(le_id)
                if not reference or not _evidence_reference_exists(reference, spec_file):
                    errors.append(
                        f"real_use_evidence: checked live item {le_id} is missing a valid "
                        f"evidence reference (expected inline `(evidence: <path>)` pointing "
                        f"to an existing file); found: {reference!r}"
                    )
            try:
                section = lifecycle.parse_state_rationale('\n'.join(body_lines))
            except lifecycle.StateRationaleError:
                # The ordinary rationale validator reports malformed sections;
                # proof binding must not abort whole-corpus validation.
                section = None
            record = section.get('record') if isinstance(section, dict) else None
            if isinstance(record, str) and lifecycle.is_safe_relative_posix_path(record):
                artifact = spec_file.parent.parent / 'reports' / str(fm.get('id')) / record
                try:
                    content = json.loads(artifact.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    content = {}
                binding = content.get('completion_binding') if isinstance(content, dict) else None
                if binding is not None:
                    proofs = binding.get('le_evidence') if isinstance(binding, dict) else None
                    root = spec_file.parent.parent.parent.resolve()
                    if not isinstance(proofs, dict) or set(proofs) != checked:
                        errors.append('real_use_evidence: completion binding must cover every checked LE item')
                    else:
                        import hashlib
                        for le_id, proof in proofs.items():
                            name = proof.get('path') if isinstance(proof, dict) else None
                            reference = evidence_refs.get(le_id)
                            valid = isinstance(name, str) and lifecycle.is_safe_relative_posix_path(name)
                            target = (root / name).resolve() if valid else None
                            candidates = [(prefix / reference).resolve() for prefix in
                                          (spec_file.parent, spec_file.parent.parent, root)] if reference else []
                            try:
                                valid = (valid and target.is_relative_to(root) and target in candidates
                                         and target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest()
                                         == proof.get('sha256'))
                            except OSError:
                                valid = False
                            if not valid:
                                errors.append(f'real_use_evidence: checked {le_id} hash-bound evidence disagrees with captured proof: {name!r}')
        return errors
    if not isinstance(deferred, list) or not deferred:
        return errors + ["delegated_experiment requires a non-empty deferred list"]
    mapped: list[str] = []
    corpus = all_specs if all_specs is not None else _load_directory_frontmatters(spec_file.parent)
    by_id = {str(candidate.get("id", "")): candidate for candidate in corpus}
    expected_fields = {
        "live_execution_id", "experiment_id", "descriptor", "hypothesis_ids",
        "instrumentation_spec_id", "lineage_record", "lineage_hash",
    }
    for index, raw in enumerate(deferred):
        prefix = f"real_use_evidence.deferred[{index}]"
        if not isinstance(raw, dict):
            errors.append(f"{prefix} must be a mapping")
            continue
        if set(raw) != expected_fields:
            missing = sorted(expected_fields - set(raw))
            extra = sorted(set(raw) - expected_fields)
            errors.append(f"{prefix} must use the closed mapping; missing={missing}, extra={extra}")
            continue
        live_id = raw["live_execution_id"]
        if not isinstance(live_id, str) or not re.fullmatch(r"LE[1-9][0-9]*", live_id):
            errors.append(f"{prefix}.live_execution_id must match LE<number>; R/AC/NFR delegation is forbidden")
        else:
            mapped.append(live_id)
            if live_id in checked:
                errors.append(f"{prefix} maps checked live item {live_id}")
        reference = raw["lineage_record"]
        if not isinstance(reference, str) or not reference or reference.startswith(("/", "~")) or ".." in Path(reference).parts or "://" in reference:
            errors.append(f"{prefix}.lineage_record must be a safe relative SPEC-236 reference")
        lineage_hash = raw["lineage_hash"]
        if not isinstance(lineage_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", lineage_hash):
            errors.append(f"{prefix}.lineage_hash must be a lowercase SHA-256 digest")
        elif isinstance(reference, str):
            roots = [spec_file.parent, spec_file.parent.parent]
            lineage_path = next((root / reference for root in roots if (root / reference).is_file()), None)
            if lineage_path is not None:
                import hashlib
                if hashlib.sha256(lineage_path.read_bytes()).hexdigest() != lineage_hash:
                    errors.append(f"{prefix}.lineage_hash disagrees with immutable record")
        instrumentation_id = raw["instrumentation_spec_id"]
        if instrumentation_id == fm.get("id"):
            errors.append(f"{prefix}.instrumentation_spec_id may not self-reference")
        instrumentation = by_id.get(str(instrumentation_id))
        if instrumentation is None:
            errors.append(f"{prefix}.instrumentation_spec_id does not resolve")
        elif status == "done" and instrumentation.get("status") != "done":
            errors.append(f"{prefix}.instrumentation_spec_id must be done before source closure")
        if isinstance(instrumentation, dict) and fm.get("id") in (instrumentation.get("after") or []):
            errors.append(f"{prefix}.instrumentation_spec_id creates a circular closure dependency")
        descriptor_ref = raw["descriptor"]
        descriptor = None
        if not isinstance(descriptor_ref, str) or not descriptor_ref or descriptor_ref.startswith(("/", "~")) or ".." in Path(descriptor_ref).parts or "://" in descriptor_ref:
            errors.append(f"{prefix}.descriptor must be a safe relative path")
        elif load_descriptor is None:
            errors.append(f"{prefix}.descriptor cannot be validated because experiment protocol is unavailable")
        else:
            roots = [spec_file.parent, spec_file.parent.parent]
            path = next((root / descriptor_ref for root in roots if (root / descriptor_ref).is_file()), roots[-1] / descriptor_ref)
            try:
                descriptor = load_descriptor(path)
            except (ExperimentProtocolError, OSError) as exc:
                errors.append(f"{prefix}.descriptor is invalid: {exc}")
        if descriptor is not None:
            if descriptor.get("experiment_id") != raw["experiment_id"]:
                errors.append(f"{prefix}.experiment_id disagrees with descriptor")
            if descriptor.get("source_spec_id") != fm.get("id"):
                errors.append(f"{prefix}.descriptor does not backlink to source spec")
            hypotheses = {item["id"]: item for item in descriptor["hypotheses"]}
            hypothesis_ids = raw["hypothesis_ids"]
            if not isinstance(hypothesis_ids, list) or not hypothesis_ids:
                errors.append(f"{prefix}.hypothesis_ids must be a non-empty list")
            else:
                for hypothesis_id in hypothesis_ids:
                    hypothesis = hypotheses.get(hypothesis_id)
                    if hypothesis is None:
                        errors.append(f"{prefix}.hypothesis_ids contains unknown {hypothesis_id}")
                    elif live_id not in hypothesis["live_execution_ids"]:
                        errors.append(f"{prefix}.{live_id} is not mapped by hypothesis {hypothesis_id}")
    duplicates = sorted({item for item in mapped if mapped.count(item) > 1})
    if duplicates:
        errors.append("delegated live execution IDs must map exactly once: " + ", ".join(duplicates))
    if status == "done" and set(mapped) != unchecked:
        errors.append(
            "done delegated_experiment mappings must exactly cover unchecked live items; "
            f"unchecked={sorted(unchecked)}, mapped={sorted(set(mapped))}"
        )
    return errors


def fleet_uniqueness_findings(specs_dir: Path, spec_files: list[Path]) -> dict[str, list[str]]:
    """Return warning-only fleet ID collision findings for ``spec_files``.

    Fleet discovery remains owned by ``DependencyRegistryResolver``; the
    validator only consumes its shared enumeration.
    """
    parsed: list[tuple[Path, str, bytes]] = []
    for spec_file in spec_files:
        try:
            content = spec_file.read_bytes()
            fm = yaml.safe_load(content.decode("utf-8").split("\n---", 1)[0][3:]) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if isinstance(fm, dict) and fm.get("id"):
            parsed.append((spec_file.resolve(), str(fm["id"]), content))

    findings = {path.name: [] for path, _, _ in parsed}
    if not parsed:
        return findings

    resolver = DependencyRegistryResolver(specs_dir, cache_seconds=0)
    records_by_id, registry_error = resolver.records_for(spec_id for _, spec_id, _ in parsed)

    # A flat specs directory without a registry is the normal standalone form;
    # retain its quiet behaviour. A managed .nightshift/specs directory expects
    # a sibling registry, so make that unavailable fleet check observable.
    registry_expected = specs_dir.parent.name == ".nightshift"
    if registry_error and (resolver.registry_path.is_file() or registry_expected):
        message = f"WARNING: fleet uniqueness check skipped, registry unavailable: {registry_error}"
        for path, _, _ in parsed:
            findings[path.name].append(message)
        return findings

    for path, spec_id, local_content in parsed:
        for record in records_by_id.get(spec_id, ()):
            if record.spec_path == path:
                continue
            try:
                other_content = record.spec_path.read_bytes()
            except OSError:
                continue
            if other_content != local_content:
                findings[path.name].append(
                    f"WARNING: spec id {spec_id} also exists in {record.spec_path} — not fleet-unique"
                )
    return findings


# ---------------------------------------------------------------------------
# SPEC-416: mandatory project-prefixed IDs for NEW specs (R4), R5 legacy lists
# ---------------------------------------------------------------------------

# The frozen legacy-ID lists ship beside this module (the kit's
# ``spec-id-legacy/`` in canonical, ``.nightshift/spec-id-legacy/`` installed).
LEGACY_ID_DIR = Path(__file__).resolve().parent / "spec-id-legacy"


def load_legacy_ids(code: str, legacy_dir: Path | None = None) -> set[str] | None:
    """The frozen legacy-ID set for a project code; ``None`` when no list exists."""
    path = (legacy_dir or LEGACY_ID_DIR) / f"{code}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        ids = payload["ids"]
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValueError("ids must be a list of strings")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"legacy ID list {path.name} is unreadable: {exc}") from exc
    return set(ids)


def _grammar_finding(spec_id: str, code: str) -> str | None:
    if spec_id_grammar.parse_id(spec_id, strict=True) is not None:
        return None
    return (
        f"spec_id_grammar: new spec id {spec_id} does not match the required grammar "
        f"{spec_id_grammar.GRAMMAR} (kind one of {', '.join(spec_id_grammar.ID_KINDS)}; "
        f"this project's code is {code}, e.g. SPEC-{code}-001)"
    )


def _code_finding(spec_id: str, code: str) -> str | None:
    parsed = spec_id_grammar.parse_id(spec_id, strict=True)
    if parsed is None or parsed.code == code:
        return None
    return (
        f"spec_id_code_mismatch: spec id {spec_id} carries code {parsed.code} but this "
        f"project's registered code is {code}"
    )


def _pairing_finding(spec_id: str, spec_type: object) -> str | None:
    return spec_id_grammar.kind_type_mismatch(spec_id, spec_type)


@functools.lru_cache(maxsize=64)
def _checkout_identity(directory: Path) -> tuple[str, str] | None:
    """(git common dir, repo-relative prefix) for ``directory``; ``None`` outside git."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--path-format=absolute",
             "--git-common-dir", "--show-prefix"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = proc.stdout.splitlines()
    if proc.returncode != 0 or len(lines) < 2:
        return None
    return str(Path(lines[0]).resolve()), lines[1]


def _same_checkout_family(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` are the same directory of one repository in two of its worktrees."""
    if not (a.is_dir() and b.is_dir()):
        return False
    ida, idb = _checkout_identity(a.resolve()), _checkout_identity(b.resolve())
    return ida is not None and ida == idb


def _collision_findings(
    spec_id: str,
    spec_path: Path,
    content: bytes,
    records: tuple,
    owner_specs_dir: Path,
) -> list[str]:
    findings = []
    for record in records:
        if record.spec_path == spec_path or record.spec_path.parent == owner_specs_dir:
            continue
        if _same_checkout_family(record.spec_path.parent, owner_specs_dir):
            continue  # the owning project seen from a linked worktree, not a second owner
        try:
            if record.spec_path.read_bytes() == content:
                continue  # an identical copy is a mirror, not a second owner
        except OSError:
            continue
        findings.append(
            f"spec_id_collision: spec id {spec_id} in {spec_path} is already used in "
            f"{record.spec_path} (project {record.project.name}); new spec IDs must be fleet-unique"
        )
    return findings


def _read_spec_identity(spec_file: Path) -> tuple[Path, str, object, bytes] | None:
    try:
        content = spec_file.read_bytes()
        fm = yaml.safe_load(content.decode("utf-8").split("\n---", 1)[0][3:]) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if isinstance(fm, dict) and fm.get("id"):
        return spec_file.resolve(), str(fm["id"]), fm.get("type"), content
    return None


def _id_problems(spec_id, spec_type, code, path, content, records, owner_dir) -> list[str]:
    problems = [
        _grammar_finding(spec_id, code),
        _code_finding(spec_id, code),
        _pairing_finding(spec_id, spec_type),
        *_collision_findings(spec_id, path, content, records, owner_dir),
    ]
    return [problem for problem in problems if problem]


def new_id_findings(
    specs_dir: Path,
    spec_files: list[Path],
    *,
    registry_path: Path | None = None,
    legacy_dir: Path | None = None,
    owner_specs_dir: Path | None = None,
) -> dict[str, list[str]]:
    """R4: ERROR findings for NEW spec IDs (not on the project's frozen legacy list).

    Enforcement needs the owning project's registered ``code`` and its legacy
    list.  When either is unavailable the check is inactive and one WARNING is
    reported under the registry name instead of silently passing.
    """
    owner_dir = Path(owner_specs_dir if owner_specs_dir is not None else specs_dir).resolve()
    findings: dict[str, list[str]] = {path.name: [] for path in spec_files}
    resolver = DependencyRegistryResolver(owner_dir, registry_path=registry_path, cache_seconds=0)
    registry_name = resolver.registry_path.name
    owner = resolver.current_project()
    if owner is None or not owner.code:
        _, registry_error = resolver.records_for(())
        # An unreadable registry is already reported (SPEC-218); stay quiet about it here.
        if resolver.registry_path.is_file() and registry_error is None:
            findings[registry_name] = [
                "WARNING: spec_id_enforcement_inactive: this project has no registered code in "
                f"{registry_name}; regenerate the registry (nightshift-sync) to enforce "
                f"{spec_id_grammar.GRAMMAR} on new specs"
            ]
        return findings
    try:
        legacy = load_legacy_ids(owner.code, legacy_dir)
    except ValueError as exc:
        findings[registry_name] = [f"spec_id_legacy_list_invalid: {exc}"]
        return findings
    if legacy is None:
        findings[registry_name] = [
            f"WARNING: spec_id_enforcement_inactive: no legacy ID list for code {owner.code}; "
            "generate it with validate_specs.py --generate-legacy-ids"
        ]
        return findings

    identities = [item for item in map(_read_spec_identity, spec_files) if item is not None]
    candidates = [item for item in identities if item[1] not in legacy]
    if not candidates:
        return findings
    records_by_id, _ = resolver.records_for(item[1] for item in candidates)
    name_of = {path.resolve(): path.name for path in spec_files}
    for path, spec_id, spec_type, content in candidates:
        findings[name_of[path]].extend(
            _id_problems(spec_id, spec_type, owner.code, path, content, records_by_id.get(spec_id, ()), owner_dir)
        )
    return findings


def generate_legacy_ids(
    registry_path: Path,
    legacy_dir: Path,
    *,
    codes: list[str] | None = None,
) -> dict[str, int]:
    """R5: freeze each registered project's legacy-ID list from its CURRENT specs.

    An ID is legacy when the new-ID rules (grammar, own code, kind/type pairing,
    fleet uniqueness) would reject it today, so every existing spec validates
    clean afterwards.  Reads each registered project's specs; writes only
    ``<legacy_dir>/<CODE>.json``.
    """
    from dependency_registry import _expand_path, specs_dir_for_project

    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    rows = [row for row in registry.get("projects", []) if isinstance(row, dict)]
    problems = spec_id_grammar.validate_project_codes(rows)
    if problems:
        raise ValueError("registry codes invalid: " + "; ".join(problems))
    legacy_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for row in rows:
        code = row["code"]
        if codes is not None and code not in codes:
            continue
        project_specs = specs_dir_for_project(_expand_path(row["path"]))
        rejected: list[str] = []
        if project_specs is not None:
            resolver = DependencyRegistryResolver(project_specs, registry_path=registry_path, cache_seconds=0)
            files = [p for p in sorted(project_specs.glob("*.md")) if not p.name.startswith("_")]
            identities = [item for item in map(_read_spec_identity, files) if item is not None]
            records_by_id, _ = resolver.records_for(item[1] for item in identities)
            for path, spec_id, spec_type, content in identities:
                if _id_problems(spec_id, spec_type, code, path, content,
                                records_by_id.get(spec_id, ()), project_specs.resolve()):
                    rejected.append(spec_id)
        payload = {"schema_version": 1, "project_code": code, "ids": sorted(set(rejected))}
        (legacy_dir / f"{code}.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        counts[code] = len(payload["ids"])
    return counts


def parse_frontmatter_and_body(content: str) -> tuple[dict | None, str | None, list[str], int | None]:
    """Split a spec file's raw text into (frontmatter, body, errors, end_idx).

    Shared by ``validate_file`` (working-tree bytes) and SPEC-358's staged-index
    mode (``validate_staged``, index-blob bytes) so both read frontmatter and
    body identically instead of two independently drifting parsers.

    On error, ``fm``/``body``/``end_idx`` are ``None`` and ``errors`` is a
    single-item list matching ``validate_file``'s original early-return
    strings, so existing callers keep the exact same messages.
    """
    lines = content.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, None, ["missing opening frontmatter delimiter ('---')"], None

    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx is None:
        return None, None, ["missing closing frontmatter delimiter ('---')"], None

    fm_text = "\n".join(lines[1:end_idx])
    try:
        fm = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError as exc:
        return None, None, [f"invalid YAML frontmatter: {exc}"], None

    if not isinstance(fm, dict):
        return None, None, ["frontmatter must be a YAML mapping"], None

    body = "\n".join(lines[end_idx + 1:])
    return fm, body, [], end_idx


# ---------------------------------------------------------------------------
# SPEC-358 R1/R2/R5: shared static state-rationale validation.
#
# Reuses SPEC-357's parser/schema in ``lifecycle.py`` (``parse_state_rationale``,
# ``validate_state_rationale_mapping``, ``requires_state_rationale``,
# ``state_rationale_snapshots_equal``, ``terminal_statuses``,
# ``NONTERMINAL_LIFECYCLE_STATUSES_REQUIRING_TRIGGER``) rather than
# reimplementing them -- this module only adds the layer SPEC-357 explicitly
# deferred to SPEC-358: status/record cross-reference, snapshot equality
# against the referenced artifact, placeholder rejection, evidence-target
# resolution, path containment (R5), and the adoption severity matrix (R2).
# ---------------------------------------------------------------------------

# Literal strings copied verbatim from specs/_TEMPLATE.md's worked example.
# A spec that ships these unchanged has not actually written a rationale.
_STATE_RATIONALE_PLACEHOLDER_REASONS = {
    "why this specific status was chosen, not the enum's generic meaning.",
    # Documented generic enum-only reasons from lifecycle.derive_admission():
    # explaining the *mapping*, not the author's actual decision (SPEC-357 Problem).
    "explicitly planned for later",
    "draft specification",
    "all deterministic admission gates passed",
}
_STATE_RATIONALE_PLACEHOLDER_RECONSIDER = {
    "the concrete condition, decision, date, or review trigger that would change this status.",
}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_ANCHOR_SLUG_STRIP_RE = re.compile(r"[^\w\- ]")
_ANCHOR_SLUG_DASH_RE = re.compile(r"-+")


def _heading_slug(heading_text: str) -> str:
    """GitHub-style Markdown heading-to-anchor-slug (lowercase, dash-joined)."""
    slug = _ANCHOR_SLUG_STRIP_RE.sub("", heading_text.strip().lower())
    slug = slug.replace(" ", "-")
    return _ANCHOR_SLUG_DASH_RE.sub("-", slug).strip("-")


def resolve_markdown_anchor(text: str, anchor: str) -> bool:
    """R1/AC1: True if some Markdown heading in ``text`` slugifies to ``anchor``."""
    fenced = None
    seen = {}
    for line in text.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            marker = line.lstrip()[:3]
            if fenced is None:
                fenced = marker
            elif fenced == marker:
                fenced = None
            continue
        if fenced is not None:
            continue
        match = _HEADING_RE.match(line)
        if match:
            slug = _heading_slug(match.group(2))
            number = seen.get(slug, 0)
            seen[slug] = number + 1
            if (slug if number == 0 else f"{slug}-{number}") == anchor:
                return True
    return False


class PathEscapeError(ValueError):
    """R5: a locator/record path resolves outside its permitted root."""


def resolve_contained_path(root: Path, relative: str) -> Path:
    """R5: resolve ``relative`` under ``root``, refusing traversal/symlink escape.

    Normalizes and follows symlinks (``Path.resolve``) and then requires the
    real resolved path to be ``root`` itself or a real descendant of it.
    Raises :class:`PathEscapeError` otherwise -- never silently clamps.
    """
    root_real = Path(root).resolve()
    if not lifecycle.is_safe_relative_posix_path(relative):
        raise PathEscapeError(f"not a safe relative path: {relative!r}")
    candidate = root_real / relative
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(root_real)
    except ValueError:
        raise PathEscapeError(
            f"path escapes permitted root {root_real}: {relative!r} resolves to {resolved}"
        ) from None
    return resolved


def _state_rationale_placeholder_findings(mapping: dict) -> list[str]:
    findings = []
    reason = str(mapping.get("reason") or "").strip().lower()
    if reason in _STATE_RATIONALE_PLACEHOLDER_REASONS:
        findings.append(
            "state_rationale_placeholder_reason: reason is a template placeholder or a "
            "documented generic enum-only reason, not the actual decision"
        )
    reconsider = mapping.get("reconsider_when")
    if isinstance(reconsider, str) and reconsider.strip().lower() in _STATE_RATIONALE_PLACEHOLDER_RECONSIDER:
        findings.append(
            "state_rationale_placeholder_reconsider_when: reconsider_when is the template "
            "placeholder, not a concrete condition"
        )
    return findings


def validate_state_rationale_static(
    fm: dict,
    body: str,
    spec_file: Path,
    *,
    reports_root: Path | None = None,
    index_entries: list[dict] | None = None,
    read_text=None,
    report_legacy: bool = False,
    git_root: Path | None = None,
) -> list[str]:
    """SPEC-358 R1/AC1: static validation of the ``## State rationale`` section.

    ``read_text`` -- optional ``callable(Path) -> str``, used to resolve
    evidence-locator ``kind: file`` targets and the referenced artifact's
    JSON content. Defaults to a plain filesystem read. SPEC-358 R3's staged
    mode passes a reader bound to the Git index snapshot so this exact same
    function runs, unmodified, against staged bytes instead of working-tree
    bytes (single shared validation core, per R1).

    ``index_entries`` -- optional pre-fetched ``artifacts/index.json``
    ``entries`` list (also for staged mode, where the index itself may be an
    unmodified-but-tracked file). Defaults to ``spec_artifacts.read_index``
    (filesystem).

    Explicitly does **not** claim structural validity proves the reasoning is
    true (R1's own limit) -- a specific-but-false ``reason`` string still
    passes this function and remains a human/REVIEW concern.
    """
    if spec_file.name.startswith("_"):
        return []
    reader = read_text or (lambda path: Path(path).read_text(encoding="utf-8"))

    try:
        section = lifecycle.parse_state_rationale(body)
    except lifecycle.StateRationaleError as exc:
        return [f"state_rationale_malformed: {exc}"]

    if section is None:
        if not lifecycle.requires_state_rationale(fm):
            return []
        if isinstance(fm.get("template_version"), int) and fm["template_version"] >= 12:
            return ["state_rationale_required_missing: template version 12 requires a State rationale section"]
        # R2/Adoption modes: "only version/section opt-in is enforceable" for
        # a spec that has not opted in at all -- an absent section on a spec
        # that never adopted the contract is not itself a finding here; it is
        # a corpus-audit signal (LE2/R6 adoption counts, opt-in callers only).
        if report_legacy:
            return [
                "WARNING: state_rationale_legacy_missing: no '## State rationale' section "
                "(legacy; backfill required on next edit per SPEC-358 R2)"
            ]
        return []

    findings: list[str] = []
    try:
        mapping_errors = lifecycle.validate_state_rationale_mapping(section)
    except (TypeError, ValueError) as exc:
        mapping_errors = [f"invalid field types: {exc}"]
    for field in ("schema_version",):
        if type(section.get(field)) is not int:
            mapping_errors.append(f"{field} must be an integer")
    for locator in section.get("evidence", []) if isinstance(section.get("evidence"), list) else []:
        if isinstance(locator, dict):
            if any(not isinstance(value, str) or not value.strip() for value in locator.values()):
                mapping_errors.append("evidence locator fields must be nonblank strings")
    for error in mapping_errors:
        family = "state_rationale_schema"
        if error.startswith("reason "):
            family = "state_rationale_reason_invalid"
        elif error.startswith("reconsider_when "):
            family = "state_rationale_reconsider_required"
        findings.append(f"{family}: state_rationale_schema: {error}")
    if mapping_errors:
        # Missing/malformed fields make status/record cross-checks below
        # meaningless (e.g. no 'status' key at all) -- report the schema
        # findings alone rather than cascading confusing secondary errors.
        findings.extend(_state_rationale_placeholder_findings(section))
        return findings
    findings.extend(_state_rationale_placeholder_findings(section))

    fm_status = fm.get("status")
    section_status = section.get("status")
    if section_status != fm_status:
        findings.append(
            f"state_rationale_status_mismatch: section status {section_status!r} does not "
            f"match frontmatter status {fm_status!r} (R1: status binds to stored lifecycle "
            "value, never derived run_state)"
        )

    project_root = spec_file.parent.parent if spec_file.parent.name == "specs" else spec_file.parent
    evidence = section.get("evidence")
    if isinstance(evidence, list):
        for index, entry in enumerate(evidence):
            if entry.get("project") or entry.get("kind") == "url":
                findings.append(f"WARNING: state_rationale_unverified_external: evidence[{index}] availability was not checked")
                continue
            kind = entry.get("kind")
            raw_path = str(entry.get("path", ""))
            permitted_root = project_root
            if kind == "spec":
                candidates = []
                for candidate in sorted(spec_file.parent.glob("*.md")):
                    try:
                        candidate_fm, _, _, _ = parse_frontmatter_and_body(reader(candidate))
                        if candidate_fm and candidate_fm.get("id") == entry["id"]:
                            candidates.append(candidate)
                    except (OSError, KeyError):
                        pass
                if len(candidates) != 1:
                    findings.append(f"state_rationale_broken_evidence_link: evidence[{index}] spec {entry['id']!r} must resolve uniquely")
                    continue
                raw_path = candidates[0].relative_to(project_root).as_posix()
            elif kind == "artifact":
                if not lifecycle.is_safe_relative_posix_path(str(entry["spec"])) or "/" in str(entry["spec"]):
                    findings.append(f"state_rationale_evidence_path_escape: evidence[{index}] invalid artifact owner")
                    continue
                try:
                    local_reports = reports_root or resolve_contained_path(project_root, "reports")
                    permitted_root = resolve_contained_path(local_reports, str(entry["spec"]))
                    source_index = json.loads(reader(resolve_contained_path(permitted_root, "artifacts/index.json")))
                    indexed = source_index.get("entries", []) if isinstance(source_index, dict) else []
                    if not any(isinstance(item, dict) and item.get("path") == raw_path for item in indexed):
                        raise ValueError("target artifact is not indexed")
                except (OSError, KeyError, ValueError, TypeError):
                    findings.append(f"state_rationale_broken_evidence_link: evidence[{index}] artifact is not indexed in this snapshot")
                    continue
            elif kind == "git":
                repository = git_root or project_root
                if _run_git(repository, ["rev-parse", "--git-dir"]).returncode:
                    findings.append(f"WARNING: state_rationale_unverified_external: evidence[{index}] Git repository is unavailable")
                elif (_run_git(repository, ["cat-file", "-e", entry["commit"] + "^{commit}"]).returncode
                      or _run_git(repository, ["cat-file", "-t", entry["commit"] + ":" + raw_path]).stdout.strip() != "blob"):
                    findings.append(f"state_rationale_broken_evidence_link: evidence[{index}] Git commit/file does not exist locally")
                continue
            try:
                target = resolve_contained_path(permitted_root, raw_path)
            except PathEscapeError as exc:
                findings.append(f"state_rationale_evidence_path_escape: evidence[{index}]: {exc}")
                continue
            try:
                text = reader(target)
            except UnicodeDecodeError:
                # Binary local evidence is valid; only heading locators need text.
                text = ""
            except (OSError, KeyError):
                findings.append(
                    f"state_rationale_broken_evidence_link: evidence[{index}] file not found "
                    f"in this snapshot: {raw_path}"
                )
                continue
            anchor = entry.get("anchor")
            if anchor and not resolve_markdown_anchor(text, str(anchor)):
                findings.append(
                    f"state_rationale_broken_evidence_anchor: evidence[{index}] anchor "
                    f"{anchor!r} not found in {raw_path}"
                )

    record = section.get("record")
    if isinstance(record, str) and record.startswith("artifacts/"):
        spec_id = str(fm.get("id") or "")
        try:
            root = reports_root if reports_root is not None else resolve_contained_path(project_root, "reports")
            owner_root = resolve_contained_path(root, spec_id)
            artifact_root = resolve_contained_path(owner_root, "artifacts")
        except PathEscapeError as exc:
            return findings + [f"state_rationale_record_path_escape: {exc}"]
        try:
            index_file = resolve_contained_path(root, f"{spec_id}/artifacts/index.json")
            if index_entries is not None:
                entries = index_entries
            else:
                data = json.loads(reader(index_file))
                if (not isinstance(data, dict) or type(data.get("schema_version")) is not int or data.get("schema_version") != 1
                        or data.get("spec_id") != spec_id or not isinstance(data.get("entries"), list)
                        or any(not isinstance(item, dict) for item in data["entries"])):
                    raise ValueError("invalid index schema, owner or entries")
                entries = data["entries"]
        except (OSError, KeyError):
            entries = []
        except (ValueError, TypeError) as exc:
            return findings + [f"state_rationale_index_malformed: {exc}"]
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            return findings + ["state_rationale_index_malformed: entries must be a list of mappings"]
        matching = [entry for entry in entries if entry.get("path") == record]
        if len(matching) > 1:
            findings.append("state_rationale_index_malformed: selected record has duplicate index entries")
        if not matching:
            findings.append(
                f"state_rationale_record_not_indexed: record {record!r} is not listed in "
                f"{spec_id}'s artifacts/index.json"
            )
        else:
            entry = matching[0]
            if entry.get("type") not in {"decision", "status-transition"}:
                findings.append(
                    f"state_rationale_record_wrong_type: indexed type {entry.get('type')!r} "
                    "is not a decision or status-transition record"
                )
            try:
                artifact_path = resolve_contained_path(
                    artifact_root, record.split("/", 1)[1]
                )
            except PathEscapeError as exc:
                findings.append(f"state_rationale_record_path_escape: {exc}")
                artifact_path = None
            if artifact_path is not None:
                try:
                    raw_content = reader(artifact_path)
                    content = json.loads(raw_content)
                except (OSError, KeyError, ValueError):
                    findings.append(f"state_rationale_record_unreadable: cannot read/parse {record}")
                else:
                    if not isinstance(content, dict) or content.get("spec_id") != spec_id or content.get("kind") != "spec_artifact":
                        findings.append("state_rationale_record_wrong_owner: selected record identity does not match this spec")
                    if not isinstance(content, dict) or content.get("type") != entry.get("type"):
                        findings.append("state_rationale_record_wrong_type: record type disagrees with index")
                    stored_snapshot = content.get("state_rationale") if isinstance(content, dict) else None
                    if not isinstance(stored_snapshot, dict):
                        findings.append("state_rationale_stale_snapshot: selected record has no rationale snapshot")
                    if isinstance(stored_snapshot, dict):
                        if not lifecycle.state_rationale_snapshots_equal(section, stored_snapshot):
                            findings.append(
                                f"state_rationale_stale_snapshot: {record}'s state_rationale "
                                "content does not match the current '## State rationale' section"
                            )
                        to_status = content.get("to") if isinstance(content, dict) else None
                        if content.get("type") == "status-transition" and to_status != section_status:
                            findings.append(
                                f"state_rationale_transition_target_mismatch: {record}'s "
                                f"transition target {to_status!r} does not equal section "
                                f"status {section_status!r}"
                            )

    return findings


def state_rationale_adoption_findings(
    fm: dict,
    body: str,
    *,
    baseline_fm: dict | None = None,
    baseline_body: str | None = None,
    is_new: bool | None = None,
    baseline_available: bool = True,
    bytes_changed: bool | None = None,
    strict: bool = False,
) -> list[str]:
    """SPEC-358 R2/AC2: the single documented severity/adoption matrix.

    ``baseline_fm``/``baseline_body`` are HEAD's frontmatter/body, or ``None``
    when the spec is absent from HEAD (new) or no baseline is available at
    all (``is_new`` disambiguates the two: pass it explicitly when the caller
    knows there is simply no Git baseline available, e.g. file/directory mode
    without Git, so an existing spec is not misreported as "new").

    ``baseline_available=False`` -- no Git repository or explicit baseline
    snapshot at all (e.g. plain ``validate_file``/``validate_directory``
    callers with no ``--baseline``). Per R2/the Adoption modes section: only
    version/section opt-in is enforceable in that mode; next-edit adoption
    ("this changed legacy spec needs backfill") is never claimed, since
    "changed relative to what?" has no answer without Git. A present,
    opted-in section still has its record requirement enforced -- that is
    the currently declared contract, not a legacy-adoption judgment.
    """
    if not fm.get("id") or not lifecycle.requires_state_rationale(fm):
        return []

    if not baseline_available:
        # R3/Adoption modes: "only version/section opt-in is enforceable...
        # report baseline_unavailable, never pretend to have checked 'next
        # edit' adoption." The baseline_unavailable marker itself belongs in
        # the caller's JSON envelope (R3), not as a per-spec finding emitted
        # on every validate_file() call -- so a spec that never opted in
        # (no template_version >= 12, no section) produces no finding at all
        # here. A spec that *did* opt in still gets its record requirement
        # enforced, since that is the currently declared contract, not a
        # legacy-adoption judgment.
        try:
            section = lifecycle.parse_state_rationale(body)
        except lifecycle.StateRationaleError:
            section = None
        if section is None:
            if strict or (isinstance(fm.get("template_version"), int) and fm["template_version"] >= 12):
                return ["state_rationale_required_missing: current state requires a shaped rationale"]
            return ["WARNING: state_rationale_legacy_missing: baseline_unavailable; next-edit adoption was not checked"]
        findings = []
        if section.get("record") is None and (strict or fm.get("status") != "draft"):
            findings.append(
                f"state_rationale_record_required: status {fm.get('status')!r} requires an "
                "indexed record, not record: null (R2)"
            )
        elif section.get("record") is None:
            findings.append("WARNING: state_rationale_record_pending: draft record may be authored before promotion")
        return findings

    def _try_parse(text: str | None) -> dict | None:
        if text is None:
            return None
        try:
            return lifecycle.parse_state_rationale(text)
        except lifecycle.StateRationaleError:
            return None  # already reported by validate_state_rationale_static

    section = _try_parse(body)
    baseline_section = _try_parse(baseline_body)

    def _opted_in(frontmatter: dict, parsed_section: dict | None) -> bool:
        template_version = frontmatter.get("template_version")
        return (isinstance(template_version, int) and template_version >= 12) or parsed_section is not None

    opted_in = _opted_in(fm, section)
    if is_new is None:
        is_new = baseline_fm is None

    findings: list[str] = []

    if baseline_fm is not None and not is_new:
        baseline_opted_in = _opted_in(baseline_fm, baseline_section)
        if baseline_opted_in and not opted_in:
            findings.append(
                "state_rationale_adoption_regressed: HEAD already has template_version >= 12 "
                "or a '## State rationale' section; removing/lowering it is not permitted"
            )
        base_tv, cur_tv = baseline_fm.get("template_version"), fm.get("template_version")
        if baseline_opted_in and isinstance(base_tv, int) and isinstance(cur_tv, int) and cur_tv < base_tv:
            findings.append(
                f"state_rationale_adoption_regressed: template_version lowered from "
                f"{base_tv} to {cur_tv} cannot bypass an already-adopted contract"
            )

    status = fm.get("status")

    if is_new:
        # A spec absent from HEAD is new regardless of its claimed template_version.
        if section is None:
            findings.append(
                "state_rationale_required_missing: new spec has no '## State rationale' section"
            )
        elif section.get("record") is None:
            if status == "draft":
                findings.append(
                    "WARNING: state_rationale_record_pending: new draft spec has a shaped "
                    "rationale but record is still null; a record is required before "
                    "admission to planned/ready (R2)"
                )
            else:
                findings.append(
                    f"state_rationale_record_required: new spec with status {status!r} "
                    "requires an indexed record, not record: null (R2: new planned/ready/"
                    "in_progress/blocked/terminal states all require a matching record)"
                )
        return findings

    changed = bytes_changed if bytes_changed is not None else baseline_fm != fm or baseline_body != body
    baseline_status = baseline_fm.get("status") if baseline_fm else None
    was_terminal = baseline_status in lifecycle.terminal_statuses() if baseline_fm else False

    if not opted_in:
        if not changed:
            return [
                "WARNING: state_rationale_legacy_missing: unchanged pre-adoption spec, no "
                "section (legacy; backfill on next edit per R2)"
            ]
        if was_terminal and status == baseline_status and baseline_body == body:
            # Metadata-only edit to an already-terminal legacy spec: R2 says
            # this must not fabricate a past decision -- stays exempt/warning.
            return [
                "WARNING: state_rationale_legacy_missing: metadata-only edit to an "
                "already-terminal legacy spec (no fabricated history required, R2)"
            ]
        findings.append(
            "state_rationale_adoption_required: this changed legacy spec has no "
            "'## State rationale' section; R2 requires backfill on the next edit of any "
            "changed nonterminal-or-newly-terminal legacy spec (a new terminal transition "
            "is not a grandfathering escape)"
        )
        return findings

    if section is None:
        findings.append(
            "state_rationale_required_missing: changed spec has no '## State rationale' section"
        )
        return findings
    if section.get("record") is None and status != "draft":
        findings.append(
            f"state_rationale_record_required: status {status!r} requires an indexed record, "
            "not record: null (R2)"
        )
    return findings


def _blocker_evidence_warnings(fm: dict, spec_file: Path) -> list[str]:
    """BUG-NS-KIT-142 R7: warn (never fail) when a blocked spec's evidence is not a retained file."""
    raw = fm.get("blocker_evidence")
    if not isinstance(raw, str) or not raw.strip():
        return []  # validate_blocked already reports a missing field
    ref = Path(raw.strip())
    if not ref.is_absolute() and ".." not in ref.parts:
        if (Path(spec_file).resolve().parent.parent / ref).is_file():
            return []
    return [f"WARNING: blocker_evidence_unresolved: blocker_evidence {raw.strip()!r} is not an existing "
            "install-relative file; unblock_spec prepare will refuse it"]


def validate_attested_evidence(fm: dict, body: str, spec_file: Path, *, require_approval: bool = False,
                               previous_frontmatter: dict | None = None) -> list[str]:
    """SPEC281 declaration/approval findings against caller-selected exact spec bytes.

    Staged validation calls this on its inert captured snapshot, so neither the
    working spec nor a working-tree approval can substitute for staged input.
    Runtime dispatch must separately select the trusted parent approval root.
    """
    previous = previous_frontmatter or {}
    changed_after_ready = (previous.get('status') not in (None, 'draft', 'planned')
        and ('attested_evidence' in previous or 'attested_evidence' in fm)
        and previous.get('attested_evidence', []) != fm.get('attested_evidence', []))
    if 'attested_evidence' not in fm and not changed_after_ready:
        return []
    from spec_frontmatter import normalize_attested_evidence, attested_evidence_sha256, AttestedEvidenceError
    from spec_artifacts import find_attested_evidence_approval, reports_root_for_spec_path, ArtifactError
    try:
        rows = normalize_attested_evidence(fm, body)
        if not rows and not changed_after_ready:
            return []
        if rows:
            from verification_report import _contained_retained_path, attested_artifact_is_test_evidence
            kit_root = Path(spec_file).parent.parent if Path(spec_file).parent.name == 'specs' else Path(spec_file).parent
            artifact_root = kit_root.parent if kit_root.name in ('.nightshift', 'canonical') else kit_root
            for row in rows:
                contained = _contained_retained_path(artifact_root, row['artifact'])
                if contained is None:
                    raise AttestedEvidenceError('attestation_declaration_invalid',
                        'attested artifact must be contained and cannot traverse symlinks')
                artifact = contained[1]
                if not artifact.exists():
                    continue  # declarations may precede the required capture
                if not artifact.is_file():
                    raise AttestedEvidenceError('attestation_declaration_invalid', 'attested artifact must be a regular file')
                try:
                    contents = artifact.read_bytes()
                except OSError as error:
                    raise AttestedEvidenceError('attestation_declaration_invalid', 'attested artifact is unreadable') from error
                if attested_artifact_is_test_evidence(contents):
                    raise AttestedEvidenceError('attested_test_evidence', 'test-result content cannot be attested')
        if require_approval or changed_after_ready or fm.get('status') not in ('draft', 'planned'):
            find_attested_evidence_approval(reports_root_for_spec_path(Path(spec_file)),
                fm.get('id'), attested_evidence_sha256(rows))
    except AttestedEvidenceError as error:
        return [error.reason + ': ' + error.detail]
    except (ArtifactError, OSError, ValueError, TypeError):
        return ['attestation_approval_mismatch: exact indexed owner approval unavailable']
    return []


def validate_file(spec_file: Path, config_path: Path | None = None, all_specs: list[dict] | None = None, *, check_adoption: bool = True, base_revision: str = "HEAD", git_root: Path | None = None, prove_source_context=None, project_policy=None, dependency_resolver=None) -> list:
    """Return a list of error/warning strings for spec_file, or [] if valid.

    Items prefixed 'WARNING: ' are non-fatal — they appear in output but do not
    set a non-zero exit code. All other items are errors.

    ``config_path`` — explicit path to the project's ``config.yaml``.  When
    omitted, the validator looks for ``config.yaml`` two directories above the
    spec file (i.e. ``spec_file.parent.parent / "config.yaml"``), which is the
    standard Nightshift layout (``.nightshift/specs/<SPEC>.md`` → ``.nightshift/
    config.yaml``).  Pass an explicit path in tests to stay deterministic.
    """
    errors = []
    # SPEC300 edit validation is distinct from trusted-ref waiver sourcing.
    project = spec_file.parent.parent.parent
    register = project / '.nightshift' / 'known-flaky.yaml'
    if register.exists() or register.is_symlink():
        from known_flaky import validate_worktree
        result = validate_worktree(project)
        errors.extend('known_flaky: ' + finding for finding in result['errors'])
        errors.extend('WARNING: known_flaky: ' + finding for finding in result['warnings'])

    # Resolve config_path for the kit_version gate (R1/R3).
    if config_path is None:
        config_path = spec_file.parent.parent / "config.yaml"

    try:
        content = spec_file.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        return [f"cannot read file: {exc}"]

    fm, body, parse_errors, end_idx = parse_frontmatter_and_body(content)
    if parse_errors:
        return parse_errors
    errors.extend(spec_frontmatter.risk_tier_field_findings(fm))
    errors.extend(validate_project_spec_rules(fm, body, spec_file, config_path=config_path,
        policy_bundle=project_policy, source_context=prove_source_context, check_adoption=check_adoption,
        base_revision=base_revision, current_content=content))
    lines = content.split("\n")
    fm_text = "\n".join(lines[1:end_idx])
    first_h1 = None
    for line in body.split("\n"):
        if line.startswith("# "):
            first_h1 = line[2:].strip()
            break
    if first_h1 is None:
        errors.append("missing body H1 title ('# ...'); board cards need a display title")
    elif first_h1.lower() == "block reason":
        errors.append(
            "first body H1 is 'Block Reason', so the board title will be wrong; "
            "put the real spec title first and use '## Block Reason' for blocker details"
        )

    # SPEC-163: a full brief is opt-in for material REVIEW cases.  It is stored
    # in the existing QUESTIONS document, while the source spec only keeps the
    # resolved constraint and a backlink.
    if str(fm.get("type", "")).lower() == "questions" or _DECISION_BRIEF_HEADING.search(body):
        project_root = spec_file.parent.parent if spec_file.parent.name == "specs" else spec_file.parent
        errors.extend(validate_decision_briefs(body, project_root))
    errors.extend(validate_report_action_log(body))
    errors.extend(validate_reuse_gate(body))
    errors.extend(validate_ac_amendments(content, spec_file))
    errors.extend(validate_ac_amendment_unapplied(content))
    from ac_review import readback_lint_findings
    errors.extend(readback_lint_findings(fm, body))
    from verification_report import required_external_input_findings
    errors.extend(required_external_input_findings(fm))
    errors.extend(validate_attested_evidence(fm, body, spec_file))
    errors.extend(validate_scope(fm))
    errors.extend(validate_scope_amendments(body, fm, exists=scope_amendment_exists(spec_file, git_root)))
    errors.extend(validate_resolved_blocker_fields(fm))
    # BUG-NS-KIT-100 R1/R2: the type registry and dependency existence, in file and directory mode.
    type_finding = spec_type_registry_finding(fm, load_spec_type_registry())
    if type_finding:
        errors.append(type_finding)
    corpus = all_specs if all_specs is not None else _load_directory_frontmatters(spec_file.parent)
    if dependency_resolver is None:
        dependency_resolver = DependencyRegistryResolver(spec_file.parent, cache_seconds=math.inf)
    errors.extend(dependency_existence_findings(fm, corpus, resolver=dependency_resolver, body=body))
    # SPEC-NS-KIT-352: superseded_by and dependents of superseded specs. A baseline is read only
    # for a spec that carries the pointer or is superseded (the change-sensitive severity branch).
    if spec_frontmatter.SUPERSEDED_BY_FIELD in fm or fm.get("status") == "superseded":
        superseded_base, superseded_base_available = _superseded_by_baseline(
            spec_file, base_revision, prove_source_context)
    else:
        superseded_base, superseded_base_available = None, False
    errors.extend(superseded_by_findings(fm, corpus, resolver=dependency_resolver, baseline_fm=superseded_base,
                                         baseline_available=superseded_base_available))
    # SPEC-NS-KIT-302: severity is part of the existing consumer contract.
    # Explicit corpora (especially staged index and baseline) stay authoritative;
    # the standalone file CLI deliberately reads its sibling corpus for W4.
    import formal_coherence_check
    errors.extend(formal_coherence_check.findings(
        fm, corpus,
        flow_types=_NFRS_REQUIRED_TYPES,
        has_prerequisite=resolve_markdown_anchor(body, "formal-verification-prerequisite")))
    # SPEC-419: the project's spec_metadata policy (version first; tags share it), same severity convention.
    errors.extend(spec_frontmatter.spec_metadata_findings(
        fm, spec_frontmatter.load_spec_metadata_policy(config_path)))
    # R8: a ready code spec with neither scope: nor touches: silently gets
    # the project-root default — surface that as a warning, never an error,
    # so historical specs are not retroactively required to declare either.
    if (
        fm.get("status") == "ready"
        and str(fm.get("type", "")).lower() in {"feature", "bugfix", "refactor"}
        and fm.get("scope") is None
        and not fm.get("touches")
    ):
        errors.append(
            "WARNING: no scope: or touches: declared; the project-root default write scope will apply"
        )

    # Required fields
    if "id" not in fm:
        errors.append("missing required field: id")
    if "status" not in fm:
        errors.append("missing required field: status")
    else:
        status = fm["status"]
        if not isinstance(status, str):
            errors.append(f"status must be a string, got {type(status).__name__!r}")
        else:
            status_error = status_error_for_spec(fm, status)
            if status_error:
                errors.append(status_error)
            if status == "planning":
                target, result = migrate_legacy_planning(fm)
                if target:
                    errors.append(
                        f"legacy status 'planning' must migrate deterministically to '{target}'"
                    )
                else:
                    errors.append(
                        "legacy status 'planning' requires REVIEW: " + "; ".join(result.findings)
                    )
            errors.extend(validate_blocked(fm))
            if status == "blocked":
                errors.extend(_blocker_evidence_warnings(fm, spec_file))

    canonical = Path(__file__).resolve().parent
    manifest_path = canonical / "release-manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text())
            errors.extend(release_handoff.validate_spec_handoff(fm, canonical, manifest))
        except (json.JSONDecodeError, OSError):
            errors.append("release handoff validation could not read canonical manifest")

    # A done spec must have all checkboxes checked in Requirements and
    # Acceptance Criteria sections — unchecked boxes in those sections mean
    # requirements or ACs were never completed. Other sections (e.g. Live
    # Execution Checklist) may legitimately have open items post-merge.
    if fm.get("status") == "done":
        _checked_sections = {
            "## Requirements": "Requirements",
            "## Acceptance Criteria": "Acceptance Criteria",
        }
        _current_section = None
        _unchecked_findings = []
        for line_number, line in enumerate(lines[end_idx + 1:], start=end_idx + 2):
            if line.startswith("## "):
                _current_section = _checked_sections.get(line.strip())
            elif _current_section and re.match(r"^\s*- \[ \]", line):
                _unchecked_findings.append({
                    "line": line_number,
                    "section": _current_section,
                    "text": line.strip(),
                })
        _disposition = _historical_checkbox_disposition(spec_file, _unchecked_findings)
        if _disposition:
            errors.append(
                "WARNING: historical checkbox/status residual documented in "
                f"{_HISTORICAL_CHECKBOX_DISPOSITIONS}: {_disposition} "
                f"({len(_unchecked_findings)} unchecked item(s)); "
                "implementation status is not inferred"
            )
        else:
            for _finding in _unchecked_findings:
                errors.append(
                    f"{spec_file}:{_finding['line']}: status is 'done' but has an unchecked "
                    f"checkbox in {_finding['section']}: {_finding['text']}"
                )
    historical_done = False
    if fm.get('status') == 'done':
        # Actual captured baseline, not a declaration-controlled exemption.
        if prove_source_context is not None and isinstance(prove_source_context.revision, str):
            prior = subprocess.run(['git', '-C', str(prove_source_context.repository), 'show',
                prove_source_context.revision + ':' + prove_source_context.spec_path], capture_output=True, text=True)
            old_text = prior.stdout if prior.returncode == 0 else None
        else:
            old_text, _ = _working_baseline(spec_file, base_revision)
        old_fm = parse_frontmatter_and_body(old_text)[0] if old_text is not None else None
        historical_done = isinstance(old_fm, dict) and old_fm.get('status') == 'done'
    errors.extend(validate_real_use_evidence(fm, lines[end_idx + 1:], spec_file, all_specs,
        prove_source_context=prove_source_context, historical_done=historical_done))

    # SPEC-358 R1: static state-rationale validation runs in file mode too
    # (previously only reachable indirectly through directory mode).
    errors.extend(validate_state_rationale_static(fm, body, spec_file, git_root=git_root))
    if check_adoption and not spec_file.name.startswith("_"):
        baseline = _working_baseline(spec_file, base_revision)
        base_text, available = baseline
        base_fm, base_body, _, _ = parse_frontmatter_and_body(base_text) if base_text is not None else (None, None, [], None)
        from ac_literal_pins import findings as ac_pin_findings
        from le_contract import findings as format_findings
        errors.extend(format_findings(fm, body, baseline_body=base_body, baseline_status=base_fm.get('status') if base_fm else None, baseline_frontmatter=base_fm))
        errors.extend(ac_pin_findings(fm, body, baseline_body=base_body,
            baseline_status=base_fm.get('status') if base_fm else None))
        errors.extend(item for item in validate_attested_evidence(fm, body, spec_file,
            previous_frontmatter=base_fm) if item not in errors)
        errors.extend(state_rationale_adoption_findings(
            fm, body, baseline_fm=base_fm, baseline_body=base_body,
            baseline_available=available, is_new=available and base_text is None,
            bytes_changed=base_text != content,
        ))

    # SPEC-358 R1: single-file validation now also executes the artifact
    # directory sweep (SPEC-291 R6) that previously only ran in
    # validate_directory(). A spec with no artifacts/ directory still
    # produces no findings (SPEC-291 R7: absence is never a finding).
    if fm.get("id"):
        try:
            install_root = spec_file.parent.parent if spec_file.parent.name == "specs" else spec_file.parent
            checked_reports = resolve_contained_path(install_root, "reports")
            resolve_contained_path(checked_reports, str(fm["id"]) + "/artifacts")
        except PathEscapeError as exc:
            errors.append(f"state_rationale_record_path_escape: {exc}")
        else:
            errors.extend(spec_artifacts.validate_artifact_index(checked_reports, str(fm["id"])))

    attachments = fm.get("attachments")
    if attachments is not None:
        if not isinstance(attachments, list):
            errors.append("attachments must be a list of mappings")
        else:
            for idx, item in enumerate(attachments):
                prefix = f"attachments[{idx}]"
                if not isinstance(item, dict):
                    errors.append(f"{prefix} must be a mapping")
                    continue
                path = item.get("path")
                description = item.get("description")
                if not isinstance(path, str) or not path.strip():
                    errors.append(f"{prefix}.path is required and must be a non-empty string")
                if not isinstance(description, str) or not description.strip():
                    errors.append(f"{prefix}.description is required and must be a non-empty string")
                for optional_key in ("kind", "role"):
                    value = item.get(optional_key)
                    if value is not None and not isinstance(value, str):
                        errors.append(f"{prefix}.{optional_key} must be a string when present")

    # Shared fields used by SPEC-065 and SPEC-066 checks below
    _spec_type = str(fm.get("type", "")).lower()
    _spec_status = str(fm.get("status", "")).lower()
    _spec_id = str(fm.get("id", ""))
    _is_nfr = _spec_id.startswith("NFR-") or _spec_type == "nfr"

    # SPEC-236: ordinary specs intentionally have no synthetic parentage.  A
    # newly-created follow-up opts into this compact, auditable backlink; its
    # lineage evidence stays in the ignored metrics surface rather than being
    # copied into mutable spec prose.
    followup = fm.get("followup")
    if followup is not None:
        if not isinstance(followup, dict):
            errors.append("followup must be a mapping")
        else:
            allowed = {"source_spec_id", "lineage_record", "outcome"}
            for key in sorted(set(followup) - allowed):
                errors.append(f"followup.{key} is not allowed")
            source_id = followup.get("source_spec_id")
            if not isinstance(source_id, str) or not source_id.strip():
                errors.append("followup.source_spec_id must be a non-empty string")
            elif source_id == _spec_id:
                errors.append("followup.source_spec_id may not self-reference")
            else:
                corpus = all_specs if all_specs is not None else _load_directory_frontmatters(spec_file.parent)
                if source_id not in {str(candidate.get("id", "")) for candidate in corpus}:
                    # SPEC-382 R1: name the id that broke, not just the check
                    # that fired -- a staged deletion/rename of that spec is
                    # what causes this, and this spec (the untouched
                    # referencing one) is already named by the caller's
                    # results-dict key.
                    errors.append(f"followup.source_spec_id does not resolve: {source_id}")
            reference = followup.get("lineage_record")
            if not isinstance(reference, str) or not reference.strip():
                errors.append("followup.lineage_record must be a non-empty relative path")
            elif reference.startswith(("/", "~")) or ".." in Path(reference).parts or "://" in reference:
                errors.append("followup.lineage_record must be a safe relative path")
            outcome = followup.get("outcome")
            if outcome != "created":
                errors.append("followup.outcome must be 'created' when a child spec exists")

    # SPEC-210 — absence is counted as ``unclassified`` by the derived summary,
    # never made a validation error or an implicit promotion refusal. A declared
    # malformed gap is surfaced early.
    if _spec_status == "draft":
        gap = fm.get("promotion_gap")
        if gap is not None and not isinstance(gap, dict):
            errors.append("promotion_gap must be a mapping with kind and reason")
        elif isinstance(gap, dict):
            kind = gap.get("kind")
            reason = gap.get("reason")
            if kind not in PROMOTION_GAP_KINDS:
                errors.append("promotion_gap kind must be one of: " + ", ".join(sorted(PROMOTION_GAP_KINDS)))
            if not isinstance(reason, str) or not reason.strip():
                errors.append(f"promotion_gap {kind} requires a non-empty reason")
            if kind == "awaiting_upstream_spec" and not str(gap.get("upstream_spec", "")).strip():
                errors.append("promotion_gap awaiting_upstream_spec requires upstream_spec")

    # SPEC-140: the declaration must be truthful when a mechanically matching
    # active NFR exists. Drafts stay authorable (warning); ready+ is a gate.
    if not _is_nfr and _spec_status in {"draft", "ready", "in_progress", "blocked"}:
        corpus = all_specs if all_specs is not None else _load_directory_frontmatters(spec_file.parent)
        active_nfrs = [
            candidate for candidate in corpus
            if is_nfr_family(candidate) and str(candidate.get("status", "")).lower() == "active"
        ]
        for nfr in active_nfrs:
            reasons = nfr_match_reasons(fm, nfr)
            if reasons and not nfr_is_bound_or_waived(fm, nfr):
                message = (
                    f"NFR reconciliation required: {_spec_id} matches {nfr.get('id')} "
                    f"via {', '.join(reasons)} but neither binds nor waives it"
                )
                errors.append(f"WARNING: {message}" if _spec_status == "draft" else message)

    waivers = fm.get("nfr_waivers")
    if waivers is not None:
        if not isinstance(waivers, list):
            errors.append("nfr_waivers must be a list of mappings")
        else:
            for index, waiver in enumerate(waivers):
                prefix = f"nfr_waivers[{index}]"
                if not isinstance(waiver, dict):
                    errors.append(f"{prefix} must be a mapping")
                    continue
                if not isinstance(waiver.get("id"), str) or not waiver["id"].strip():
                    errors.append(f"{prefix}.id is required and must be a non-empty string")
                if not isinstance(waiver.get("reason"), str) or not waiver["reason"].strip():
                    errors.append(f"{prefix}.reason is required and must be a non-empty string")

    # SPEC-NS-KIT-271 R5: optional planning references to accepted known
    # limitations. Shape only; currency against the trusted catalog is the
    # 'known_limitations_ctl.py plans' review (stale references stay visible).
    limitation_refs = fm.get("known_limitations")
    if limitation_refs is not None:
        try:
            from known_limitations import plan_reference_errors
        except ImportError:
            errors.append("known_limitations declared but the known_limitations module is unavailable")
        else:
            errors.extend(plan_reference_errors(limitation_refs))

    # SPEC-307 R1: optional `execution:` model-override declaration. Absent
    # means "parent default" — no error. When present, only `worker_model`/
    # `verifier_model` are recognized, each a non-empty string; anything else
    # (unknown key or non-string value) is a WARN at draft and an ERROR at
    # ready+, matching the nfrs/promotion_gap severity-by-status pattern above.
    execution = fm.get("execution")
    if execution is not None:
        if not isinstance(execution, dict):
            message = "execution must be a mapping with worker_model and/or verifier_model"
            errors.append(f"WARNING: {message}" if _spec_status == "draft" else message)
        else:
            for key, value in execution.items():
                if key not in {"worker_model", "verifier_model"}:
                    message = f"execution has unknown key: {key!r} (only worker_model, verifier_model are recognized)"
                    errors.append(f"WARNING: {message}" if _spec_status == "draft" else message)
                elif not isinstance(value, str) or not value.strip():
                    message = f"execution.{key} must be a non-empty string"
                    errors.append(f"WARNING: {message}" if _spec_status == "draft" else message)

    # SPEC-065: nfrs: field required for feature/bugfix/refactor specs
    if _spec_type in _NFRS_REQUIRED_TYPES and "nfrs" not in fm:
        if _spec_status == "ready":
            errors.append(
                "missing required field: nfrs — feature/bugfix/refactor specs must declare "
                "nfrs: [] (reviewed, none apply) or list applicable NFR IDs before status: ready"
            )
        elif _spec_status == "draft":
            errors.append(
                "WARNING: missing nfrs field — add nfrs: [] or applicable NFR IDs "
                "before promoting to status: ready"
            )

    # SPEC-066: scope_tags: must be a list of strings when present on NFR-family specs
    scope_tags = fm.get("scope_tags")
    if scope_tags is not None and _is_nfr:
        if not isinstance(scope_tags, list):
            errors.append("scope_tags must be a list of strings")
        else:
            for _i, _tag in enumerate(scope_tags):
                if not isinstance(_tag, str):
                    errors.append(
                        f"scope_tags[{_i}] must be a string, got {type(_tag).__name__!r}"
                    )

    # SPEC-290: transfer_refusal, when present, must be a non-empty scalar
    # string — same shape as block_reason. No closed schema requires this
    # field at all; this only guards its shape when a writer sets it.
    transfer_refusal = fm.get("transfer_refusal")
    if transfer_refusal is not None:
        if not isinstance(transfer_refusal, str) or not transfer_refusal.strip():
            errors.append(
                "transfer_refusal must be a non-empty string when present "
                "— clear it by removing the field, not by setting it to ''"
            )

    # SPEC-071 (R9 b/c/d/e/f): portable path-variable hygiene over the WHOLE file
    # (frontmatter + prose). Code fences/spans are skipped by the detectors.
    # (d) Unquoted {{ }} frontmatter values.
    for line in _detect_unquoted_yaml_token(fm_text):
        errors.append(
            f"unquoted {{{{ }}}} token in frontmatter value: {line!r} "
            "— wrap path-var tokens in quotes"
        )
    # (e) Unknown template tokens (not a known UPPER path-var or lower prompt var).
    for tok in _detect_unknown_tokens(content):
        errors.append(
            f"unknown template token {tok} — expected a known path-var "
            f"({', '.join(sorted(_ANCHOR_NAMES))}) or a lower_snake prompt var "
            "(escape a literal in a code span)"
        )
    # (f) `..` traversal past PROJECT_ROOT.
    for tok in _detect_traversal(content):
        errors.append(
            f"path token {tok} traverses past PROJECT_ROOT with '..' "
            "— route cross-project references by spec name, not path arithmetic"
        )
    # (b/c) Residual absolute host/VM path leaks in prose/frontmatter.
    # Severity is config-driven (R1): ERROR when the project's kit_version is
    # at or above PROSE_ERROR_KIT_VERSION; WARNING during the transition period
    # so unmigrated projects aren't hard-blocked before the migration runs.
    # A missing/unreadable config or absent kit_version always defaults to
    # WARNING (R3) — never crash validation.
    _kit_ver = _read_kit_version(config_path)
    _prose_is_error = _kit_version_gte(_kit_ver, PROSE_ERROR_KIT_VERSION)
    for leak in _detect_leak_paths(content):
        msg = (
            f"absolute path leak {leak!r} — replace with a portable "
            "{{ANCHOR}}-relative token (run the SPEC-071 prose migration tool)"
        )
        errors.append(msg if _prose_is_error else f"WARNING: {msg}")

    # SPEC-294 AC1: a deploy_environment: naming an undeclared environment
    # is a named validation finding. Only meaningful when the project has
    # opted into a deployment: block at all (R2 zero-behavior-change).
    deploy_environment = fm.get("deploy_environment")
    if deploy_environment is not None:
        try:
            _deploy_cfg_raw = config_path.read_text(encoding="utf-8")
            _deploy_cfg = {}
            for _document in yaml.safe_load_all(_deploy_cfg_raw):
                if isinstance(_document, dict):
                    _deploy_cfg.update(_document)
        except (OSError, yaml.YAMLError):
            _deploy_cfg = {}
        if "deployment" in _deploy_cfg:
            _on_completion, _deploy_findings = resolve_deployment_policy(
                _deploy_cfg, str(deploy_environment)
            )
            for finding in _deploy_findings:
                errors.append(f"deploy_environment: {finding}")

    return errors


def validate_registry_file(registry_path: Path) -> list:
    """SPEC-071 R9a: validate a projects-registry.json file.

    ERROR (not WARN) if any project ``path`` is an absolute path matching a known
    anchor/home-style prefix or a ``.claude/worktrees/`` checkout. The registry is
    auto-fixed by ``write_projects_registry`` regeneration, so being strict is
    safe. Tokenized (``{{ARGO_HOME}}/...``) paths pass.
    """
    errors: list[str] = []
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot read registry: {exc}"]
    projects = data.get("projects", []) if isinstance(data, dict) else []
    for proj in projects:
        if not isinstance(proj, dict):
            continue
        path = proj.get("path")
        if not isinstance(path, str):
            continue
        # A tokenized path is the correct, portable form.
        if path.startswith("{{"):
            continue
        leaks = any(path.startswith(root) for root in _LEAK_ROOTS)
        worktree = ".claude/worktrees/" in path
        if leaks or worktree or path.startswith("/"):
            errors.append(
                f"registry path for project {proj.get('name', '?')!r} is a "
                f"non-portable absolute path {path!r} — regenerate the registry "
                "(nightshift-sync) to emit an {{ARGO_HOME}}-relative token"
            )
    # SPEC-416 R3: a registry that carries project codes must carry valid, unique ones
    # (an absent code is the pre-adoption state and is reported by the enforcement warning).
    errors.extend(
        f"registry code: {problem}"
        for problem in spec_id_grammar.validate_project_codes(
            [proj for proj in projects if isinstance(proj, dict) and "code" in proj]
        )
    )
    return errors


def validate_config_file(config_path: Path) -> list:
    """SPEC-080: validate the ``board_column_defaults`` section of a config.yaml.

    Returns a list of finding strings.  Findings are prefixed ``WARNING: ``
    (matching the SPEC-078 runtime severity convention: the board warns and
    falls back rather than refusing to start).  An empty list means the section
    is absent or valid.
    """
    findings: list = []
    try:
        raw = config_path.read_text(encoding="utf-8")
        cfg = {}
        for document in yaml.safe_load_all(raw):
            if isinstance(document, dict):
                cfg.update(document)
    except Exception as exc:
        findings.append(f"WARNING: could not read config.yaml: {exc}")
        return findings

    if not isinstance(cfg, dict):
        return findings  # not a mapping — other validators handle this

    override = cfg.get("board_column_defaults")
    if override is not None:
        problems = _check_column_override(override)
        for problem in problems:
            findings.append(f"WARNING: board_column_defaults: {problem}")

    # SPEC-294 R1/R5: deployment: is a merge-safety gate, not a UI
    # preference, so unlike board_column_defaults its findings are errors
    # (no WARNING: prefix) -- they must not be silently non-fatal.
    findings.extend(deployment_block_findings(cfg))
    from risk_tier import risk_configuration_findings
    findings.extend(risk_configuration_findings(cfg))

    # SPEC-419: an invalid spec_metadata policy refuses promotion/dispatch, so it is an error here too.
    findings.extend(
        f"spec_metadata policy: {error}"
        for error in spec_frontmatter.parse_spec_metadata_policy(cfg).errors
    )

    return findings


def _spec_status_by_file(specs_dir: Path) -> list[tuple[Path, str, str]]:
    """(path, id, status) for every non-template spec whose frontmatter parses."""
    rows = []
    for path in sorted(specs_dir.glob("*.md")):
        if path.name.startswith("_"):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8").split("\n---", 1)[0][3:]) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(parsed, dict) and parsed.get("id"):
            rows.append((path, str(parsed["id"]), str(parsed.get("status", "draft"))))
    return rows


def delivered_but_not_closed_findings(specs_dir: Path) -> dict[str, list[str]]:
    """SPEC-332 R4: a spec whose release handoff is ``completed`` was
    implemented, merged and shipped; any status other than ``done`` is an
    inconsistency between two records the kit owns. Keyed by spec file name."""
    canonical_root = specs_dir.parent
    findings: dict[str, list[str]] = {}
    for path, spec_id, status in _spec_status_by_file(specs_dir):
        if status == "done":
            continue
        artifact = release_handoff.artifact_path(canonical_root, spec_id)
        if not artifact.is_file():
            continue
        try:
            record = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record, dict) and record.get("status") == "completed":
            findings.setdefault(path.name, []).append(
                f"release handoff completed ({record.get('target_version', '?')}) but spec status "
                f"is '{status}': close the spec or retire the handoff"
            )
    return findings


def status_sync_findings(specs_dir: Path, status_store_path: Path) -> dict[str, list[str]]:
    """SPEC-332 R3: the board's effective status must equal the file's status;
    compare the durable store to every spec file offline, without the board.
    An unopenable store is its own error, never a pass."""
    from status_store import StatusStore, classify_status_sync

    rows = _spec_status_by_file(specs_dir)
    findings: dict[str, list[str]] = {}
    try:
        store = StatusStore(Path(status_store_path))
        states = store.get_states([spec_id for _path, spec_id, _status in rows])
    except Exception as exc:  # noqa: BLE001 - report, never silently pass
        findings[str(status_store_path)] = [f"status-sync mismatch check could not open status store: {exc}"]
        return findings
    for path, spec_id, status in rows:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        found = classify_status_sync(status, states.get(spec_id), mtime, path)
        if found is not None:
            findings.setdefault(path.name, []).append(
                f"status-sync mismatch: file says '{status}', durable store says "
                f"'{found['durable']}' ({found['reason']}); the board shows '{found['effective']}'"
            )
    return findings


def validate_directory(specs_dir: Path, status_store_path: Path | None = None, *, base_revision: str = "HEAD") -> dict:
    """Validate all .md files in specs_dir. Returns {filename: [errors]}."""
    if not specs_dir.is_dir():
        raise ValueError(f"not a directory: {specs_dir}")

    results = {}
    all_specs = _load_directory_frontmatters(specs_dir)
    dependency_resolver = DependencyRegistryResolver(specs_dir, cache_seconds=math.inf)
    from project_spec_rules import capture_for_spec
    project_policy = capture_for_spec(specs_dir / "_policy.md")
    if project_policy.errors:
        results["../config.yaml"] = list(project_policy.errors)
    for spec_file in sorted(specs_dir.glob("*.md")):
        if spec_file.name.startswith("_"):
            continue  # skip template files
        results[spec_file.name] = validate_file(spec_file, all_specs=all_specs, base_revision=base_revision, project_policy=project_policy, dependency_resolver=dependency_resolver)

    # SPEC-332 R4 / R3.
    for name, findings in delivered_but_not_closed_findings(specs_dir).items():
        results.setdefault(name, []).extend(findings)
    if status_store_path is not None:
        for name, findings in status_sync_findings(specs_dir, status_store_path).items():
            results.setdefault(name, []).extend(findings)

    fleet_findings = fleet_uniqueness_findings(
        specs_dir,
        [path for path in sorted(specs_dir.glob("*.md")) if not path.name.startswith("_")],
    )
    for name, warnings in fleet_findings.items():
        results.setdefault(name, []).extend(warnings)

    # SPEC-416 R4: errors for new IDs outside the grammar / own code / fleet.
    for name, new_findings in new_id_findings(
        specs_dir,
        [path for path in sorted(specs_dir.glob("*.md")) if not path.name.startswith("_")],
    ).items():
        if new_findings:
            results.setdefault(name, []).extend(new_findings)

    # SPEC-252: the per-spec pass above can only reach an artifact a spec
    # declares.  Sweep the sibling handoff directory from the artifact side so
    # an orphaned or untracked artifact is reported against its own path
    # instead of being invisible.  Only artifacts with findings get a key, so a
    # clean directory does not inflate the validated-file count.
    canonical_root = specs_dir.parent
    for name, findings in release_handoff.sweep_handoff_directory(
        canonical_root,
        declaring_handoff_spec_ids(all_specs),
        tracked_paths=handoff_tracked_paths(canonical_root),
    ).items():
        results.setdefault(name, []).extend(findings)

    # SPEC-251 R3: the stranded backlog cannot silently regrow. A stranded
    # record must carry a recorded disposition (re-pin, fold, or retire);
    # this never suppresses release_handoff.validate_artifact's own
    # STRANDED_PENDING_HANDOFF_ERROR (R4) -- it is an additional, independent
    # finding against the artifact's own path.
    manifest_path = canonical_root / "release-manifest.json"
    if manifest_path.is_file():
        try:
            live_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            live_manifest = None
        if isinstance(live_manifest, dict):
            for name, findings in release_handoff.stranded_disposition_findings(
                canonical_root, live_manifest
            ).items():
                results.setdefault(name, []).extend(findings)

    # SPEC-272: extend the same artifact-side sweep to reports/ and runs/,
    # the two other directories populated by runs and referenced from specs
    # only by convention. Reachability rules live in artifact_reachability.py.
    corpus_spec_ids = all_corpus_spec_ids(all_specs)
    for name, findings in artifact_reachability.sweep_reports_directory(
        canonical_root,
        corpus_spec_ids,
        tracked_paths=reports_tracked_paths(canonical_root),
    ).items():
        results.setdefault(name, []).extend(findings)
    for name, findings in artifact_reachability.sweep_runs_directory(
        canonical_root,
        corpus_spec_ids,
        tracked_paths=runs_tracked_paths(canonical_root),
    ).items():
        results.setdefault(name, []).extend(findings)

    # SPEC-291 R6: validate every spec's artifacts/index.json (schema,
    # on-registry types, listed-file existence/tracking, orphan files). A
    # spec with no artifacts/ directory produces no findings (R7: absence of
    # historical artifacts is never retroactively required).
    reports_root = canonical_root / artifact_reachability.REPORTS_DIR
    tracked = reports_tracked_paths(canonical_root)
    for spec_file in sorted(specs_dir.glob("*.md")):
        if spec_file.name.startswith("_"):
            continue
        try:
            fm = yaml.safe_load(spec_file.read_text(encoding="utf-8").split("\n---", 1)[0][3:]) or {}
        except (OSError, yaml.YAMLError):
            continue
        spec_id = str(fm.get("id") or "") if isinstance(fm, dict) else ""
        if not spec_id:
            continue
        if any("state_rationale_record_path_escape" in finding for finding in results.get(spec_file.name, [])):
            continue
        artifact_findings = spec_artifacts.validate_artifact_index(
            reports_root, spec_id, tracked_paths=tracked,
        )
        if artifact_findings:
            results.setdefault(spec_file.name, []).extend(artifact_findings)

    # SPEC-071 R9a: validate the sibling projects-registry.json when present
    # (specs_dir is typically `.nightshift/specs`; the registry is its sibling).
    registry = specs_dir.parent / "projects-registry.json"
    if registry.is_file():
        registry_findings = validate_registry_file(registry)
        # A sibling registry is infrastructure for this directory's optional
        # fleet signal.  Its unreadability has already been reported against
        # each affected spec by ``fleet_uniqueness_findings`` as a warning, so
        # do not turn that degraded validation path into a CLI failure here.
        # Direct callers of ``validate_registry_file`` retain its strict parse
        # error and all valid-but-unsafe registry findings stay fatal.
        if not (
            len(registry_findings) == 1
            and registry_findings[0].startswith("cannot read registry: ")
        ):
            results[registry.name] = registry_findings

    # SPEC-080: validate the sibling config.yaml board_column_defaults when present.
    config_yaml = specs_dir.parent / "config.yaml"
    if config_yaml.is_file():
        results[config_yaml.name] = validate_config_file(config_yaml)

    return results


def split_findings(findings: list[str]) -> tuple[list[str], list[str]]:
    """Separate blocking errors and advisory warnings without changing diagnostics."""
    return ([f for f in findings if not _is_warning(f)],
            [f for f in findings if _is_warning(f)])


def _is_warning(msg: str) -> bool:
    return msg.startswith("WARNING: ")


def _render_text(
    results: dict,
    source: str,
    *,
    paths_examined: int = 1,
    per_path: list[tuple[str, dict]] | None = None,
) -> str:
    """Render validation results as human-readable text."""
    lines = []
    error_count = sum(
        sum(1 for e in errs if not _is_warning(e)) for errs in results.values()
    )
    warning_count = sum(
        sum(1 for e in errs if _is_warning(e)) for errs in results.values()
    )
    file_count = len(results)
    bad_count = sum(
        1 for errs in results.values() if any(not _is_warning(e) for e in errs)
    )

    if error_count == 0 and warning_count == 0:
        if paths_examined == 1:
            lines.append(f"[nightshift validate-specs] OK — {file_count} spec(s) valid")
        else:
            lines.append(
                f"[nightshift validate-specs] OK — {paths_examined} path(s) examined; "
                f"{file_count} spec(s) valid"
            )

    elif error_count == 0:
        lines.append(
            f"[nightshift validate-specs] OK (with {warning_count} warning(s)) "
            f"— {file_count} spec(s) checked"
        )
    else:
        prefix = (
            f"{paths_examined} path(s) examined; " if paths_examined != 1 else ""
        )
        lines.append(
            f"[nightshift validate-specs] FAILED — {prefix}{bad_count}/{file_count} spec(s) have errors"
        )
    if paths_examined != 1 and per_path is not None:
        lines.append("  paths:")
        for path, path_results in per_path:
            invalid = any(
                not _is_warning(error)
                for errors in path_results.values()
                for error in errors
            )
            state = "errors" if invalid else "valid"
            lines.append(f"    - {path}: {state} ({len(path_results)} spec(s))")
    for fname, errs in results.items():
        actual_errors = [e for e in errs if not _is_warning(e)]
        actual_warnings = [e[len("WARNING: "):] for e in errs if _is_warning(e)]
        if actual_errors or actual_warnings:
            lines.append(f"  {fname}:")
            for err in actual_errors:
                lines.append(f"    - {err}")
            for warn in actual_warnings:
                lines.append(f"    ~ {warn}")
    return "\n".join(lines)


def _collect_frontmatters_for_paths(positional: list[str]) -> list[dict]:
    """Shared frontmatter collection for --promotion-gap-summary and
    --ownership-summary — both need the whole examined corpus, not just one
    file's own frontmatter."""
    frontmatters: list[dict] = []
    for raw_path in positional:
        path = Path(raw_path)
        if path.is_dir():
            frontmatters.extend(_load_directory_frontmatters(path))
        elif path.is_file() and path.suffix == ".md":
            try:
                frontmatters.append(parse_spec_file(path).frontmatter)
            except FrontmatterError:
                pass
    return frontmatters


class StagedValidationError(RuntimeError):
    """SPEC-358 R3: the staged-index snapshot cannot be validated as-is."""


class ValidationProgress:
    """Advisory invocation evidence; never a validation or lifecycle authority.

    A missing terminal event means unknown. In particular SIGKILL, power loss,
    or losing the command session cannot be converted into a passed result.
    """

    def __init__(self, repo_root: Path, *, events_out: Path | None = None,
                 interval: float = 5.0):
        self.run_id = uuid.uuid4().hex
        self.started = time.monotonic()
        self.interval = interval
        self.phase = "startup"
        self.completed = 0
        self.total = None
        self.sequence = 0
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.events_path = events_out
        self.events_ref = None
        self.sink_status = "available"
        self.thread = None
        self.finished = False
        if self.events_path is None:
            try:
                result = subprocess.run(
                    ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode or not result.stdout.strip():
                    raise OSError("Git common directory unavailable")
                common = Path(result.stdout.strip())
                if not common.is_absolute():
                    common = repo_root / common
                self.events_ref = f"nightshift/validation/{self.run_id}.jsonl"
                self.events_path = common / self.events_ref
            except (OSError, subprocess.SubprocessError):
                self.sink_status = "unavailable"

    def emit(self, event: str, **fields) -> None:
        with self.lock:
            self.sequence += 1
            record = {
                "schema_version": 1, "event": event, "run_id": self.run_id,
                "sequence": self.sequence,
                "ts": datetime.now(timezone.utc).isoformat(),
                "elapsed_seconds": round(time.monotonic() - self.started, 3),
                "phase": self.phase, "completed": self.completed,
                "total": self.total, "events_ref": self.events_ref,
                "sink_status": self.sink_status, **fields,
            }
            if self.events_path is not None and self.sink_status == "available":
                try:
                    self.events_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.events_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(record, sort_keys=True) + "\n")
                        handle.flush()
                except (OSError, ValueError):
                    self.sink_status = "unavailable"
                    record["sink_status"] = "unavailable"
            try:
                print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass  # A broken telemetry consumer must not alter gate results.

    def start(self) -> None:
        self.emit("validation_started")
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    def _heartbeat(self) -> None:
        while not self.stop.wait(self.interval):
            with self.lock:
                if self.finished:
                    return
                self.emit("validation_progress", heartbeat=True)

    def update(self, phase: str, completed: int = 0, total: int | None = None) -> None:
        with self.lock:
            changed = phase != self.phase
            completed_phase = total is not None and completed == total and completed != self.completed
            self.phase, self.completed, self.total = phase, completed, total
            if changed or completed_phase:
                self.emit("validation_progress", heartbeat=False)

    def finish(self, outcome: str, exit_code: int, *, report: dict | None = None, extra: dict | None = None) -> None:
        self.stop.set()
        with self.lock:
            if self.finished:
                return
            self.finished = True
            fields = {}
            if report is not None:
                encoded = json.dumps(report, sort_keys=True, ensure_ascii=True).encode()
                fields["report_sha256"] = hashlib.sha256(encoded).hexdigest()
                fields["finding_count"] = sum(len(rows) for rows in report["results"].values())
            fields.update(extra or {})  # BUG-NS-KIT-360 R4: validated, skipped, full_pass_reason
            self.emit("validation_finished", outcome=outcome, exit_code=exit_code, **fields)
        if self.thread is not None:
            self.thread.join(timeout=1)


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess:
    """Read-only Git plumbing only -- never checkout/stash/read-tree (R3)."""
    return subprocess.run(
        ["git", "-C", str(repo_root)] + list(args),
        capture_output=True, text=True,
    )


def git_has_head(repo_root: Path) -> bool:
    """R3: a brand-new repo with no HEAD gets an empty baseline, not an error."""
    return _run_git(repo_root, ["rev-parse", "--verify", "-q", "HEAD"]).returncode == 0


def staged_index_entries(repo_root: Path) -> dict[str, dict[str, str]]:
    """R3: the full tracked-index snapshot -- path -> {mode, sha}.

    This is the *whole* index (``git ls-files --stage``), not only this
    commit's changed paths: an unmodified-but-tracked file (e.g. an
    untouched ``artifacts/index.json``) must still be read from its current
    index entry, not from the working tree, so index/worktree hashes stay
    identical before and after validation (AC3). NUL-safe (``-z``) so paths
    with spaces/newlines round-trip correctly (R4). Raises
    :class:`StagedValidationError` on any unresolved (unmerged) entry.
    """
    result = _run_git(repo_root, ["ls-files", "--stage", "-z"])
    if result.returncode != 0:
        raise StagedValidationError(f"git ls-files --stage failed: {result.stderr.strip()}")
    entries: dict[str, dict[str, str]] = {}
    for record in result.stdout.split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, sha, stage = meta.split(" ")
        if stage != "0":
            raise StagedValidationError(
                f"unresolved (unmerged) index entry, refusing validation: {path}"
            )
        entries[path] = {"mode": mode, "sha": sha}
    return entries


def read_staged_blob(repo_root: Path, sha: str) -> str:
    """R3: read one cached blob by object id -- no checkout, no index mutation."""
    result = _run_git(repo_root, ["cat-file", "-p", sha])
    if result.returncode != 0:
        raise StagedValidationError(f"git cat-file -p {sha} failed: {result.stderr.strip()}")
    return result.stdout


def read_head_blob(repo_root: Path, path: str) -> str | None:
    """R3: HEAD's content of ``path``, or ``None`` if absent from HEAD / no HEAD."""
    if not git_has_head(repo_root):
        return None
    result = _run_git(repo_root, ["show", f"HEAD:{path}"])
    return result.stdout if result.returncode == 0 else None


def _working_baseline(spec_file: Path, revision: str = "HEAD") -> tuple[str | None, bool]:
    result = _run_git(spec_file.parent, ["rev-parse", "--show-toplevel"])
    if result.returncode:
        return None, False
    root = Path(result.stdout.strip())
    relative = spec_file.resolve().relative_to(root.resolve()).as_posix()
    if not git_has_head(root):
        return None, True
    if _run_git(root, ["rev-parse", "--verify", revision + "^{commit}"]).returncode:
        raise StagedValidationError(f"invalid baseline revision: {revision}")
    result = subprocess.run(["git", "-C", str(root), "show", f"{revision}:{relative}"], capture_output=True)
    return (result.stdout.decode("utf-8") if result.returncode == 0 else None), True


def validate_draft_formats(fm: dict, body: str, spec_file: Path, *, base_revision='HEAD', promotion=False) -> list[str]:
    """SPEC312 sibling to SPEC320; same actual baseline and promotion discipline."""
    from le_contract import findings
    source, available = _working_baseline(spec_file, base_revision)
    previous, old_body, _, _ = parse_frontmatter_and_body(source) if source is not None else (None,None,[],None)
    return findings(fm, body, baseline_body=old_body,
        baseline_status=previous.get('status') if isinstance(previous,dict) else None, baseline_frontmatter=previous, promotion=promotion)


def validate_ac_literal_pins(fm: dict, body: str, spec_file: Path, *, base_revision: str = 'HEAD',
                             promotion: bool = False) -> list[str]:
    """SPEC320 preserves exact unchanged AC baselines; promotion is always strict."""
    from ac_literal_pins import findings
    baseline_text, available = _working_baseline(spec_file, base_revision)
    baseline_fm, baseline_body = None, None
    if available and baseline_text is not None:
        baseline_fm, baseline_body, errors, _ = parse_frontmatter_and_body(baseline_text)
        if errors:
            baseline_fm, baseline_body = None, None
    return findings(fm, body, baseline_body=baseline_body,
        baseline_status=baseline_fm.get('status') if baseline_fm else None, promotion=promotion)


def validate_project_spec_rules(fm, body, spec_file, *, config_path=None, policy_bundle=None,
                                source_context=None, check_adoption=True, base_revision='HEAD',
                                current_content=None, promotion=False):
    from project_spec_rules import capture_for_spec, capture_revision, findings, same_typed_input, config_relative_to_project
    config_path = Path(config_path) if config_path is not None else Path(spec_file).parent.parent / 'config.yaml'
    bundle = policy_bundle if policy_bundle is not None else capture_for_spec(spec_file, config_path, source_context=source_context)
    if policy_bundle is not None or bundle.enabled:
        from project_spec_rules import project_root
        expected_project = str(Path(source_context.repository).resolve()) if source_context is not None else str(project_root(config_path))
        if expected_project != bundle.project:
            return ['project-spec-rule-invalid: captured policy belongs to another project']
    baseline, unchanged = None, False
    if check_adoption and bundle.enabled and not bundle.errors and not promotion:
        text, available = _working_baseline(Path(spec_file), base_revision)
        if available and text is not None:
            old_fm, old_body, errors, _ = parse_frontmatter_and_body(text)
            try:
                candidate_text = Path(spec_file).read_bytes().decode('utf-8') if current_content is None else current_content
            except (OSError, UnicodeError):
                candidate_text = None
            unchanged = not errors and text == candidate_text and same_typed_input(old_fm, fm) and old_body == body
            if unchanged:
                try:
                    relative = config_relative_to_project(config_path, bundle.project)
                    baseline = capture_revision(bundle.project, relative, base_revision)
                except ValueError:
                    pass
    return findings(bundle, fm, body, baseline_bundle=baseline, unchanged=unchanged, promotion=promotion)


def validate_state_rationale_admission(fm: dict, body: str, spec_file: Path) -> list[str]:
    """Strict promotion/runtime gate; private-local records stay in their own root."""
    return list(dict.fromkeys(validate_attested_evidence(fm, body, spec_file,
        require_approval=fm.get('status') not in {'draft', 'planned'}) + validate_state_rationale_static(fm, body, spec_file) +
        state_rationale_adoption_findings(fm, body, baseline_available=False, strict=True) +
        validate_ac_literal_pins(fm, body, spec_file) + validate_draft_formats(fm, body, spec_file) +
        validate_project_spec_rules(fm, body, spec_file, promotion=True)))


def rationale_counts(results: dict) -> dict:
    groups = {
        "legacy": ("legacy_missing",),
        "missing": ("required_missing", "adoption_required", "record_required"),
        "stale": ("stale_snapshot", "transition_target_mismatch"),
        "unresolvable_provenance": ("record_not_indexed", "record_wrong_type",
            "record_wrong_owner", "record_unreadable", "record_path_escape", "index_malformed"),
        "unverified_external": ("unverified_external",),
    }
    return {name: sum(any("state_rationale_" + marker in finding for marker in markers)
                     for findings in results.values() for finding in findings)
            for name, markers in groups.items()}


def _snapshot_blobs(repo_root: Path, entries: dict) -> dict[str, bytes]:
    """Read captured object IDs in one binary batch, preserving exact bytes."""
    shas = list(dict.fromkeys(entry["sha"] for entry in entries.values() if entry["mode"] != "160000"))
    result = subprocess.run(["git", "-C", str(repo_root), "cat-file", "--batch"],
                            input=("\n".join(shas) + "\n").encode(), capture_output=True)
    if result.returncode:
        raise StagedValidationError("cannot read captured index blobs")
    blobs = {}
    cursor = 0
    for sha in shas:
        end = result.stdout.index(b"\n", cursor)
        header = result.stdout[cursor:end].split()
        if len(header) != 3 or header[0].decode() != sha or header[1] != b"blob":
            raise StagedValidationError(f"captured object is not a readable blob: {sha}")
        size = int(header[2])
        blobs[sha] = result.stdout[end + 1:end + 1 + size]
        cursor = end + size + 2
    return blobs


def _git_tree_entries(repo_root: Path, revision: str, prefix: str) -> dict[str, dict[str, str]]:
    """SPEC-382: one `git ls-tree` spawn -> path -> {mode, sha} at `revision`.

    Generalizes the SPEC-380 baseline-sha scan (kept separately below for its
    existing narrower ``specs/``-prefix callers) to the whole kit, with mode
    retained, so a baseline snapshot can be materialized the same way the
    staged snapshot already is.
    """
    tree = _run_git(repo_root, ["ls-tree", "-r", "-z", revision, "--", prefix])
    result: dict[str, dict[str, str]] = {}
    for record in tree.stdout.split("\0"):
        if not record:
            continue
        meta, tree_path = record.split("\t", 1)
        mode, _obj_type, sha = meta.split(" ")
        result[tree_path] = {"mode": mode, "sha": sha}
    return result


def _materialize_kit_snapshot(snapshot: Path, kit: str, entries: dict[str, dict[str, str]], blobs: dict[str, bytes]) -> None:
    """SPEC-382: write `entries` (path -> {mode, sha}) into `snapshot`/kit.

    Shared by the staged snapshot (whose own symlink-escape handling stays
    inline in ``validate_staged`` so its existing findings are unaffected)
    and the lazily-built baseline snapshot used only as read substrate for
    the R1/R2 differential -- an escaping baseline symlink is simply left
    missing there, never surfaced as its own finding.
    """
    links = []
    for path, entry in entries.items():
        if not lifecycle.is_safe_relative_posix_path(path):
            continue
        target = snapshot / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry["mode"] == "120000":
            links.append((target, blobs[entry["sha"]].decode("utf-8")))
        elif entry["mode"] in {"100644", "100755"}:
            target.write_bytes(blobs[entry["sha"]])
    for target, destination in links:
        resolved = (target.parent / destination).resolve()
        permitted_root = snapshot / kit if target.is_relative_to(snapshot / kit) else snapshot
        if not Path(destination).is_absolute() and resolved.is_relative_to(permitted_root):
            target.symlink_to(destination)


def _json_blob(repo_root: Path, entry: dict | None):
    if entry is None or entry.get("mode") not in {"100644", "100755"}:
        return None
    try:
        return json.loads(_snapshot_blobs(repo_root, {"blob": entry})[entry["sha"]].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _bound_release_manifest(base, staged) -> tuple[list[str], str | None]:
    """A reseal: only file digests and the fingerprint differ."""
    if not isinstance(base, dict) or not isinstance(staged, dict):
        return [], "release-manifest.json unreadable on one side"
    if set(base) != set(staged) or any(base[key] != staged[key] for key in base if key not in {"files", "fingerprint"}):
        return [], "release-manifest.json changed beyond file digests and fingerprint"
    shape = lambda rows: [(row.get("path"), row.get("executable"), sorted(set(row) - {"sha256"}))
                          if isinstance(row, dict) else row for row in rows or []]
    if not isinstance(base.get("files"), list) or shape(base["files"]) != shape(staged.get("files")):
        return [], "release-manifest.json file list changed"
    return [], None


def _bound_domain_dependencies(base, staged, kit: str) -> tuple[list[str], str | None]:
    """Catalog rows added or removed for report or spec files only."""
    if not isinstance(base, dict) or not isinstance(staged, dict) or set(base) != set(staged):
        return [], "domain-dependencies.json structure changed"
    if any(base[key] != staged[key] for key in base if key not in {"domains", "suites"}):
        return [], "domain-dependencies.json changed beyond domain inputs and suite test modules"
    moved: set[str] = set()
    for section, listed, fixed in (("domains", "inputs", ("depends_on",)), ("suites", "test_modules", ("domains", "platform"))):
        old, new = base.get(section), staged.get(section)
        if not isinstance(old, dict) or not isinstance(new, dict) or set(old) != set(new):
            return [], f"domain-dependencies.json {section} added or removed"
        for name in old:
            a, b = old[name], new[name]
            if (not isinstance(a, dict) or not isinstance(b, dict) or set(a) != set(b)
                    or any(a[key] != b[key] for key in a if key != listed)
                    or not isinstance(a.get(listed), list) or not isinstance(b.get(listed), list)):
                return [], f"domain-dependencies.json {section}.{name} changed beyond its {listed}"
            moved |= set(map(str, a[listed])) ^ set(map(str, b[listed]))
    tokens = set()
    for path in moved:
        rest = path[len(kit) + 1:] if path.startswith(kit + "/") else ""
        if rest.startswith("reports/") and rest.count("/") > 1:
            tokens.add(rest.split("/")[1])
        elif rest.startswith("specs/") and rest.endswith(".md") and rest.count("/") == 1:
            tokens.add(rest[len("specs/"):-3])
        else:
            return [], f"domain-dependencies.json row for {path} (not a report or spec file)"
    return sorted(tokens), None


# BUG-NS-KIT-360 R1/R2: the kit files outside specs/ and reports/ whose change a staged run
# may bound instead of forcing the exhaustive per-spec pass. Any other changed kit file
# forces it. Established by an exhaustive staged pass under an audit hook (every open of
# these files with its call site; reports/BUG-NS-KIT-360/evidence/file-opens-audit.json):
SKIP_BOUNDED_KIT_FILES = {
    "release-manifest.json": {
        "findings": "validate_file's release-handoff check (release_handoff.validate_spec_handoff: "
                    "validate_release_plan reads files, validate_artifact the fingerprint and retained "
                    "manifests) opens the manifest beside this module, never the staged or baseline "
                    "snapshot, so both sides of the SPEC-382 differential read the same bytes. The snapshot "
                    "copy is read only for a spec citing the file, which BUG-NS-KIT-341's affected set "
                    "never skips. The corpus stranded-handoff sweep is not part of the staged pass.",
        "bound": "no finding of an unchanged spec, when only file digests and the fingerprint differ; "
                 "a changed file list or any other key forces the full pass",
    },
    "domain-dependencies.json": {
        "findings": "no finding path opens it (validate_specs.py, release_handoff and the modules they "
                    "import); its snapshot copy is read only for a spec citing the file, which the "
                    "affected set never skips",
        "bound": "the report-directory names and spec stems of the rows added or removed; any other "
                 "change forces the full pass",
    },
}


def _bound_kit_file(repo_root: Path, kit: str, relative: str, base_entry, staged_entry) -> tuple[list[str], str | None]:
    base, staged = _json_blob(repo_root, base_entry), _json_blob(repo_root, staged_entry)
    if relative == "release-manifest.json":
        return _bound_release_manifest(base, staged)
    return _bound_domain_dependencies(base, staged, kit)


def _untouched_spec_skip_tokens(
    repo_root: Path, kit: str, entries: dict, baseline_revision: str | None,
    base_entries: dict | None = None,
) -> list[str] | None:
    """SPEC-397-001 R1: the skip tokens alone (see ``_untouched_spec_skip_plan``)."""
    return _untouched_spec_skip_plan(repo_root, kit, entries, baseline_revision, base_entries)[0]


def _untouched_spec_skip_plan(
    repo_root: Path, kit: str, entries: dict, baseline_revision: str | None,
    base_entries: dict | None = None,
) -> tuple[list[str] | None, str | None]:
    """SPEC-397-001 R1: tokens that decide which untouched specs a commit can affect,
    with the reason when there are none (BUG-NS-KIT-360 R4).

    Returns ``None`` when the exhaustive per-spec pass must run (a baseline is
    missing, or the commit changes anything whose effect on other specs cannot be
    bounded by name). Otherwise returns the ids/file stems/report-directory names
    of every changed spec: an untouched spec whose own text names none of them
    cannot see a different corpus, so its findings equal its baseline findings
    and the SPEC-382 differential would stay silent for it anyway.
    """
    if baseline_revision is None:
        return None, "no baseline revision"
    if base_entries is None:
        base_entries = _git_tree_entries(repo_root, baseline_revision, ".")
    changed = [path for path in set(entries) | set(base_entries)
               if entries.get(path) != base_entries.get(path)]
    spec_prefix = kit + "/specs/"
    reports_prefix = kit + "/reports/"
    tokens: set[str] = set()
    base_spec_paths: dict[str, dict[str, str]] = {}
    for path in changed:
        name = path.rsplit("/", 1)[-1]
        if not path.startswith(kit + "/"):
            tokens.add(path)
        elif path.startswith(spec_prefix) and path.endswith(".md") and "/" not in path[len(spec_prefix):] \
                and not name.startswith("_"):
            tokens.add(name[:-3])
            if path in base_entries:
                base_spec_paths[path] = base_entries[path]
        elif path.startswith(reports_prefix) and path.count("/") > reports_prefix.count("/"):
            tokens.add(path[len(reports_prefix):].split("/", 1)[0])
        elif path[len(kit) + 1:] in SKIP_BOUNDED_KIT_FILES:
            bounded, reason = _bound_kit_file(repo_root, kit, path[len(kit) + 1:],
                                              base_entries.get(path), entries.get(path))
            if reason is not None:
                return None, reason
            tokens.update(bounded)
        else:
            return None, f"kit file outside the skip table changed: {path}"
    staged_specs = {p: entries[p] for p in changed if p in entries and p.startswith(spec_prefix) and p.endswith(".md")}
    staged_blobs = _snapshot_blobs(repo_root, staged_specs) if staged_specs else {}
    base_blobs = _snapshot_blobs(repo_root, base_spec_paths) if base_spec_paths else {}
    sides = [(entry, staged_blobs) for entry in staged_specs.values()]
    sides += [(entry, base_blobs) for entry in base_spec_paths.values()]
    for entry, blob_map in sides:
        if entry is None or entry["mode"] not in {"100644", "100755"}:
            continue
        try:
            parsed = yaml.safe_load(blob_map[entry["sha"]].decode("utf-8").split("\n---", 1)[0][3:]) or {}
        except (UnicodeDecodeError, yaml.YAMLError):
            return None, "changed spec frontmatter unreadable"
        if not isinstance(parsed, dict):
            return None, "changed spec frontmatter unreadable"
        if is_nfr_family(parsed):
            return None, "NFR-family spec changed"  # an NFR change can alter findings on any spec
        if parsed.get("id"):
            tokens.add(str(parsed["id"]))
        import formal_coherence_check
        tokens.update(formal_coherence_check.overlap_tokens(parsed))
    tokens.discard("")
    return sorted(tokens), None


# BUG-NS-KIT-341: per-commit evidence capture budget. It bounds the external
# evidence the AFFECTED specs of one commit cite, never the project's history.
EVIDENCE_CLOSURE_MAX_REFERENCES = 256
EVIDENCE_CLOSURE_MAX_BYTES = 8 * 1024 * 1024
# BUG-NS-KIT-341 R5: the separate, larger budget for a full revalidation (no
# baseline commit, or a project policy digest change / policy error), where
# every spec is affected and all cited evidence is materialised on both sides.
# The same limits bound the union of both sides' citations in every run.
# Configurable per install through the optional kit config key
# `staged_validation: {full_revalidation_max_references: N,
# full_revalidation_max_bytes: N}` (positive integers; bytes, not MiB),
# validated on every staged run and read from the STAGED config, so a commit
# can raise its own resource limit (a resource bound, not a policy gate).
EVIDENCE_FULL_REVALIDATION_MAX_REFERENCES = 4096
EVIDENCE_FULL_REVALIDATION_MAX_BYTES = 64 * 1024 * 1024


import collections as _collections

# BUG-NS-KIT-341: one capture budget and how a refusal describes it.
_EvidenceBudget = _collections.namedtuple("_EvidenceBudget", "max_references max_bytes label advice")


def _commit_evidence_budget() -> _EvidenceBudget:
    return _EvidenceBudget(
        EVIDENCE_CLOSURE_MAX_REFERENCES, EVIDENCE_CLOSURE_MAX_BYTES, "per-commit budget",
        "split the commit so fewer specs or evidence files change together.")


def _full_revalidation_budget(config_bytes: bytes | None) -> _EvidenceBudget:
    """BUG-NS-KIT-341 R5: the full-revalidation budget, optionally raised by the staged kit config."""
    limits = {"full_revalidation_max_references": EVIDENCE_FULL_REVALIDATION_MAX_REFERENCES,
              "full_revalidation_max_bytes": EVIDENCE_FULL_REVALIDATION_MAX_BYTES}
    documents: list = []
    if config_bytes is not None:
        try:
            documents = list(yaml.safe_load_all(config_bytes.decode("utf-8")))
        except (UnicodeError, yaml.YAMLError):
            documents = []  # reported separately as staged_configuration_invalid
    for document in documents:
        section = document.get("staged_validation") if isinstance(document, dict) else None
        if section is None:
            continue
        if not isinstance(section, dict):
            raise StagedValidationError("staged_validation must be a mapping of positive integer budgets")
        for key, value in section.items():
            if key not in limits or type(value) is not int or value <= 0:
                raise StagedValidationError(
                    f"staged_validation.{key} is not a supported positive integer budget "
                    f"(supported: {', '.join(sorted(limits))})")
            limits[key] = value
    return _EvidenceBudget(
        limits["full_revalidation_max_references"], limits["full_revalidation_max_bytes"],
        "full-revalidation budget (no baseline commit, or the project policy changed, so every spec "
        "is revalidated with its evidence)",
        "commit the policy change separately from other evidence changes, or raise "
        "staged_validation.full_revalidation_max_references / full_revalidation_max_bytes in the kit config.")


def _union_evidence_budget(config_budget: _EvidenceBudget) -> _EvidenceBudget:
    """BUG-NS-KIT-341 R3: the budget on the union both snapshots materialise.

    It uses the (configurable) full-revalidation limits, so a cleanup commit
    deleting or editing old cited specs passes unless their citations exceed
    what a full revalidation may capture.
    """
    return config_budget._replace(
        label="union budget (the evidence both snapshots of this commit materialise, including the "
              "citations of deleted or edited specs; it uses the full-revalidation limits)",
        advice="split the deletion or edit of cited specs into smaller commits, or raise "
               "staged_validation.full_revalidation_max_references / full_revalidation_max_bytes "
               "in the kit config.")


def _blob_sizes(repo_root: Path, shas) -> dict[str, int]:
    """BUG-NS-KIT-341: captured object sizes in one batch, without reading their bytes."""
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {}
    result = subprocess.run(["git", "-C", str(repo_root), "cat-file", "--batch-check"],
                            input=("\n".join(shas) + "\n").encode(), capture_output=True)
    if result.returncode:
        raise StagedValidationError("cannot read captured index blob sizes")
    sizes: dict[str, int] = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == "blob":
            sizes[parts[0]] = int(parts[2])
    missing = [sha for sha in shas if sha not in sizes]
    if missing:
        raise StagedValidationError(f"captured object is not a readable blob: {missing[0]}")
    return sizes


def _side_evidence_entries(repo_root: Path, entries: dict, blobs: dict, kit: str, starts,
                           cited_by: dict[str, set[str]]) -> dict:
    """BUG-NS-KIT-341 R3: the external entries one side materialises for ``starts``.

    Follows symlink chains like the closure (512-path bound, in-repository
    targets only), reading only symlink blobs, and attributes chain members
    to the specs citing their start in ``cited_by``.
    """
    import posixpath

    selected: dict = {}
    for reference in sorted(starts):
        path, chain = reference, set()
        while path not in chain and len(chain) < 512:
            chain.add(path)
            entry = entries.get(path)
            if entry is None:
                break
            if not path.startswith(kit + "/"):
                selected[path] = entry
            if path != reference:
                cited_by.setdefault(path, set()).update(cited_by.get(reference, ()))
            if entry["mode"] != "120000":
                break
            if entry["sha"] not in blobs:
                blobs.update(_snapshot_blobs(repo_root, {path: entry}))
            destination = blobs[entry["sha"]].decode("utf-8", "replace")
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), destination))
            if destination.startswith("/") or not lifecycle.is_safe_relative_posix_path(target):
                break
            path = target
    return selected


def _spec_evidence_candidates(path: str, text: str, kit: str) -> tuple[set[str], set[str], str | None]:
    """BUG-NS-KIT-341: every path a spec's evidence citations could resolve to.

    Returns (candidate paths, directory prefixes, spec id). Unlike the closure,
    every candidate spelling is kept, not only the first one present in one
    side's index, so an added, deleted or renamed file is noticed on either side.
    """
    candidates: set[str] = set()
    prefixes: set[str] = set()
    fm, _, _, _ = parse_frontmatter_and_body(text)
    attested = fm.get('attested_evidence', []) if isinstance(fm, dict) else []
    if isinstance(attested, list):
        for row in attested:
            artifact = row.get('artifact') if isinstance(row, dict) else None
            if isinstance(artifact, str) and lifecycle.is_safe_relative_posix_path(artifact):
                candidates.add(artifact)
                prefixes.add(artifact + '/')
    _, _, refs = _live_execution_items(text.splitlines())
    for reference in refs.values():
        if not reference or not lifecycle.is_safe_relative_posix_path(reference):
            continue
        for prefix in (str(Path(path).parent), kit, str(Path(kit).parent)):
            candidates.add(f"{prefix}/{reference}" if prefix != "." else reference)
    for candidate in list(candidates):
        candidates.update(parent.as_posix() for parent in Path(candidate).parents
                          if parent.as_posix() != ".")
    spec_id = fm.get('id') if isinstance(fm, dict) else None
    return candidates, prefixes, str(spec_id) if spec_id else None


def _evidence_closure_scope(repo_root: Path, kit: str, specs_relative_dir: str, entries: dict,
                            blobs: dict, base_entries: dict | None) -> set[str] | None:
    """BUG-NS-KIT-341 R1/R3: the spec paths whose external evidence this commit must capture.

    ``None`` (no baseline) means every spec. Otherwise: every spec path added,
    changed or deleted in this commit, plus each unchanged spec for which any
    candidate spelling of a cited path, a member of an attested directory, a
    symlink-chain member of a cited path (on either side), or its own
    ``reports/<id>/`` directory differs between the index and the baseline.
    Computed once from the staged-vs-baseline diff and used for BOTH snapshots,
    so an unaffected spec sees its external evidence omitted identically on
    both sides and the SPEC-382 differential stays silent for it.
    """
    import posixpath

    if base_entries is None:
        return None
    changed = {path for path in set(entries) | set(base_entries)
               if entries.get(path) != base_entries.get(path)}
    spec_prefix = specs_relative_dir + "/"
    affected = {path for path in changed if path.startswith(spec_prefix) and path.endswith(".md")}
    if not changed:
        return affected
    base_link_blobs: dict[str, bytes] = {}

    def link_target(side: dict, path: str) -> str | None:
        entry = side.get(path)
        if entry is None or entry["mode"] != "120000":
            return None
        store = blobs if side is entries else base_link_blobs
        if entry["sha"] not in store:
            store.update(_snapshot_blobs(repo_root, {path: entry}))
        destination = store[entry["sha"]].decode("utf-8", "replace")
        target = posixpath.normpath(posixpath.join(posixpath.dirname(path), destination))
        if destination.startswith("/") or not lifecycle.is_safe_relative_posix_path(target):
            return None
        return target

    for path, entry in entries.items():
        if path in affected or not path.startswith(spec_prefix) or not path.endswith(".md"):
            continue
        if entry["mode"] not in {"100644", "100755"}:
            continue
        candidates, prefixes, spec_id = _spec_evidence_candidates(
            path, blobs[entry["sha"]].decode("utf-8", "replace"), kit)
        if spec_id:
            prefixes.add(f"{kit}/reports/{spec_id}/")
        for side in (entries, base_entries):
            for start in list(candidates):
                current, chain = start, 0
                while chain < 512:
                    current = link_target(side, current)
                    if current is None or current in candidates:
                        break
                    candidates.add(current)
                    chain += 1
        if candidates & changed or any(name.startswith(prefix) for prefix in prefixes for name in changed):
            affected.add(path)
    return affected


def _evidence_budget_message(side: str, limit: str, measured: str, files, cited_by: dict,
                             sizes: dict | None = None, budget: _EvidenceBudget | None = None) -> str:
    """BUG-NS-KIT-341 R2: a refusal naming the specs and files over the budget.

    ``cited_by`` maps each file to EVERY spec citing it (directly or through a
    symlink chain), so a shared file is attributed to each citing spec.
    """
    budget = budget or _commit_evidence_budget()
    per_spec: dict[str, int] = {}
    for name in files:
        for spec in sorted(cited_by.get(name, ())) or ("<policy/config>",):
            per_spec[spec] = per_spec.get(spec, 0) + 1
    specs = sorted(per_spec.items(), key=lambda item: (-item[1], item[0]))
    order = sorted(files, key=lambda name: (-(sizes or {}).get(name, 0), name))
    shown_specs = ", ".join(f"{spec} ({count})" for spec, count in specs[:10])
    if len(specs) > 10:
        shown_specs += f", ... (+{len(specs) - 10} more)"
    shown_files = ", ".join(order[:10]) + (f", ... (+{len(order) - 10} more)" if len(order) > 10 else "")
    return (f"evidence index closure for this commit ({side}) exceeds {limit}: {measured} "
            f"cited by the specs this commit affects; specs: {shown_specs}; files: {shown_files}. "
            f"The {budget.label} is {budget.max_references} references / "
            f"{_format_mib(budget.max_bytes)}; {budget.advice}")


def _format_mib(size: int) -> str:
    return f"{size // (1024 * 1024)} MiB" if size % (1024 * 1024) == 0 else f"{size} bytes"


def _closure_references(repo_root: Path, entries: dict, blobs: dict, kit: str, specs_relative_dir: str,
                        *, affected_specs: set[str] | None = None, policy_bundle=None
                        ) -> tuple[set[str], dict[str, set[str]]]:
    """BUG-NS-KIT-341: the evidence references one side's affected specs cite.

    Returns (references, cited_by). Policy files are always included. Only
    specs in ``affected_specs`` (``None``: all) are parsed; their texts are
    read from ``blobs`` or, when absent (a baseline side), in one batch.
    ``cited_by`` records every citing spec of each reference (R2 attribution).
    """
    references: set[str] = set()
    cited_by: dict[str, set[str]] = {}
    if policy_bundle is None:
        from project_spec_rules import capture_index

        def policy_blob(sha):
            if sha not in blobs:
                blobs.update(_snapshot_blobs(repo_root, {name: item for name, item in entries.items() if item["sha"] == sha}))
            return blobs[sha]
        policy_bundle = capture_index(repo_root, kit + "/config.yaml", entries, policy_blob)
    for rule_path in policy_bundle.files:
        if rule_path in entries:
            references.add(rule_path)
        for parent in Path(rule_path).parents:
            if parent.as_posix() in entries:
                references.add(parent.as_posix())
    spec_paths = [path for path, entry in entries.items()
                  if path.startswith(kit + "/") and path.startswith(specs_relative_dir + "/")
                  and path.endswith(".md") and entry["mode"] in {"100644", "100755"}
                  and (affected_specs is None or path in affected_specs)]
    unread = {path: entries[path] for path in spec_paths if entries[path]["sha"] not in blobs}
    if unread:
        blobs.update(_snapshot_blobs(repo_root, unread))
    for path in spec_paths:
        cites: set[str] = set()
        text = blobs[entries[path]["sha"]].decode("utf-8", "replace")
        fm, _, _, _ = parse_frontmatter_and_body(text)
        attested = fm.get('attested_evidence', []) if isinstance(fm, dict) else []
        if isinstance(attested, list):
            for row in attested:
                artifact = row.get('artifact') if isinstance(row, dict) else None
                if isinstance(artifact, str) and lifecycle.is_safe_relative_posix_path(artifact):
                    # The declaration names a project-relative artifact. Read
                    # the captured index object, never a live file or another
                    # kit-relative fallback with different bytes.
                    if artifact in entries:
                        cites.add(artifact)
                    else:
                        member = next((name for name in entries if name.startswith(artifact + '/')), None)
                        if member is not None:
                            cites.add(member)  # materialize a tracked directory for the regular-file refusal
                    for parent in Path(artifact).parents:
                        parent_entry = entries.get(parent.as_posix())
                        if parent_entry is not None and parent_entry['mode'] == '120000':
                            cites.add(parent.as_posix())
        _, _, refs = _live_execution_items(text.splitlines())
        for reference in refs.values():
            if not reference or not lifecycle.is_safe_relative_posix_path(reference):
                continue
            for prefix in (str(Path(path).parent), kit, str(Path(kit).parent)):
                candidate = f"{prefix}/{reference}" if prefix != "." else reference
                if candidate in entries:
                    cites.add(candidate)
                    break
        references |= cites
        for reference in cites:
            cited_by.setdefault(reference, set()).add(path)
    return references, cited_by


def _referenced_index_closure(repo_root: Path, entries: dict, blobs: dict, kit: str,
                              specs_relative_dir: str, *, affected_specs: set[str] | None = None,
                              attribution: dict | None = None, side: str = "staged",
                              references: tuple[set[str], dict[str, set[str]]] | None = None,
                              extra_references=(), budget: _EvidenceBudget | None = None,
                              enforce_budget: bool = True, owned: set[str] | None = None) -> dict:
    """Select captured tracked blobs cited by checked LE items or attestation.

    No working-tree path is consulted. Symlink targets are included only after
    normalization within the repository, with a bounded chain and byte budget.

    BUG-NS-KIT-341: references are parsed for every spec, but only the specs in
    ``affected_specs`` (``None``: all of them) contribute external evidence, so
    the reference budget is per commit, not a function of project history.
    ``references`` may carry this side's precomputed (references, cited_by).
    ``extra_references`` (the OTHER side's citations) are materialised where
    they exist on this side, so evidence an affected spec stopped (or started)
    citing stays present identically for every unchanged spec sharing it; they
    are neither budgeted here nor counted against the aggregate path bound
    (``validate_staged`` budgets the union of both sides as a whole).
    ``enforce_budget=False`` (the baseline side) never raises for budget or
    bounds: an over-long chain is simply left unfollowed there.
    ``attribution`` receives ``{external path: sorted citing spec paths}`` for
    every selected external path, symlink-chain members included; ``owned``
    receives the external paths reached from this side's own references.
    """
    import posixpath

    budget = budget or _commit_evidence_budget()
    selected = {path: entry for path, entry in entries.items() if path.startswith(kit + "/")}
    if references is None:
        references, cited_by = _closure_references(repo_root, entries, blobs, kit, specs_relative_dir,
                                                   affected_specs=affected_specs)
    else:
        references, cited_by = set(references[0]), {key: set(value) for key, value in references[1].items()}
    # Kit entries are already captured. Budget only additional evidence, so a
    # growing in-kit report corpus cannot exhaust the external capture limit.
    kit_paths = frozenset(selected)
    external = references - kit_paths
    if enforce_budget and len(external) > budget.max_references:
        raise StagedValidationError(_evidence_budget_message(
            side, f"{budget.max_references} references",
            f"{len(external)} external evidence references", external, cited_by, budget=budget))
    # SPEC-321: the aggregate bound is twice the reference budget (512 for the
    # default 256), so a larger full-revalidation budget stays reachable.
    max_extra_paths = 2 * budget.max_references
    extra_seen = set()
    own: set[str] = set()
    extras = {reference for reference in extra_references if reference in entries} - references
    for budgeted, starts in ((True, references), (False, extras)):
        for reference in sorted(starts):
            path = reference
            chain = set()
            while path not in chain:
                chain.add(path)
                if len(chain) > 512:
                    if not (enforce_budget and budgeted):
                        break
                    raise StagedValidationError("project evidence index closure exceeds 512 paths")
                if budgeted and path not in kit_paths:
                    extra_seen.add(path)
                    if enforce_budget and len(extra_seen) > max_extra_paths:
                        raise StagedValidationError(
                            f"project evidence index closure exceeds {max_extra_paths} paths")
                entry = entries.get(path)
                if entry is None:
                    break
                selected[path] = entry
                if budgeted and path not in kit_paths:
                    own.add(path)
                if path != reference:
                    cited_by.setdefault(path, set()).update(cited_by.get(reference, ()))
                if entry["mode"] != "120000":
                    break
                if entry["sha"] not in blobs:
                    blobs.update(_snapshot_blobs(repo_root, {path: entry}))
                destination = blobs[entry["sha"]].decode("utf-8")
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), destination))
                if destination.startswith("/") or not lifecycle.is_safe_relative_posix_path(target):
                    break
                path = target
    if attribution is not None:
        attribution.update({path: sorted(cited_by.get(path, ())) for path in selected if path not in kit_paths})
    if owned is not None:
        owned.update(own)
    return selected


def validate_staged(repo_root: Path, specs_relative_dir: str = ".nightshift/specs", *, progress=None,
                    stats: dict | None = None) -> dict:
    """Validate inert files from one captured index, running only this trusted module.

    The scratch tree is not a checkout: no Git operations write it, no copied
    executable is imported/run, and neither the real index nor worktree changes.
    Symlinks are recreated only when their normalized destination stays inside
    the owning kit; invalid links remain findings rather than filesystem reads.
    """
    repo_root = Path(repo_root).resolve()
    notify = progress or (lambda *args: None)
    notify("capture_index")
    if not lifecycle.is_safe_relative_posix_path(specs_relative_dir):
        raise StagedValidationError("spec root must be a safe repository-relative path")
    entries = staged_index_entries(repo_root)
    has_head = git_has_head(repo_root)
    baseline_revision = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip() if has_head else None
    kit = Path(specs_relative_dir).parent.as_posix()
    prefix = specs_relative_dir.rstrip("/") + "/"
    results = {}
    # R2 (SPEC-380): one `git ls-tree` spawn for every baseline blob sha under
    # the spec prefix, rather than one `git rev-parse` spawn per staged path
    # -- a real corpus is hundreds of files, and a per-path subprocess adds
    # several seconds to every commit that touches specs/ (measured: ~15ms
    # per spawn x 436 real specs).
    baseline_shas: dict[str, str] = {}
    if has_head:
        tree = _run_git(repo_root, ["ls-tree", "-r", "-z", baseline_revision, "--", prefix])
        for record in tree.stdout.split("\0"):
            if not record:
                continue
            meta, tree_path = record.split("\t", 1)
            _mode, _obj_type, sha = meta.split(" ")
            baseline_shas[tree_path] = sha
    blobs = _snapshot_blobs(repo_root, {path: entry for path, entry in entries.items() if path.startswith(kit + "/")})
    # BUG-NS-KIT-341 R1/R3: one baseline tree read and one affected-spec scope,
    # shared by the staged closure, the skip tokens and the baseline closure.
    head_entries = _git_tree_entries(repo_root, baseline_revision, ".") if has_head else None
    from project_spec_rules import capture_index, capture_revision

    def _staged_blob(sha):
        if sha not in blobs:
            blobs.update(_snapshot_blobs(repo_root, {name: item for name, item in entries.items() if item["sha"] == sha}))
        return blobs[sha]
    project_policy = capture_index(repo_root, kit + "/config.yaml", entries, _staged_blob)
    baseline_policy = capture_revision(repo_root, kit + "/config.yaml", baseline_revision) if baseline_revision else None
    # BUG-NS-KIT-341 R5: with no baseline commit, or when the project policy
    # digest changes (or either side's policy is invalid), every spec is
    # revalidated with all its evidence on both sides, under the separate,
    # larger full-revalidation budget. The per-commit scope applies otherwise.
    full_revalidation = (baseline_policy is None or bool(baseline_policy.errors) or bool(project_policy.errors)
                         or baseline_policy.policy_digest != project_policy.policy_digest)
    # BUG-NS-KIT-341 R5: the staged config's optional staged_validation values
    # are validated on every staged run (an invalid value is refused even in a
    # per-commit run) and, being the staged config's own, apply to this commit.
    config_entry = entries.get(kit + "/config.yaml")
    config_bytes = (_staged_blob(config_entry["sha"])
                    if config_entry is not None and config_entry["mode"] in {"100644", "100755"} else None)
    full_budget = _full_revalidation_budget(config_bytes)
    if full_revalidation:
        evidence_budget = full_budget
        affected_specs = None
    else:
        evidence_budget = _commit_evidence_budget()
        affected_specs = _evidence_closure_scope(repo_root, kit, specs_relative_dir, entries, blobs, head_entries)
    # BUG-NS-KIT-341 R3: both sides' citations are computed up front, once.
    # Each side materialises the UNION where the path exists in its own tree,
    # so evidence an affected spec dropped or newly cites stays identical for
    # every unchanged spec sharing it. The staged side's own citations are
    # budgeted (per-commit or full-revalidation budget), and the union both
    # sides materialise under the full-revalidation limits, deterministically
    # from the eager baseline references, before any evidence bytes are read.
    staged_references = _closure_references(repo_root, entries, blobs, kit, specs_relative_dir,
                                            affected_specs=affected_specs, policy_bundle=project_policy)
    baseline_blobs: dict[str, bytes] = {}
    baseline_references = (_closure_references(repo_root, head_entries, baseline_blobs, kit, specs_relative_dir,
                                               affected_specs=affected_specs, policy_bundle=baseline_policy)
                           if has_head else (set(), {}))
    cited_by: dict[str, list[str]] = {}
    owned: set[str] = set()
    selected_entries = _referenced_index_closure(repo_root, entries, blobs, kit, specs_relative_dir,
                                                 affected_specs=affected_specs, attribution=cited_by,
                                                 references=staged_references,
                                                 extra_references=baseline_references[0],
                                                 budget=evidence_budget, owned=owned)
    external_entries = {path: entry for path, entry in selected_entries.items() if not path.startswith(kit + "/")}
    # BUG-NS-KIT-341 R3: the baseline side of the union, from the HEAD tree.
    union_cited: dict[str, set[str]] = {key: set(value) for key, value in cited_by.items()}
    for key, value in baseline_references[1].items():
        union_cited.setdefault(key, set()).update(value)
    union_references = {reference for reference in staged_references[0] | baseline_references[0]
                        if not reference.startswith(kit + "/")}
    baseline_external = (_side_evidence_entries(repo_root, head_entries, baseline_blobs, kit,
                                                union_references, union_cited) if has_head else {})
    regular = {"100644", "100755"}
    sizes_by_sha = _blob_sizes(repo_root, [entry["sha"] for entry in
                                           (*external_entries.values(), *baseline_external.values())
                                           if entry["mode"] in regular])
    owned_entries = {path: external_entries[path] for path in owned if path in external_entries}
    owned_total = sum(sizes_by_sha.get(sha, 0) for sha in {entry["sha"] for entry in owned_entries.values()})
    if owned_total > evidence_budget.max_bytes:
        sizes = {path: sizes_by_sha.get(entry["sha"], 0) for path, entry in owned_entries.items()}
        raise StagedValidationError(_evidence_budget_message(
            "staged", _format_mib(evidence_budget.max_bytes),
            f"{owned_total} bytes of external evidence", list(owned_entries), cited_by, sizes,
            budget=evidence_budget))
    # BUG-NS-KIT-341 R3: the union as a whole (references cited on either side,
    # whether or not they still exist; distinct captured bytes both snapshots
    # read) is bounded by the full-revalidation limits, so a mass deletion or
    # edit of cited specs cannot make either snapshot unbounded.
    union_budget = _union_evidence_budget(full_budget)
    if len(union_references) > union_budget.max_references:
        raise StagedValidationError(_evidence_budget_message(
            "staged and baseline union", f"{union_budget.max_references} references",
            f"{len(union_references)} external evidence references", union_references, union_cited,
            budget=union_budget))
    union_entries = {**baseline_external, **external_entries}
    union_shas = {entry["sha"] for entry in (*external_entries.values(), *baseline_external.values())
                  if entry["mode"] in regular}
    union_total = sum(sizes_by_sha[sha] for sha in union_shas)
    if union_total > union_budget.max_bytes:
        sizes = {path: sizes_by_sha.get(entry["sha"], 0) for path, entry in union_entries.items()}
        raise StagedValidationError(_evidence_budget_message(
            "staged and baseline union", _format_mib(union_budget.max_bytes),
            f"{union_total} bytes of external evidence", list(union_entries), union_cited, sizes,
            budget=union_budget))
    external_blobs = _snapshot_blobs(repo_root, external_entries) if external_entries else {}
    blobs.update(external_blobs)
    notify("materialize_snapshot")
    with tempfile.TemporaryDirectory(prefix="nightshift-index-") as scratch:
        snapshot = Path(scratch).resolve()
        links = []
        for path, entry in selected_entries.items():
            if not lifecycle.is_safe_relative_posix_path(path):
                raise StagedValidationError(f"unsafe index path: {path!r}")
            target = snapshot / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry["mode"] == "120000":
                links.append((target, blobs[entry["sha"]].decode("utf-8")))
            elif entry["mode"] in {"100644", "100755"}:
                target.write_bytes(blobs[entry["sha"]])
        for target, destination in links:
            resolved = (target.parent / destination).resolve()
            permitted_root = snapshot / kit if target.is_relative_to(snapshot / kit) else snapshot
            if Path(destination).is_absolute() or not resolved.is_relative_to(permitted_root):
                results[target.relative_to(snapshot).as_posix()] = [
                    "state_rationale_evidence_path_escape: staged symlink escapes owning kit"]
            else:
                target.symlink_to(destination)
        config = snapshot / kit / "config.yaml"
        try:
            documents = list(yaml.safe_load_all(config.read_text()))
            if not documents or any(not isinstance(item, dict) for item in documents if item is not None):
                raise ValueError("configuration must contain YAML mappings")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            results[f"{kit}/config.yaml"] = [f"staged_configuration_invalid: {exc}"]
        else:
            # SPEC-419: a staged config carrying an invalid spec_metadata policy is refused with its diagnostic.
            policy_errors = spec_frontmatter.load_spec_metadata_policy(config).errors
            if policy_errors:
                results[f"{kit}/config.yaml"] = [f"spec_metadata policy: {error}" for error in policy_errors]
        if project_policy.errors:
            results.setdefault(f"{kit}/config.yaml", []).extend(project_policy.errors)
        notify("load_corpus")
        corpus = _load_directory_frontmatters(snapshot / specs_relative_dir)
        # Preserve the real consumer's shared Git/registry ownership authority:
        # the inert index scratch tree is deliberately not a Git checkout.
        # One structural hint snapshot serves the complete staged run, including
        # baseline comparison. Each side supplies its own captured corpus/body;
        # live structural hints cannot confer existence or change severity.
        dependency_resolver = DependencyRegistryResolver(repo_root / specs_relative_dir, cache_seconds=math.inf)
        # SPEC-386 R4: the warning key (the store path) is resolved lazily,
        # only if some staged spec's status actually changed this commit --
        # an unrelated commit never spawns the git subprocesses
        # ``default_db_path_for_specs_dir`` uses, and a failure resolving it
        # (e.g. an unreadable/missing project root) becomes the same
        # operator-facing warning rather than crashing an unrelated commit.
        _status_store_warning_key_holder: list[str] = []

        def _status_store_warning_key() -> str:
            if not _status_store_warning_key_holder:
                import status_store as _status_store_module
                try:
                    key = str(_status_store_module.default_db_path_for_specs_dir(
                        repo_root / specs_relative_dir))
                except Exception as exc:  # noqa: BLE001 - report, never crash the commit
                    key = f"<SPEC-386 status-store path could not be resolved: {exc}>"
                _status_store_warning_key_holder.append(key)
            return _status_store_warning_key_holder[0]

        # SPEC-382 R1/R2: lazily-built baseline snapshot/corpus, used only to
        # tell apart a cross-spec finding this commit CAUSED (absent at
        # baseline, present now -- report it) from one that already existed
        # (present at both -- stay silent, preserving SPEC-380's R2 intent).
        # Built at most once, and only if some untouched path actually shows
        # a finding worth checking.
        _baseline_snapshot_holder: list[Path] = []
        _baseline_corpus_holder: list[list[dict]] = []

        def _baseline_findings_for(rel_path: str) -> list[str]:
            if not has_head:
                return []
            if not _baseline_snapshot_holder:
                baseline_entries = head_entries
                baseline_kit_entries = {name: entry for name, entry in baseline_entries.items()
                                        if name.startswith(kit + "/") and entry["sha"] not in baseline_blobs}
                if baseline_kit_entries:
                    baseline_blobs.update(_snapshot_blobs(repo_root, baseline_kit_entries))
                # BUG-NS-KIT-341 R3: the SAME affected set and the same union of
                # citations as the staged side; already budgeted eagerly (the
                # union check above), never here, so whether this lazy snapshot
                # is built cannot change the commit's outcome.
                baseline_kit_entries = _referenced_index_closure(
                    repo_root, baseline_entries, baseline_blobs, kit, specs_relative_dir,
                    affected_specs=affected_specs, side="baseline", references=baseline_references,
                    extra_references=staged_references[0], budget=evidence_budget, enforce_budget=False)
                unread = {name: entry for name, entry in baseline_kit_entries.items() if entry["sha"] not in baseline_blobs}
                if unread:
                    baseline_blobs.update(_snapshot_blobs(repo_root, unread))
                # BUG-NS-KIT-341: resolved like the staged snapshot; on macOS the
                # temp root is a symlink, and an unresolved root made every
                # baseline evidence symlink look escaping, so it was dropped.
                base_dir = Path(tempfile.mkdtemp(prefix="nightshift-index-baseline-")).resolve()
                _materialize_kit_snapshot(base_dir, kit, baseline_kit_entries, baseline_blobs)
                _baseline_snapshot_holder.append(base_dir)
                _baseline_corpus_holder.append(_load_directory_frontmatters(base_dir / specs_relative_dir))
            base_dir = _baseline_snapshot_holder[0]
            base_path = base_dir / rel_path
            if not base_path.is_file():
                return []
            base_config = base_dir / kit / "config.yaml"
            base_findings = validate_file(
                base_path, config_path=base_config, all_specs=_baseline_corpus_holder[0],
                check_adoption=False, git_root=repo_root,
                prove_source_context=ReceiptSourceContext(repo_root, baseline_revision, rel_path),
                project_policy=baseline_policy, dependency_resolver=dependency_resolver,
            )
            return [finding.replace(str(base_dir), "<index>") for finding in base_findings]

        skip_tokens, full_pass_reason = _untouched_spec_skip_plan(
            repo_root, kit, entries, baseline_revision, head_entries)
        if (baseline_policy is None or baseline_policy.policy_digest != project_policy.policy_digest
                or project_policy.errors or baseline_policy.errors):
            if skip_tokens is not None:
                full_pass_reason = "project spec-rule policy changed or unreadable"
            skip_tokens = None
        if affected_specs is None and skip_tokens is not None:
            full_pass_reason, skip_tokens = "no evidence-closure scope (no baseline)", None
        skipped_specs = 0
        staged_id_candidates: list[tuple[str, Path]] = []
        spec_paths = [path for path in sorted(entries) if path.startswith(prefix)
                      and path.endswith(".md") and not Path(path).name.startswith("_")]
        notify("validate_specs", 0, len(spec_paths))
        try:
            for position, path in enumerate(spec_paths):
                notify("validate_specs", position, len(spec_paths))
                # R2 (SPEC-380): determine is_new/bytes_changed from the blob sha
                # up front -- by index sha, not decoded text -- so the gate below
                # applies uniformly to every branch that can populate `results`
                # for this path (symlink-mode, frontmatter-parse-error, and the
                # normal validate_file path), not only the last one.
                baseline_sha = baseline_shas.get(path)
                is_new = baseline_sha is None
                bytes_changed = baseline_sha != entries[path]["sha"]
                reportable = is_new or bytes_changed
                if entries[path]["mode"] == "120000":
                    if reportable:
                        results.setdefault(path, []).append("state_rationale_evidence_path_escape: spec must be a regular index file")
                    continue
                spec_path = snapshot / path
                text = spec_path.read_bytes().decode("utf-8")
                fm, body, parse_errors, _ = parse_frontmatter_and_body(text)
                import formal_coherence_check
                semantic_tokens = formal_coherence_check.corpus_tokens(fm) if isinstance(fm, dict) else []
                if isinstance(fm, dict) and isinstance(fm.get('attested_evidence'), list):
                    semantic_tokens.extend(row['artifact'] for row in fm['attested_evidence']
                        if isinstance(row, dict) and isinstance(row.get('artifact'), str))
                if (not reportable and skip_tokens is not None
                        # BUG-NS-KIT-341 R6: an affected spec (its symlink chain or
                        # attested directory member changed) is never skipped.
                        and affected_specs is not None and path not in affected_specs
                        and not any(token in text for token in skip_tokens)
                        and not set(skip_tokens).intersection(semantic_tokens)):
                    # SPEC-397-001 R1: unchanged bytes, and no changed spec or
                    # report directory is named in this spec's text, so its
                    # findings equal its baseline findings -- nothing to report.
                    # SPEC-NS-KIT-302: coherence names are also compared after
                    # YAML parsing, independent of scalar/key/alias spelling.
                    skipped_specs += 1
                    continue
                if parse_errors:
                    if reportable:
                        results[path] = parse_errors
                    continue
                findings = validate_file(spec_path, config_path=config, all_specs=corpus, check_adoption=False, git_root=repo_root,
                    prove_source_context=ReceiptSourceContext(
                        repo_root, baseline_revision, path, entries), project_policy=project_policy,
                    dependency_resolver=dependency_resolver)
                if reportable:
                    staged_id_candidates.append((path, spec_path))
                    base_blob = subprocess.run(["git", "-C", str(repo_root), "show", f"{baseline_revision}:{path}"], capture_output=True) if has_head else None
                    baseline_text = base_blob.stdout.decode("utf-8") if base_blob is not None and base_blob.returncode == 0 else None
                    base_fm, base_body, _, _ = parse_frontmatter_and_body(baseline_text) if baseline_text is not None else (None, None, [], None)
                    from ac_literal_pins import findings as ac_pin_findings
                    from le_contract import findings as format_findings
                    findings.extend(format_findings(fm, body, baseline_body=base_body, baseline_status=base_fm.get('status') if base_fm else None, baseline_frontmatter=base_fm))
                    findings.extend(ac_pin_findings(fm, body, baseline_body=base_body,
                        baseline_status=base_fm.get('status') if base_fm else None))
                    findings.extend(item for item in validate_attested_evidence(fm, body, spec_path,
                        previous_frontmatter=base_fm) if item not in findings)
                    # R2 (SPEC-380): only these adoption findings depend purely on
                    # this path's own bytes vs its own baseline, never on the rest
                    # of the corpus -- keep them scoped to reportable paths, as
                    # before.
                    findings = findings + state_rationale_adoption_findings(
                        fm, body, baseline_fm=base_fm, baseline_body=base_body,
                        is_new=is_new, bytes_changed=bytes_changed)
                    # SPEC-386 R1/R2/R6: a staged status edit a terminal durable
                    # row will never honour. Only meaningful when this spec's
                    # status actually changed vs HEAD -- a brand-new file
                    # (base_fm is None) has no prior durable expectation to
                    # conflict with.
                    old_status = base_fm.get("status") if base_fm else None
                    new_status = fm.get("status")
                    spec_id = str(fm.get("id") or "")
                    if base_fm is not None and spec_id and old_status != new_status and new_status:
                        # SPEC-386 R1/R4: the durable store lives beside the
                        # REAL repository (keyed off its git common dir), never
                        # the scratch index snapshot -- the snapshot is not a
                        # git repository, so looking it up there would silently
                        # find nothing and always pass. Never let a lookup
                        # failure crash an otherwise-unrelated commit -- report
                        # it as the same R4 warning instead.
                        try:
                            message, warning = spec_artifacts.durable_terminal_conflict(
                                repo_root / specs_relative_dir, spec_id, str(new_status),
                            )
                        except Exception as exc:  # noqa: BLE001 - report, never crash the commit
                            message, warning = None, f"WARNING: SPEC-386 status-store check failed: {exc}"
                        if warning is not None:
                            results.setdefault(_status_store_warning_key(), []).append(warning)
                        if message is not None:
                            findings.append(message)
                        if old_status == "blocked" and new_status != "blocked":
                            from unblock_spec import RESOLVED_BLOCKER_FIELDS
                            live_fields = [key for key in RESOLVED_BLOCKER_FIELDS if key in fm]
                            if live_fields:
                                findings = [
                                    f for f in findings
                                    if "resolved blocker field(s) still present" not in f
                                ]
                                findings.append(
                                    f"{spec_id}: status changed from 'blocked' to {new_status!r} but "
                                    f"live blocker field(s) remain: {', '.join(live_fields)}. "
                                    "unblock_spec.py finalize() relocates these into "
                                    "unblock_history[-1].resolved_blocker (keeping the reason as "
                                    "history) on a real blocked -> ready transition; resolve them "
                                    "the same way before this commit."
                                )
                    results[path] = list(dict.fromkeys(finding.replace(str(snapshot), "<index>") for finding in findings))
                    continue
                # SPEC-382 R1/R2: this path's own bytes are unchanged (not
                # `reportable`), but `findings` (validate_file's cross-spec
                # checks: followup.source_spec_id resolution, evidence-anchor
                # resolution, duplicate-ID, etc.) were evaluated against the
                # STAGED corpus, which this commit CAN still have altered
                # (deletion, rename, or edit of a spec THIS path references).
                # Compare against the same checks run against the BASELINE
                # corpus: a finding present in both predates this commit and
                # stays silent (R2); a finding new to the staged run was
                # caused by this commit and must be reported (R1), named
                # under this untouched spec's own path.
                normalized = list(dict.fromkeys(finding.replace(str(snapshot), "<index>") for finding in findings))
                if not normalized:
                    continue
                baseline_findings = list(dict.fromkeys(_baseline_findings_for(path)))
                new_findings = [finding for finding in normalized if finding not in baseline_findings]
                if new_findings:
                    results[path] = new_findings
            # BUG-NS-KIT-360 R4: whether the pass was exhaustive, and why.
            if stats is not None:
                stats.update(validated=len(spec_paths) - skipped_specs, skipped=skipped_specs,
                             full_pass_reason=None if skip_tokens is not None else full_pass_reason)
            # SPEC-416 R4: one fleet pass for every spec this commit adds or edits.
            notify("validate_specs", len(spec_paths), len(spec_paths))
            if staged_id_candidates:
                notify("check_fleet_ids", 0, len(staged_id_candidates))
                id_findings = new_id_findings(
                    snapshot / specs_relative_dir,
                    [spec_path for _, spec_path in staged_id_candidates],
                    owner_specs_dir=repo_root / specs_relative_dir,
                )
                for rel_path, spec_path in staged_id_candidates:
                    extra = id_findings.get(spec_path.name, [])
                    if extra:
                        results.setdefault(rel_path, []).extend(
                            finding.replace(str(snapshot), "<index>") for finding in extra)
        finally:
            notify("cleanup")
            if _baseline_snapshot_holder:
                shutil.rmtree(_baseline_snapshot_holder[0], ignore_errors=True)
    return {"baseline": "head" if has_head else "none", "results": results,
            "counts": rationale_counts(results), "finding_families": finding_family_summary(results, [])}


def _spec_metadata_audit_main(args: list[str]) -> int:
    """SPEC-419/420 R5: list the specs a spec_metadata policy would flag, before enforcement (read-only).

    ``--field version|tags`` (default version) with ``--required`` / ``--allowed a,b`` previews that
    field's policy on top of the project's own config without editing it; nothing is written and no spec metadata is touched.
    """
    if not args or args[0].startswith("--"):
        print("Usage: python3 validate_specs.py --spec-metadata-audit <specs-dir> [--config PATH] "
              "[--field version|tags] [--required] [--allowed v1,v2]", file=sys.stderr)
        return 1
    specs_dir = Path(args[0])
    if not specs_dir.is_dir():
        print(f"Error: {specs_dir} is not a directory", file=sys.stderr)
        return 1
    config = Path(args[args.index("--config") + 1]) if "--config" in args and args.index("--config") + 1 < len(args) \
        else spec_frontmatter.project_config_path_for_specs_dir(specs_dir)
    policy = spec_frontmatter.load_spec_metadata_policy(config)
    field = args[args.index("--field") + 1] if "--field" in args and args.index("--field") + 1 < len(args) else "version"
    if field not in spec_frontmatter.SPEC_METADATA_FIELD_NAMES:
        print(f"Error: --field must be one of {', '.join(spec_frontmatter.SPEC_METADATA_FIELD_NAMES)}", file=sys.stderr)
        return 1
    if "--required" in args or "--allowed" in args:
        base = policy.field(field)
        allowed = base.allowed_values
        if "--allowed" in args and args.index("--allowed") + 1 < len(args):
            allowed = tuple(item for item in args[args.index("--allowed") + 1].split(","))
        fields = {name: {"required": item.required,
                         "allowed_values": list(item.allowed_values) if item.allowed_values is not None else None}
                  for name, item in policy.fields.items()}
        fields[field] = {"required": base.required or "--required" in args,
                         "allowed_values": list(allowed) if allowed is not None else None}
        policy = spec_frontmatter.parse_spec_metadata_policy({"spec_metadata": {"fields": fields}})
    rows = spec_frontmatter.spec_metadata_audit(_load_directory_frontmatters(specs_dir), policy)
    print(json.dumps({
        "specs_dir": str(specs_dir), "config": str(config), "policy_errors": list(policy.errors),
        "affected": rows, "affected_count": len(rows),
    }, indent=2, ensure_ascii=False))
    return 1 if policy.errors or any(row["severity"] == "error" for row in rows) else 0


def _positive_progress_interval(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("progress interval must be finite and positive")
    return number


def _staged_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate the captured Git index")
    parser.add_argument("repo_root", nargs="?", default=".", type=Path)
    parser.add_argument("specs_dir", nargs="?")
    parser.add_argument("--events-out", type=Path)
    parser.add_argument("--progress-interval", type=_positive_progress_interval, default=5.0)
    args = parser.parse_args([arg for arg in argv if arg != "--staged"])
    repo_root = args.repo_root.resolve()
    observer = ValidationProgress(repo_root, events_out=args.events_out,
                                  interval=args.progress_interval)
    observer.start()
    old_term = None
    if threading.current_thread() is threading.main_thread():
        def interrupted(signum, frame):
            raise SystemExit(128 + signum)
        old_term = signal.signal(signal.SIGTERM, interrupted)
    try:
        if args.specs_dir is not None:
            specs_relative_dir = args.specs_dir
        else:
            # Explicit hook calls use BUG-338's per-path resolver. A standalone
            # invocation without a spec root retains preflight's single-root
            # default and refuses ambiguous roots rather than guessing.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            try:
                import preflight as _preflight
            except ImportError:
                specs_relative_dir = ".nightshift/specs"  # portable older project kit
            else:
                try:
                    kit_root = _preflight.resolve_kit_root(repo_root)
                except _preflight.KitRootError as exc:
                    # R4: ambiguity/no-root refuses rather than choosing silently.
                    raise StagedValidationError(str(exc)) from exc
                specs_relative_dir = f"{kit_root.relative_to(Path(repo_root).resolve()).as_posix()}/specs"
        skip_stats: dict = {}
        report = validate_staged(repo_root, specs_relative_dir, progress=observer.update, stats=skip_stats)
        has_errors = any(
            any(not _is_warning(finding) for finding in findings)
            for findings in report["results"].values()
        )
        print(json.dumps(report, indent=2, ensure_ascii=False), flush=True)
        code = 1 if has_errors else 0
        observer.finish("failed" if has_errors else "passed", code, report=report, extra=skip_stats)
        return code
    except StagedValidationError as exc:
        print(f"[validate_specs --staged] REFUSED: {exc}", file=sys.stderr, flush=True)
        observer.finish("refused", 1)
        return 1
    except KeyboardInterrupt:
        observer.finish("interrupted", 130)
        return 130
    except SystemExit as exc:
        code = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
        observer.finish("interrupted" if code >= 128 else "error", code)
        raise
    except BaseException:
        observer.finish("error", 1)
        raise
    finally:
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if any(arg == "--staged" for arg in argv):
        return _staged_main(argv)
    if argv and argv[0] == "--generate-legacy-ids":
        # SPEC-416 R5: freeze each registered project's legacy-ID list (generated, never hand-written).
        rest = argv[1:]
        if not rest or rest[0].startswith("--"):
            print("Usage: python3 validate_specs.py --generate-legacy-ids <projects-registry.json> "
                  "[--out DIR]", file=sys.stderr)
            return 1
        out_dir = LEGACY_ID_DIR
        if "--out" in rest and rest.index("--out") + 1 < len(rest):
            out_dir = Path(rest[rest.index("--out") + 1])
        try:
            counts = generate_legacy_ids(Path(rest[0]), out_dir)
        except (OSError, ValueError) as exc:
            print(f"[validate_specs --generate-legacy-ids] REFUSED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"legacy_ids": counts}, indent=2, sort_keys=True))
        return 0
    if argv and argv[0] == "--spec-metadata-audit":
        return _spec_metadata_audit_main(argv[1:])
    if any(arg in {"--help", "-h"} for arg in argv):
        print(
            "Usage: python3 validate_specs.py <file_or_directory> [...] [--format json|text] "
            "[--promotion-gap-summary] [--ownership-summary] [--baseline PATH] [--base-revision REV]\n"
            "       python3 validate_specs.py --staged <repo-root> [<kit>/specs] "
            "[--events-out FILE] [--progress-interval SECONDS]\n"
            "       python3 validate_specs.py --spec-metadata-audit <specs-dir> [--config PATH] "
            "[--field version|tags] [--required] [--allowed v1,v2]\n"
            "       python3 validate_specs.py --check-report-headings <report.md_or_dir> [--format json|text]"
        )
        print("Fleet-wide spec ID collisions are warning-only findings in validation output.")
        print("SPEC-416: a NEW spec ID (not on the project's legacy list) that breaks the ID grammar, "
              "the project code or fleet uniqueness is an error.")
        print("       python3 validate_specs.py --generate-legacy-ids <projects-registry.json> [--out DIR]")
        return 0
    if not argv:
        print(
            "Usage: python3 validate_specs.py <file_or_directory> [--format json|text] "
            "[--promotion-gap-summary] [--ownership-summary] [--baseline PATH]\n"
            "       python3 validate_specs.py --check-report-headings <report.md_or_dir> [--format json|text]",
            file=sys.stderr,
        )
        return 1

    # SPEC-317 R3: a report file is not a spec file — validate_file() expects
    # spec frontmatter, which reports don't carry. This flag routes to
    # validate_report_headings() instead of the positional spec dispatch
    # below, on request, never implicitly.
    if "--check-report-headings" in argv:
        idx = argv.index("--check-report-headings")
        if idx + 1 >= len(argv):
            print("Error: --check-report-headings requires a path", file=sys.stderr)
            return 1
        fmt_idx = argv.index("--format") if "--format" in argv else -1
        report_fmt = "json" if fmt_idx != -1 and fmt_idx + 1 < len(argv) and argv[fmt_idx + 1] == "json" else "text"
        target = Path(argv[idx + 1])
        if target.is_dir():
            # Top-level only, matching the canonical `YYYY-MM-DD-nightshift-
            # report*.md` filename shape. Does not recurse into subdirectory
            # reports (e.g. `reports/SPEC-248/2026-08-28-nightshift-report.md`).
            report_paths = sorted(target.glob("*-nightshift-report*.md"))
        elif target.is_file():
            report_paths = [target]
        else:
            print(f"Error: {target} does not exist", file=sys.stderr)
            return 1
        report_results = {str(p): validate_report_headings(p) for p in report_paths}
        has_report_errors = any(errors for errors in report_results.values())
        if report_fmt == "json":
            print(json.dumps({"results": report_results}, indent=2, ensure_ascii=False))
        else:
            for path_str, errors in report_results.items():
                status = "OK" if not errors else "FAIL"
                print(f"[{status}] {path_str}")
                for error in errors:
                    print(f"  - {error}")
        return 1 if has_report_errors else 0

    fmt = "text"
    show_promotion_gap_summary = False
    show_ownership_summary = False
    baseline_path: str | None = None
    base_revision = "HEAD"
    status_store_path: Path | None = None  # SPEC-332 R3
    positional = []
    i = 0
    while i < len(argv):
        if argv[i] == "--format" and i + 1 < len(argv):
            fmt = argv[i + 1]
            i += 2
        elif argv[i] == "--promotion-gap-summary":
            show_promotion_gap_summary = True
            i += 1
        elif argv[i] == "--ownership-summary":
            show_ownership_summary = True
            i += 1
        elif argv[i] == "--base-revision" and i + 1 < len(argv):
            base_revision = argv[i + 1]
            i += 2
        elif argv[i] == "--baseline" and i + 1 < len(argv):
            baseline_path = argv[i + 1]
            i += 2
        elif argv[i] == "--status-store" and i + 1 < len(argv):
            status_store_path = Path(argv[i + 1])
            i += 2
        else:
            positional.append(argv[i])
            i += 1

    if not positional:
        print("Error: no path provided", file=sys.stderr)
        return 1

    results: dict[str, list[str]] = {}
    per_path: list[tuple[str, dict[str, list[str]]]] = []
    multiple_paths = len(positional) > 1
    for raw_path in positional:
        path = Path(raw_path)
        if path.is_dir():
            try:
                path_results = validate_directory(path, status_store_path=status_store_path, base_revision=base_revision)
            except (ValueError, StagedValidationError) as exc:
                path_results = {str(path): [str(exc)]}
        elif path.is_file() and path.suffix == ".md":
            try:
                path_results = {path.name: validate_file(path, base_revision=base_revision)}
            except (ValueError, StagedValidationError) as exc:
                path_results = {path.name: [str(exc)]}
            path_results[path.name].extend(
                fleet_uniqueness_findings(path.parent, [path]).get(path.name, [])
            )
            for name, new_findings in new_id_findings(path.parent, [path]).items():
                if new_findings:
                    path_results.setdefault(name, []).extend(new_findings)
        else:
            path_results = {
                str(path): ["path does not exist or is not a Markdown spec file"]
            }

        per_path.append((raw_path, path_results))
        for name, errors in path_results.items():
            key = f"{raw_path}:{name}" if multiple_paths else name
            results[key] = errors

    has_errors = any(
        any(not _is_warning(error) for error in errors)
        for errors in results.values()
    )

    # SPEC-270 R3: --baseline implies computing the current family summary
    # even when --ownership-summary was not separately requested, since a
    # diff needs the "after" side regardless.
    fam_summary = None
    if show_ownership_summary or baseline_path:
        fam_summary = finding_family_summary(
            results, _collect_frontmatters_for_paths(positional)
        )
    fam_diff = None
    baseline_error = None
    if baseline_path:
        try:
            baseline_data = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            baseline_error = f"could not read baseline {baseline_path!r}: {exc}"
        else:
            fam_diff = diff_finding_family_summaries(baseline_data, fam_summary)

    if fmt == "json":
        baseline_labels = set()
        for raw in positional:
            location = Path(raw).parent if Path(raw).is_file() else Path(raw)
            repository = _run_git(location, ["rev-parse", "--show-toplevel"])
            baseline_labels.add("baseline_unavailable" if repository.returncode else
                                base_revision if git_has_head(Path(repository.stdout.strip())) else "none")
        output = {
            "baseline": next(iter(baseline_labels)) if len(baseline_labels) == 1 else "mixed",
            "counts": rationale_counts(results),
            "finding_families": finding_family_summary(results, []),
            "validated_files": len(results),
            "paths_examined": len(positional),
            "files_with_errors": sum(1 for e in results.values() if e),
            "results": results,
        }
        if show_promotion_gap_summary:
            output["promotion_gap_summary"] = promotion_gap_summary(
                _collect_frontmatters_for_paths(positional)
            )
        if show_ownership_summary:
            output["finding_family_summary"] = fam_summary
        if baseline_path:
            output["finding_family_diff"] = fam_diff
            if baseline_error:
                output["finding_family_diff_error"] = baseline_error
        print(json.dumps(output, indent=2, ensure_ascii=False))
    else:
        print(
            _render_text(
                results,
                positional[0],
                paths_examined=len(positional),
                per_path=per_path,
            )
        )
        if show_promotion_gap_summary:
            summary = promotion_gap_summary(_collect_frontmatters_for_paths(positional))
            print("promotion_gap_summary:")
            for kind, row in summary["by_kind"].items():
                rate = row["rate"] if row["rate"] == "N/A" else f"{row['rate']:.0%}"
                print(f"  {kind}: {row['numerator']}/{row['denominator']} ({rate})")
        if show_ownership_summary:
            print("finding_family_summary:")
            print(
                f"  total={fam_summary['total_findings']} "
                f"owned={fam_summary['owned_findings']} "
                f"unowned={fam_summary['unowned_findings']}"
            )
            for fam in fam_summary["families"]:
                owners = ", ".join(fam["owners"]) if fam["owners"] else "UNOWNED"
                print(f"  - {fam['family']}: count={fam['count']} owners=[{owners}]")
        if baseline_path:
            if baseline_error:
                print(f"finding_family_diff: {baseline_error}")
            else:
                print(f"finding_family_diff: changed={fam_diff['changed']}")
                for change in fam_diff["changes"]:
                    print(f"  - {change['family']}: {change['change']}")

    return 1 if has_errors else 0


if __name__ == "__main__":
    sys.exit(main())
