#!/usr/bin/env python3
"""
SPEC-046 — Robust spec frontmatter read-modify-write helper.

This module parses a spec's YAML frontmatter, lets a caller mutate the parsed
data, and writes the result back while keeping the markdown body byte-for-byte
identical. It is the foundation of the retry precondition gate that records
``prior_attempts`` entries onto a spec before the loop jumps back to Step 7.

Design notes
============

* We do NOT round-trip the whole file through ``yaml.dump`` — only the
  frontmatter block between the first two ``---`` lines is re-serialised. The
  body (including trailing whitespace, emoji, and Polish diacritics) is
  preserved exactly as read from disk.
* Atomic writes: the new contents are written to a sibling temp file and
  swapped into place with ``os.replace`` so a crash mid-write cannot leave a
  half-rewritten spec.
* A ``yaml.SafeDumper`` is used with ``sort_keys=False`` and
  ``allow_unicode=True`` to keep ordering stable and avoid mojibake.
* Overflow of ``prior_attempts`` past the configured cap rotates the oldest
  entries to ``<spec-stem>.attempts-archive.json`` as an append-only list —
  preserving full history without bloating the spec.

Public API
----------

* :func:`parse_spec_file` — read frontmatter + body (returns both plus the raw
  frontmatter text for debugging).
* :func:`write_spec_frontmatter` — read-modify-write helper. Takes a mutator
  callable that receives the parsed dict and returns the updated dict.
* :func:`append_prior_attempt` — high-level helper the retry gate calls to
  record a single attempt entry, rotating to the archive when the cap is
  exceeded.
* :func:`load_attempts_history` — CLI helper that returns the combined list
  of frontmatter + archive attempts in chronological order.
* :func:`tracking_enabled` — returns ``False`` when the spec opts out via
  ``prior_attempts_tracking: false``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

try:
    from vocabulary import concept_map
except ImportError:  # portable project-copy fallback
    concept_map = None


DEFAULT_MAX_PRIOR_ATTEMPTS = 10

# SPEC-210 — a draft's missing promotion rationale is observable, while a
# declared rationale is a deterministic write-boundary gate.  This vocabulary
# intentionally describes promotion readiness only; apply-time constraints
# (for example ``propose-only``) belong to release/application policy.
PROMOTION_GAP_KINDS = frozenset({
    "awaiting_upstream_spec",
    "awaiting_authorization",
    "awaiting_external_precondition",
    "incomplete_content",
    "awaiting_decision",
})

_FALLBACK_SPEC_STATUSES = frozenset({
    "draft",
    "planned",
    "ready",
    "in_progress",
    "blocked",
    "done",
    "superseded",
    "closed",
    "active",    # type: nfr specs only — constraint is in effect
    "retired",   # type: nfr specs only — constraint no longer applies
})

# The registry is canonical. The fallback keeps older copied kits importable.
try:
    _registry_statuses = (concept_map() if concept_map else {}).get("status", {}).get("values", [])
    VALID_SPEC_STATUSES: frozenset = frozenset(_registry_statuses) or _FALLBACK_SPEC_STATUSES
except Exception:
    VALID_SPEC_STATUSES = _FALLBACK_SPEC_STATUSES

NFR_FAMILY_STATUSES: frozenset = frozenset({
    "active",
    "retired",
})

# Board labels use registry-derived help instead of a second prose definition.
try:
    _status_definition = (concept_map() if concept_map else {}).get("status", {}).get("definition", "")
except Exception:
    _status_definition = ""
STATUS_SEMANTICS: dict[str, str] = {
    status: _status_definition or "Stored lifecycle state; see vocabulary-registry.yaml."
    for status in VALID_SPEC_STATUSES
}


def is_nfr_family(frontmatter: Dict[str, Any] | None) -> bool:
    """Return True for standing NFR constraints and dated NFR run specs.

    NFR-family membership is intentionally broader than ``type: nfr`` because
    dated verification runs may be ``type: task`` while still carrying an
    ``NFR-`` ID.
    """
    if not isinstance(frontmatter, dict):
        return False
    spec_id = frontmatter.get("id")
    spec_type = frontmatter.get("type")
    return (
        isinstance(spec_id, str) and spec_id.startswith("NFR-")
    ) or spec_type == "nfr"


# -- SPEC-NS-KIT-352: the `superseded_by` pointer --------------------------------------------
#
# One parser for every consumer (validator, run-state explanation, board, transition tool,
# replacement). It never raises: a malformed value is returned as an `error` string.

SUPERSEDED_BY_FIELD = "superseded_by"
_SUPERSEDED_BY_MAX_ID_LENGTH = 128
_SPEC_ID_MENTION_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-[0-9]+\b")


def is_spec_id_shape(value: Any) -> bool:
    """A spec-shaped ID (`SPEC-190-001`, `FART-TEST-001`, `BUG-NS-KIT-006`), checked in linear time.

    Segments are split on `-`: the first starts with an uppercase letter, every segment is
    uppercase letters/digits, and the last is all digits. This is the anchored form of the
    ID shape `lifecycle` already extracts, without a backtracking regular expression.
    """
    if not isinstance(value, str) or not value or len(value) > _SUPERSEDED_BY_MAX_ID_LENGTH:
        return False
    parts = value.split("-")
    if len(parts) < 2 or not parts[0][:1].isascii() or not parts[0][:1].isupper():
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    if any(not part or not set(part) <= allowed for part in parts):
        return False
    return parts[-1].isdigit()


@dataclass(frozen=True)
class SupersededBy:
    """The parsed `superseded_by` value.

    `targets` is an ordered tuple of `(project or None, spec)` pairs; a local ID has project
    `None` and a qualified entry an upper-cased project name (the `requires_specs` convention).
    `error` is set (and `targets` empty) when the value does not parse; `mentioned_ids`
    lists spec-shaped IDs found in a malformed value, for a suggested fix.
    """

    present: bool
    targets: Tuple[Tuple[Optional[str], str], ...] = ()
    error: Optional[str] = None
    mentioned_ids: Tuple[str, ...] = ()


def _superseded_by_mentions(value: Any) -> Tuple[str, ...]:
    try:
        text = json.dumps(value, default=str) if not isinstance(value, str) else value
    except (TypeError, ValueError):
        text = ""
    return tuple(dict.fromkeys(_SPEC_ID_MENTION_RE.findall(text[:2000])))[:8]


def parse_superseded_by_value(value: Any) -> SupersededBy:
    """Parse one present `superseded_by` value (a local ID, or a non-empty list of IDs/mappings)."""
    def bad(message: str) -> SupersededBy:
        return SupersededBy(True, (), message, _superseded_by_mentions(value))

    try:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return bad("superseded_by is empty")
            if not is_spec_id_shape(text):
                return bad("superseded_by must be a spec ID or a list of spec IDs / {project, spec} mappings, "
                           "not free text")
            return SupersededBy(True, ((None, text),))
        if not isinstance(value, list):
            kind = "null" if value is None else type(value).__name__
            return bad(f"superseded_by must be a spec ID or a non-empty list, got {kind}")
        if not value:
            return bad("superseded_by list is empty")
        targets: list[Tuple[Optional[str], str]] = []
        for index, entry in enumerate(value):
            if isinstance(entry, str):
                text = entry.strip()
                if not is_spec_id_shape(text):
                    return bad(f"superseded_by[{index}] must be a spec ID, not {entry!r}"[:240])
                targets.append((None, text))
                continue
            if not isinstance(entry, Mapping):
                return bad(f"superseded_by[{index}] must be a spec ID or a {{project, spec}} mapping")
            unknown = sorted(str(key) for key in entry if key not in ("project", "spec"))
            if unknown:
                return bad(f"superseded_by[{index}] has unknown key(s): {', '.join(unknown)}")
            project, spec = entry.get("project"), entry.get("spec")
            if not isinstance(project, str) or not project.strip():
                return bad(f"superseded_by[{index}].project must be a non-empty string")
            if not isinstance(spec, str) or not is_spec_id_shape(spec.strip()):
                return bad(f"superseded_by[{index}].spec must be a spec ID")
            targets.append((project.strip().upper(), spec.strip()))
        return SupersededBy(True, tuple(targets))
    except Exception as exc:  # noqa: BLE001 - the parser never raises
        return SupersededBy(True, (), f"superseded_by could not be read: {type(exc).__name__}")


def parse_superseded_by(frontmatter: Mapping[str, Any] | None) -> SupersededBy:
    """Parse `superseded_by` from a frontmatter mapping; absence is `present=False`."""
    if not isinstance(frontmatter, Mapping) or SUPERSEDED_BY_FIELD not in frontmatter:
        return SupersededBy(False)
    return parse_superseded_by_value(frontmatter.get(SUPERSEDED_BY_FIELD))


def superseded_by_allowed(frontmatter: Mapping[str, Any] | None, status: Any = None) -> bool:
    """The pointer belongs on `superseded` specs, and on NFR-family `retired` specs (Q3)."""
    status = frontmatter.get("status") if status is None and isinstance(frontmatter, Mapping) else status
    if status == "superseded":
        return True
    return status == "retired" and is_nfr_family(dict(frontmatter) if isinstance(frontmatter, Mapping) else None)


def superseded_by_text(target: Tuple[Optional[str], str]) -> str:
    project, spec = target
    return f"{project}:{spec}" if project else spec


def superseded_by_payload(targets: Iterable[Tuple[Optional[str], str]]) -> list[dict[str, Any]]:
    """The normalised targets as JSON rows (transition payloads, board projection)."""
    return [{"project": project, "spec": spec} for project, spec in targets]


def superseded_by_frontmatter_value(targets: Iterable[Tuple[Optional[str], str]]) -> Any:
    """The value written to frontmatter: a scalar for one local ID, else a list."""
    rows = list(targets)
    if len(rows) == 1 and rows[0][0] is None:
        return rows[0][1]
    return [spec if project is None else {"project": project, "spec": spec} for project, spec in rows]


def parse_superseded_by_cli(values: Iterable[str]) -> SupersededBy:
    """`--superseded-by ID` or `PROJECT:ID` (repeatable) to the parsed pointer."""
    entries: list[Any] = []
    for raw in values:
        text = str(raw).strip()
        if ":" in text:
            project, _, spec = text.partition(":")
            entries.append({"project": project.strip(), "spec": spec.strip()})
        else:
            entries.append(text)
    return parse_superseded_by_value(entries)


def allowed_statuses_for_spec(frontmatter: Dict[str, Any] | None) -> frozenset:
    """Return valid lifecycle statuses for a specific spec frontmatter."""
    if is_nfr_family(frontmatter):
        return NFR_FAMILY_STATUSES
    return VALID_SPEC_STATUSES


def status_error_for_spec(frontmatter: Dict[str, Any] | None, status: str) -> str | None:
    """Return a status validation error for this spec, or None when valid."""
    if is_nfr_family(frontmatter) and status not in NFR_FAMILY_STATUSES:
        return (
            "NFR-family specs (id starts with NFR- or type is nfr) must use "
            f"status active or retired; got {status}"
        )
    if status not in VALID_SPEC_STATUSES:
        valid_sorted = sorted(VALID_SPEC_STATUSES)
        return f"invalid status {status!r} — valid values: {', '.join(valid_sorted)}"
    return None


def promotion_gap_error(
    frontmatter: Mapping[str, Any],
    *,
    specs_dir: Path | None = None,
) -> str | None:
    """Return a promotion refusal for an unresolved declared gap.

    ``None`` means no declared gap blocks the draft -> ready transition.  An
    absent field is deliberately not treated as a gap: callers report it as an
    unclassified draft instead.  A waiver is explicit and carries its reason.
    """
    gap = frontmatter.get("promotion_gap")
    if gap is None:
        return None
    if not isinstance(gap, Mapping):
        return "promotion_gap must be a mapping with kind and reason"
    kind = gap.get("kind")
    reason = gap.get("reason")
    if kind not in PROMOTION_GAP_KINDS:
        return "promotion_gap kind must be one of: " + ", ".join(sorted(PROMOTION_GAP_KINDS))
    if not isinstance(reason, str) or not reason.strip():
        return f"promotion_gap {kind} requires a non-empty reason"
    waiver = gap.get("waived_reason")
    if isinstance(waiver, str) and waiver.strip():
        return None
    if kind != "awaiting_upstream_spec":
        if gap.get("resolved") is True:
            return None
        return f"promotion refused: unresolved promotion_gap {kind}: {reason}"

    upstream = gap.get("upstream_spec")
    if not isinstance(upstream, str) or not upstream.strip():
        return "promotion_gap awaiting_upstream_spec requires upstream_spec"
    if specs_dir is None:
        return (
            f"promotion refused: unresolved promotion_gap {kind}: {reason} "
            "(operator-resolved: registry unavailable)"
        )
    # Lazy import avoids making the low-level frontmatter parser depend on a
    # registry when it is used in portable project copies.
    try:
        from dependency_registry import DependencyRegistryResolver
        resolution = DependencyRegistryResolver(specs_dir, cache_seconds=0).resolve([upstream])
    except Exception:
        resolution = None
    record = resolution.resolved.get(upstream) if resolution is not None else None
    if record is not None and record.status == "done":
        return None
    suffix = "operator-resolved: upstream spec is unreachable"
    if record is not None:
        suffix = f"upstream spec {upstream} status is {record.status}"
    return f"promotion refused: unresolved promotion_gap {kind}: {reason} ({suffix})"


def promotion_transition_error(
    frontmatter: Mapping[str, Any],
    target_status: str,
    *,
    specs_dir: Path | None = None,
) -> str | None:
    """Return the shared write-boundary refusal for a draft -> ready change."""
    if str(frontmatter.get("status", "")).lower() != "draft" or target_status != "ready":
        return None
    return promotion_gap_error(frontmatter, specs_dir=specs_dir)


def promotion_gap_summary(frontmatters: List[Mapping[str, Any]]) -> dict[str, Any]:
    """Return draft gap counts with a shared denominator and N/A empty rate."""
    drafts = [fm for fm in frontmatters if str(fm.get("status", "")).lower() == "draft"]
    denominator = len(drafts)
    counts: dict[str, int] = {kind: 0 for kind in sorted(PROMOTION_GAP_KINDS)}
    counts["unclassified"] = 0
    for fm in drafts:
        gap = fm.get("promotion_gap")
        kind = gap.get("kind") if isinstance(gap, Mapping) else None
        counts[kind if kind in PROMOTION_GAP_KINDS else "unclassified"] += 1
    return {
        "denominator": denominator,
        "by_kind": {
            kind: {"numerator": count, "denominator": denominator,
                   "rate": "N/A" if not denominator else count / denominator}
            for kind, count in counts.items()
        },
    }


def touches_tokens(touches: Any) -> set[str]:
    """Return scope-matchable tokens extracted from a spec's ``touches:`` list."""
    import re

    tokens: set[str] = set()
    if not isinstance(touches, list):
        return tokens
    for item in touches:
        if isinstance(item, str):
            for part in re.split(r"[/._\\-]", item.lower()):
                if len(part) > 2:
                    tokens.add(part)
    return tokens


def nfr_match_reasons(spec: Dict[str, Any], nfr: Dict[str, Any]) -> list[str]:
    """Return the canonical mechanical NFR-match reasons for ``spec``.

    Empty ``scope_tags`` is deliberately conservative and therefore matches every
    candidate.  This is the one matcher shared by the impact report and static
    reconciliation gate.
    """
    raw_tags = nfr.get("scope_tags") or []
    scope_tags = {str(tag).lower().strip() for tag in raw_tags if isinstance(tag, str)}
    if not scope_tags:
        return ["no scope_tags on NFR — conservative, all non-done specs returned"]

    reasons: list[str] = []
    domain = str(spec.get("domain") or "").lower().strip()
    if domain and domain in scope_tags:
        reasons.append(f"domain:{domain}")
    layer = spec.get("layer")
    if layer is not None and f"layer-{layer}" in scope_tags:
        reasons.append(f"layer:{layer}")
    matched = touches_tokens(spec.get("touches")) & scope_tags
    if matched:
        reasons.append(f"touches:{','.join(sorted(matched))}")
    return reasons


def nfr_binding_ids(nfr: Dict[str, Any]) -> set[str]:
    """Return an NFR's own ID plus its explicitly declared top-level parent."""
    ids = {str(nfr.get("id", "")).strip()}
    parent = nfr.get("parent")
    if isinstance(parent, str) and parent.strip():
        ids.add(parent.strip())
    return ids - {""}


def nfr_is_bound_or_waived(spec: Dict[str, Any], nfr: Dict[str, Any]) -> bool:
    """Whether a matching NFR is truthfully bound or explicitly waived."""
    accepted_ids = nfr_binding_ids(nfr)
    bindings = spec.get("nfrs") or []
    if isinstance(bindings, list) and any(str(item).strip() in accepted_ids for item in bindings):
        return True
    waivers = spec.get("nfr_waivers") or []
    return isinstance(waivers, list) and any(
        isinstance(item, dict)
        and str(item.get("id", "")).strip() in accepted_ids
        and isinstance(item.get("reason"), str)
        and bool(item["reason"].strip())
        for item in waivers
    )


# Canonical valid display states for board columns.
# Single source of truth consumed by board.py (_apply_column_override) and
# validate_specs.py (validate_config_file).
VALID_COLUMN_STATES: frozenset = frozenset({"expanded", "collapsed", "hidden"})


def check_column_override(override: object) -> list:
    """Validate a ``board_column_defaults`` override mapping.

    Returns a list of human-readable problem strings.  An empty list means
    the override is valid.  Callers should handle the absent-override case
    (``None``) before calling this function.

    The override must be a dict with optional sub-keys:

    * ``default_state`` — mapping of status-id → display state.  Each id
      must be a canonical spec status; each value must be one of
      ``expanded``, ``collapsed``, or ``hidden``.
    * ``order`` — list of all 9 canonical status ids in the desired column
      order.  Must be a full permutation (no missing, no extra, no dups).

    Extra keys are silently ignored (forward-compatibility).
    """
    problems: list = []

    if not isinstance(override, dict):
        problems.append("board_column_defaults must be a mapping")
        return problems

    # --- Validate default_state ---
    raw_states = override.get("default_state")
    if raw_states is not None:
        if not isinstance(raw_states, dict):
            problems.append("board_column_defaults.default_state must be a mapping")
        else:
            for col_id, state in raw_states.items():
                if col_id not in VALID_SPEC_STATUSES:
                    problems.append(
                        f"board_column_defaults.default_state has unknown status {col_id!r}"
                        f" (valid: {', '.join(sorted(VALID_SPEC_STATUSES))})"
                    )
                elif state not in VALID_COLUMN_STATES:
                    problems.append(
                        f"board_column_defaults.default_state[{col_id!r}] has invalid value"
                        f" {state!r} — must be one of: expanded, collapsed, hidden"
                    )

    # --- Validate order ---
    raw_order = override.get("order")
    if raw_order is not None:
        if not isinstance(raw_order, list):
            problems.append("board_column_defaults.order must be a list")
        elif set(raw_order) != set(VALID_SPEC_STATUSES) or len(raw_order) != len(VALID_SPEC_STATUSES):
            missing = sorted(set(VALID_SPEC_STATUSES) - set(raw_order))
            extra = sorted(set(raw_order) - set(VALID_SPEC_STATUSES))
            problems.append(
                "board_column_defaults.order must be a full permutation of all"
                f" {len(VALID_SPEC_STATUSES)} canonical statuses"
                f" (missing={missing}, extra={extra})"
            )

    return problems


# ---------------------------------------------------------------------------
# SPEC-419 / SPEC-420: project-configurable spec metadata policy
# ---------------------------------------------------------------------------
#
# One shared policy reader and checker for ``spec_metadata.fields.<name>``.
# ``version`` (SPEC-419) is the first enforced field; ``tags`` (SPEC-420) shares
# the reader/validator shape and registers its list value rule in
# ``_FIELD_VALUE_RULES``. Every consumer (validators, promotion gate, admission routes, board) calls
# these functions; none re-implements a rule.

SPEC_METADATA_FIELD_NAMES: Tuple[str, ...] = ("version", "tags")
_SPEC_METADATA_FIELD_KEYS = frozenset({"required", "allowed_values"})
# Statuses whose violations are errors (promotion/dispatch); a draft only warns and a
# terminal/other status is audited without rewriting history.
SPEC_METADATA_ENFORCED_STATUSES = frozenset({"planned", "ready", "in_progress"})


@dataclass(frozen=True)
class FieldPolicy:
    """One field's project policy: whether it is required and its optional exact-match allowlist."""

    name: str
    required: bool = False
    allowed_values: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class SpecMetadataPolicy:
    """The parsed ``spec_metadata`` policy of one project; ``errors`` are deterministic config diagnostics."""

    fields: Mapping[str, FieldPolicy]
    errors: Tuple[str, ...] = ()

    def field(self, name: str) -> FieldPolicy:
        return self.fields.get(name) or FieldPolicy(name)

    @property
    def customised(self) -> bool:
        return bool(self.errors) or any(
            item.required or item.allowed_values is not None for item in self.fields.values()
        )


DEFAULT_SPEC_METADATA_POLICY = SpecMetadataPolicy({})


def parse_spec_metadata_policy(config: Any) -> SpecMetadataPolicy:
    """Read ``spec_metadata.fields.<name>.{required,allowed_values}`` from a parsed project config.

    Missing configuration means every field is optional and unrestricted; nothing is inferred
    from a project or release. Malformed configuration yields deterministic ``errors`` (and
    the offending field falls back to its default so one bad field never masks another).
    """
    block = config.get("spec_metadata") if isinstance(config, Mapping) else None
    if block is None:
        return DEFAULT_SPEC_METADATA_POLICY
    errors: List[str] = []
    fields: Dict[str, FieldPolicy] = {}
    if not isinstance(block, Mapping):
        return SpecMetadataPolicy({}, ("spec_metadata must be a mapping",))
    for key in block:
        if key != "fields":
            errors.append(f"spec_metadata has unknown key {key!r} (expected: fields)")
    raw_fields = block.get("fields")
    if raw_fields is None:
        return SpecMetadataPolicy({}, tuple(errors))
    if not isinstance(raw_fields, Mapping):
        return SpecMetadataPolicy({}, tuple(errors) + ("spec_metadata.fields must be a mapping",))
    for name, raw in raw_fields.items():
        where = f"spec_metadata.fields.{name}"
        if name not in SPEC_METADATA_FIELD_NAMES:
            errors.append(f"{where}: unknown field (supported: {', '.join(SPEC_METADATA_FIELD_NAMES)})")
            continue
        if raw is None:
            fields[name] = FieldPolicy(name)
            continue
        if not isinstance(raw, Mapping):
            errors.append(f"{where} must be a mapping")
            continue
        for key in raw:
            if key not in _SPEC_METADATA_FIELD_KEYS:
                errors.append(f"{where} has unknown key {key!r} (expected: required, allowed_values)")
        required = raw.get("required", False)
        if required is None:
            required = False
        if not isinstance(required, bool):
            errors.append(f"{where}.required must be a boolean, got {type(required).__name__}")
            required = False
        allowed = raw.get("allowed_values")
        allowed_tuple: Optional[Tuple[str, ...]] = None
        if allowed is not None:
            problems = _allowlist_problems(allowed)
            if problems:
                errors.extend(f"{where}.allowed_values {problem}" for problem in problems)
            else:
                allowed_tuple = tuple(allowed)
        fields[name] = FieldPolicy(name, required, allowed_tuple)
    return SpecMetadataPolicy(fields, tuple(errors))


def _allowlist_problems(allowed: Any) -> List[str]:
    if not isinstance(allowed, list):
        return [f"must be null or a list of strings, got {type(allowed).__name__}"]
    if not allowed:
        return ["must not be empty (use null for unrestricted values)"]
    problems: List[str] = []
    for index, item in enumerate(allowed):
        if not isinstance(item, str):
            problems.append(f"[{index}] must be a string, got {type(item).__name__}")
        elif not item.strip():
            problems.append(f"[{index}] must not be blank")
        elif item != item.strip():
            problems.append(f"[{index}] {item!r} must not have leading or trailing whitespace")
    if not problems:
        duplicates = sorted({item for item in allowed if allowed.count(item) > 1})
        if duplicates:
            problems.append("has duplicate entries: " + ", ".join(repr(item) for item in duplicates))
    return problems


def load_spec_metadata_policy(config_path: Path | None) -> SpecMetadataPolicy:
    """Load the policy from one project's own ``config.yaml`` (no config -> defaults).

    ``config.yaml`` is a multi-document stream; top-level mappings are merged. A file that is
    not valid YAML yields defaults unless it visibly declares ``spec_metadata:``, in which case
    the policy is a configuration error (it must not silently turn enforcement off).
    """
    if config_path is None:
        return DEFAULT_SPEC_METADATA_POLICY
    # One parse per (file, mtime, size): a directory or staged validation reads the policy once, not per spec.
    try:
        stat = Path(config_path).stat()
        key = (str(config_path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return DEFAULT_SPEC_METADATA_POLICY
    cached = _POLICY_CACHE.get(key)
    if cached is None:
        cached = _load_spec_metadata_policy_uncached(Path(config_path))
        if len(_POLICY_CACHE) > 64:
            _POLICY_CACHE.clear()
        _POLICY_CACHE[key] = cached
    return cached


_POLICY_CACHE: Dict[Tuple[str, int, int], SpecMetadataPolicy] = {}


def _load_spec_metadata_policy_uncached(config_path: Path) -> SpecMetadataPolicy:
    try:
        text = Path(config_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return DEFAULT_SPEC_METADATA_POLICY
    merged: Dict[str, Any] = {}
    try:
        for document in yaml.safe_load_all(text):
            if isinstance(document, dict):
                merged.update(document)
    except yaml.YAMLError as exc:
        if any(line.startswith("spec_metadata:") for line in text.splitlines()):
            return SpecMetadataPolicy({}, (f"config.yaml is not valid YAML, so spec_metadata cannot be read: {type(exc).__name__}",))
        return DEFAULT_SPEC_METADATA_POLICY
    return parse_spec_metadata_policy(merged)


def project_config_path_for_specs_dir(specs_dir: Path) -> Path:
    """The project's ``config.yaml`` beside its specs directory (same rule as ``spec_artifacts.project_config_path``)."""
    specs_dir = Path(specs_dir)
    return (specs_dir.parent if specs_dir.name == "specs" else specs_dir) / "config.yaml"


def spec_metadata_policy_for_specs_dir(specs_dir: Path) -> SpecMetadataPolicy:
    return load_spec_metadata_policy(project_config_path_for_specs_dir(specs_dir))


def _scalar_label_problem(name: str, value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return f"{name} must be a string label, got {type(value).__name__}: {value!r}"
    if not value.strip():
        return f"{name} must not be blank"
    if value != value.strip():
        return f"{name} {value!r} must not have leading or trailing whitespace"
    return None


def _tag_list_problem(name: str, value: Any) -> Optional[str]:
    """SPEC-420: ``tags`` is a list of unique, nonblank, unpadded, case-sensitive strings (no splitting or folding)."""
    if not isinstance(value, list):
        return f"{name} must be a list of strings, got {type(value).__name__}: {value!r}"
    for index, item in enumerate(value):
        problem = _scalar_label_problem(f"{name}[{index}]", item)
        if problem:
            return problem
    duplicates = sorted({item for item in value if value.count(item) > 1})
    if duplicates:
        return f"{name} has duplicate entries: " + ", ".join(repr(item) for item in duplicates)
    return None


# field name -> value rule returning a problem string or None for one present, non-null value.
_FIELD_VALUE_RULES: Dict[str, Callable[[str, Any], Optional[str]]] = {
    "version": _scalar_label_problem,
    "tags": _tag_list_problem,
}
# Multi-valued fields: every member is checked against the allowlist, and an empty list means unassigned.
_LIST_FIELDS = frozenset({"tags"})


def spec_metadata_problems(
    frontmatter: Mapping[str, Any], policy: SpecMetadataPolicy | None = None,
) -> List[str]:
    """Severity-free policy violations of ``frontmatter`` (config errors first), in stable order.

    A missing or YAML-null value is *unassigned*: fine unless the field is required. A present
    value must satisfy the field's value rule and, when an allowlist is set, match it exactly
    (labels are opaque and case-sensitive; no ordering or SemVer is applied).
    """
    policy = policy or DEFAULT_SPEC_METADATA_POLICY
    problems = [f"spec_metadata policy: {error}" for error in policy.errors]
    for name, rule in _FIELD_VALUE_RULES.items():
        field_policy = policy.field(name)
        value = frontmatter.get(name)
        if value is None or (name in _LIST_FIELDS and value == []):
            if field_policy.required:
                problems.append(
                    f"spec metadata: {name} is required by project policy "
                    f"(spec_metadata.fields.{name}.required: true)"
                )
            continue
        problem = rule(name, value)
        if problem:
            problems.append(f"spec metadata: {problem}")
        elif field_policy.allowed_values is not None:
            for member in (value if name in _LIST_FIELDS else [value]):
                if member not in field_policy.allowed_values:
                    problems.append(
                        f"spec metadata: {name} {member!r} is not allowed by project policy "
                        f"(allowed: {', '.join(field_policy.allowed_values)})"
                    )
    return problems


def spec_metadata_findings(
    frontmatter: Mapping[str, Any], policy: SpecMetadataPolicy | None = None,
) -> List[str]:
    """``spec_metadata_problems`` with the validator's severity convention.

    planned/ready/in_progress -> error; draft -> ``WARNING:``; any other (terminal or held)
    status -> ``WARNING: audit:`` so history stays readable and is never rewritten.
    """
    status = frontmatter.get("status") if isinstance(frontmatter.get("status"), str) else None
    findings = []
    for message in spec_metadata_problems(frontmatter, policy):
        if status in SPEC_METADATA_ENFORCED_STATUSES:
            findings.append(message)
        elif status == "draft":
            findings.append("WARNING: " + message)
        else:
            findings.append(f"WARNING: audit: {message} (status {status}; history is not rewritten)")
    return findings


def spec_metadata_audit(
    specs: Iterable[Mapping[str, Any]], policy: SpecMetadataPolicy | None = None,
) -> List[Dict[str, Any]]:
    """Specs that violate ``policy`` today, for listing before enforcement is opted into (read-only)."""
    rows = []
    for fm in sorted(specs, key=lambda item: str(item.get("id", ""))):
        problems = spec_metadata_problems(fm, policy)
        if problems:
            status = str(fm.get("status", ""))
            severity = "error" if status in SPEC_METADATA_ENFORCED_STATUSES else (
                "warning" if status == "draft" else "audit")
            rows.append({"id": str(fm.get("id", "")), "status": status, "severity": severity, "problems": problems})
    return rows


class FrontmatterError(ValueError):
    """Raised when a spec file has malformed or missing YAML frontmatter."""


@dataclass
class ParsedSpec:
    """In-memory view of a spec file, frontmatter split from body."""

    frontmatter: Dict[str, Any]
    body: str                # everything after the closing --- (newline included)
    raw_frontmatter: str     # original frontmatter text (for debugging)
    end_delim_trailing_newline: bool  # whether the closing --- was followed by \n


# ---------------------------------------------------------------------------
# Low-level parse / write
# ---------------------------------------------------------------------------


def _split_frontmatter(content: str) -> Tuple[str, str, bool]:
    """Split raw file contents into (frontmatter_text, body, end_delim_trailing_newline).

    ``body`` begins with a leading newline when the closing ``---`` is followed
    by one in the original file; this is preserved on write so we do not
    introduce or strip trailing newlines.

    Raises :class:`FrontmatterError` if the file is missing a frontmatter
    block — callers that need a permissive mode should catch the exception.
    """
    if not content:
        raise FrontmatterError("spec file is empty")

    lines = content.split("\n")
    if not lines or lines[0].strip() != "---":
        raise FrontmatterError("missing opening frontmatter delimiter ('---')")

    end_idx: Optional[int] = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx is None:
        raise FrontmatterError("missing closing frontmatter delimiter ('---')")

    fm_text = "\n".join(lines[1:end_idx])
    # Everything after the closing --- line. We keep the leading newline so
    # body reconstruction is byte-exact when joined back with the delimiter.
    body_lines = lines[end_idx + 1:]
    # str.split preserves a trailing empty element when the source ended in
    # "\n"; joining body_lines with "\n" therefore keeps the original shape.
    body = "\n".join(body_lines)

    # Detect whether the closing --- line had a trailing newline in the
    # original. body_lines has at least one element (possibly empty) if the
    # source had "\n" after ---. If body_lines == [] the source ended with
    # the closing --- and no newline.
    end_delim_trailing_newline = len(body_lines) > 0

    return fm_text, body, end_delim_trailing_newline


def parse_spec_file(spec_file: Path) -> ParsedSpec:
    """Read ``spec_file`` and return its parsed frontmatter + raw body.

    Raises :class:`FrontmatterError` for malformed / missing frontmatter or
    invalid YAML.
    """
    try:
        content = spec_file.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FrontmatterError(f"spec file not found: {spec_file}") from exc

    fm_text, body, end_nl = _split_frontmatter(content)

    try:
        parsed = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError as exc:
        raise FrontmatterError(f"invalid YAML frontmatter: {exc}") from exc

    if not isinstance(parsed, dict):
        raise FrontmatterError("frontmatter must be a YAML mapping")

    return ParsedSpec(
        frontmatter=parsed,
        body=body,
        raw_frontmatter=fm_text,
        end_delim_trailing_newline=end_nl,
    )


class _IndentedSafeDumper(yaml.SafeDumper):
    """Keep sequence entries inside their mapping field for small kit readers."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, indentless=False)


def _serialise_frontmatter(data: Dict[str, Any]) -> str:
    """Serialise a frontmatter dict back to YAML text.

    ``sort_keys=False`` preserves insertion order so the output is stable for
    humans reviewing diffs. ``allow_unicode=True`` keeps Polish diacritics and
    emoji readable in the file (safe_dump would otherwise escape them).
    """
    text = yaml.dump(
        data,
        Dumper=_IndentedSafeDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10_000,  # prevent line-wrap of long strings (e.g., event summaries)
    )
    # The small projection reader recognizes a standalone mapping header. Keep
    # that header even for an empty/scalar value so malformed declarations reach
    # its existing refusal path rather than disappearing as an absent field.
    lines = text.splitlines(keepends=True)
    prefix = "verifier_evidence_projection:"
    for index, line in enumerate(lines):
        if line.startswith(prefix) and line[len(prefix):].strip():
            end = index + 1
            while end < len(lines) and (not lines[end].strip() or lines[end].startswith(" ")):
                end += 1
            value = line[len(prefix):].lstrip()
            lines[index:end] = [prefix + "\n", "  " + value] + ["  " + item for item in lines[index + 1:end]]
            text = "".join(lines)
            break
    # The safe dumper terminates with "\n" — keep that; the outer reassembly
    # adds the closing --- on the next line.
    return text


def _atomic_write(target: Path, data: str) -> None:
    """Write ``data`` to ``target`` atomically.

    The temp file lives in the same directory as ``target`` so ``os.replace``
    is guaranteed to be atomic on POSIX and modern Windows.
    """
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(directory),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise


def write_spec_frontmatter(
    spec_file: Path,
    mutator: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> ParsedSpec:
    """Read ``spec_file``, hand the frontmatter dict to ``mutator``, write back.

    The mutator MUST return the (possibly modified) frontmatter dict. The body
    is preserved byte-for-byte.

    Returns the updated :class:`ParsedSpec` so the caller can observe the
    post-write state without a second read.
    """
    parsed = parse_spec_file(spec_file)
    from project_spec_rules import capture_for_spec, verify_current
    project_policy = capture_for_spec(spec_file)
    policy_spec_bytes = spec_file.read_bytes() if project_policy.enabled else None
    new_fm = mutator(dict(parsed.frontmatter))
    if not isinstance(new_fm, dict):
        raise FrontmatterError("mutator must return a dict")
    risk_findings = risk_tier_field_findings(new_fm)
    if risk_findings:
        raise FrontmatterError('; '.join(risk_findings))

    # This is the write boundary shared by lifecycle and coordinator helpers.
    # Refuse before serialisation or atomic replacement so every supported
    # caller leaves the persisted frontmatter byte-for-byte unchanged.
    refusal = promotion_transition_error(
        parsed.frontmatter,
        str(new_fm.get("status", "")),
        specs_dir=spec_file.parent,
    )
    if refusal:
        raise FrontmatterError(refusal)

    if 'attested_evidence' in new_fm or 'attested_evidence' in parsed.frontmatter:
        from validate_specs import validate_attested_evidence
        findings = validate_attested_evidence(new_fm, parsed.body, spec_file,
                                              previous_frontmatter=parsed.frontmatter)
        if findings:
            raise FrontmatterError('; '.join(findings))

    if new_fm.get("status") in {"planned", "ready"} and new_fm.get("status") != parsed.frontmatter.get("status"):
        from validate_specs import validate_state_rationale_admission, validate_draft_formats
        findings = validate_state_rationale_admission(new_fm, parsed.body, spec_file)
        from ac_literal_pins import findings as ac_pin_findings
        findings = list(dict.fromkeys(findings + validate_draft_formats(new_fm, parsed.body, spec_file, promotion=True)))
        findings = list(dict.fromkeys(findings + ac_pin_findings(new_fm, parsed.body, promotion=True)))
        fatal = [finding for finding in findings if not finding.startswith("WARNING: ")]
        if fatal:
            raise FrontmatterError("; ".join(fatal))

    fm_text = _serialise_frontmatter(new_fm)
    if parsed.end_delim_trailing_newline:
        new_content = f"---\n{fm_text}---\n{parsed.body}"
    else:
        new_content = f"---\n{fm_text}---{parsed.body}"

    from validate_specs import validate_project_spec_rules, parse_frontmatter_and_body
    policy_fm, policy_body = new_fm, parsed.body
    if project_policy.enabled:
        policy_fm, policy_body, prospective_errors, _ = parse_frontmatter_and_body(new_content)
        if prospective_errors:
            raise FrontmatterError('project-spec-rule-invalid: prospective spec cannot be parsed')
    policy_findings = verify_current(project_policy, spec_file.parent.parent / "config.yaml")
    policy_findings += validate_project_spec_rules(policy_fm, policy_body, spec_file, policy_bundle=project_policy,
        current_content=new_content,
        promotion=new_fm.get("status") in {"planned", "ready"} and new_fm.get("status") != parsed.frontmatter.get("status"))
    fatal_policy = [item for item in policy_findings if not item.startswith("WARNING: ")]
    if fatal_policy:
        raise FrontmatterError("; ".join(fatal_policy))

    fingerprint_metadata = os.environ.get("NIGHTSHIFT_SOURCE_FINGERPRINTS")
    if fingerprint_metadata:
        try:
            from source_fingerprints import verify_fingerprint
            ok, detail = verify_fingerprint(Path(fingerprint_metadata), spec_file)
        except Exception as exc:
            raise FrontmatterError(f"source fingerprint check failed: {exc}") from exc
        if not ok:
            raise FrontmatterError(
                "source fingerprint stale: "
                f"owner={detail.get('owner')} risk={detail.get('risk')} "
                f"evidence={detail.get('evidence')} suggested_fix={detail.get('suggested_fix')}"
            )

    policy_changed = verify_current(project_policy, spec_file.parent.parent / "config.yaml")
    if policy_spec_bytes is not None and spec_file.read_bytes() != policy_spec_bytes:
        policy_changed.append("project-spec-rule-source-changed: spec changed during mutation")
    if policy_changed:
        raise FrontmatterError("; ".join(policy_changed))
    _atomic_write(spec_file, new_content)

    return ParsedSpec(
        frontmatter=new_fm,
        body=parsed.body,
        raw_frontmatter=fm_text,
        end_delim_trailing_newline=parsed.end_delim_trailing_newline,
    )


# ---------------------------------------------------------------------------
# prior_attempts helpers
# ---------------------------------------------------------------------------


def risk_tier_field_findings(frontmatter: Mapping[str, Any]) -> list[str]:
    """Validate optional floor/hint syntax without assigning risk from author fields."""
    allowed = ('low', 'medium', 'high')
    return [field + ': expected low, medium, high or null'
            for field in ('risk_tier_floor', 'risk_tier') if frontmatter.get(field) is not None
            and (type(frontmatter[field]) is not str or frontmatter[field] not in allowed)]


def tracking_enabled(frontmatter: Dict[str, Any]) -> bool:
    """Return ``True`` unless the spec has ``prior_attempts_tracking: false``.

    Default is enabled. Only an explicit ``false`` disables the gate.
    """
    flag = frontmatter.get("prior_attempts_tracking", True)
    if isinstance(flag, bool):
        return flag
    # Be forgiving of string values written by hand.
    if isinstance(flag, str):
        return flag.strip().lower() not in {"false", "no", "0", "off"}
    return True


def _archive_path(spec_file: Path) -> Path:
    """Return the sibling archive path for a spec, e.g. ``SPEC-001.attempts-archive.json``."""
    return spec_file.with_name(f"{spec_file.stem}.attempts-archive.json")


def _read_archive(archive: Path) -> List[Dict[str, Any]]:
    if not archive.exists():
        return []
    try:
        data = json.loads(archive.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict)]


def _write_archive(archive: Path, entries: List[Dict[str, Any]]) -> None:
    _atomic_write(
        archive,
        json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
    )


def append_prior_attempt(
    spec_file: Path,
    entry: Dict[str, Any],
    *,
    max_entries: int = DEFAULT_MAX_PRIOR_ATTEMPTS,
) -> Dict[str, Any]:
    """Append ``entry`` to the spec's ``prior_attempts`` list.

    Returns a dict describing what happened::

        {
            "appended": True,
            "frontmatter_count": <int>,
            "archived_count": <int>,  # entries rotated to the archive this call
            "attempt_number": <int>,  # 1-indexed attempt number just recorded
        }

    When the list exceeds ``max_entries``, the oldest entries are rotated to
    ``<spec>.attempts-archive.json`` (newest ``max_entries`` remain in the
    spec). Archive writes happen BEFORE the spec rewrite so a crash can never
    leave attempts in neither file.

    Raises :class:`FrontmatterError` on parse failure — the caller is expected
    to convert that into a ``prior_attempts_write_failed`` event.
    """
    parsed = parse_spec_file(spec_file)

    existing = parsed.frontmatter.get("prior_attempts") or []
    if not isinstance(existing, list):
        # Corrupt field — normalise to list so the loop can still proceed.
        existing = []

    # Attempt number is 1-indexed and counts EVERY attempt ever recorded
    # (including any already rotated to the archive).
    archive = _archive_path(spec_file)
    archived_so_far = len(_read_archive(archive))
    next_attempt_number = archived_so_far + len(existing) + 1

    new_entry = dict(entry)
    new_entry.setdefault("attempt", next_attempt_number)

    combined = list(existing) + [new_entry]

    archived_this_call = 0
    if len(combined) > max_entries:
        overflow = combined[:-max_entries]
        combined = combined[-max_entries:]
        archived_this_call = len(overflow)
        current_archive = _read_archive(archive)
        current_archive.extend(overflow)
        _write_archive(archive, current_archive)

    def _mutate(fm: Dict[str, Any]) -> Dict[str, Any]:
        fm["prior_attempts"] = combined
        return fm

    write_spec_frontmatter(spec_file, _mutate)

    return {
        "appended": True,
        "frontmatter_count": len(combined),
        "archived_count": archived_this_call,
        "attempt_number": new_entry["attempt"],
    }


def load_attempts_history(spec_file: Path) -> List[Dict[str, Any]]:
    """Return the full attempt history for ``spec_file`` in order (oldest first).

    Combines the archive (older entries) with the in-spec ``prior_attempts``
    (newest entries). Missing files yield empty lists — callers get a usable
    response even for specs that never retried.
    """
    archived: List[Dict[str, Any]] = _read_archive(_archive_path(spec_file))
    try:
        parsed = parse_spec_file(spec_file)
    except FrontmatterError:
        return archived

    in_spec = parsed.frontmatter.get("prior_attempts") or []
    if not isinstance(in_spec, list):
        in_spec = []

    return archived + [entry for entry in in_spec if isinstance(entry, dict)]


# SPEC281: source-role declarations only. Approval and runtime admission remain
# separate parent-owned checks; successfully parsing a block grants no waiver.
ATTESTATION_REASONS = frozenset({
    'not_a_git_repository', 'mutable', 'directory_bounds_exceeded',
    'untracked_member', 'symlink', 'report_root', 'declaration_not_identical',
    'host_only_state', 'live_session',
})
ATTESTED_EVIDENCE_FIELDS = frozenset({'ac', 'clause', 'source', 'reason', 'artifact'})


class AttestedEvidenceError(ValueError):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def attested_ac_texts(spec_text: str) -> dict[str, str]:
    """Return exact AC entries, including continuation lines, outside code fences.

    This is structural extraction, not a claim about semantic independence.
    No wording or checkbox is rewritten. Duplicate IDs refuse rather than pick
    one possible contractual meaning.
    """
    import re
    active = False
    fence = None
    current = None
    rows: dict[str, list[str]] = {}
    for line in spec_text.splitlines(keepends=True):
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            if active and current:
                rows[current].append(line)
            continue
        if fence is not None:
            if active and current:
                rows[current].append(line)
            continue
        if re.match(r'^##\s+Acceptance Criteria\s*$', line.rstrip()):
            if active or rows:
                raise AttestedEvidenceError('attestation_declaration_invalid', 'acceptance criteria are ambiguous')
            active = True
            continue
        if active and re.match(r'^##\s', line):
            break
        if not active:
            continue
        item = re.match(r'^[-*]\s+\[[ xX]\]\s*(?:\*\*)?(AC[1-9][0-9]*)\b', line)
        if item:
            current = item.group(1)
            if current in rows:
                raise AttestedEvidenceError('attestation_declaration_invalid', 'acceptance criterion identity is ambiguous')
            rows[current] = [line]
        elif current:
            rows[current].append(line)
    return {key: ''.join(lines) for key, lines in rows.items()}


def _attested_relative_path(value: Any) -> bool:
    import re
    from pathlib import PurePosixPath
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and not any(c in value for c in ('\\', '\0', '\n', '\r', '$'))
            and not value.startswith(('/', '~')) and not re.match(r'^[A-Za-z]:', value)
            and all(part not in ('', '.', '..') for part in value.split('/'))
            and PurePosixPath(value).as_posix() == value)


def attested_source_is_portable(source: Any) -> bool:
    """Accept identifiers or one existing path_vars root anchor, never host paths."""
    import re
    if not isinstance(source, str):
        return False
    if source.startswith('{{'):
        import path_vars
        match = re.fullmatch(r'\{\{([A-Z_]+)\}\}(?:/(.+))?', source)
        if match is None or match[1] not in path_vars.ANCHOR_NAMES:
            return False
        suffix = match[2]
        return suffix is None or (_attested_relative_path(suffix)
            and not any(character in suffix for character in '{}:'))
    return (_attested_relative_path(source) and not source.lower().startswith('file:')
        and re.fullmatch(r'[\w.][\w./:@-]*', source, re.UNICODE) is not None)


def normalize_attested_evidence(frontmatter: Mapping[str, Any], spec_text: str) -> tuple[dict[str, str], ...]:
    """Validate the closed declaration without reading any source/artifact body.

    Missing is the unused lane. Explicit null/scalar input is malformed; it must
    not disappear into the absent path. Canonical order and exact clause bytes
    remain stable for the separately bound owner approval.
    """
    import re
    if 'attested_evidence' not in frontmatter:
        return ()
    declared = frontmatter['attested_evidence']
    if not isinstance(declared, list):
        raise AttestedEvidenceError('attestation_declaration_invalid', 'attested_evidence must be a list')
    if not declared:
        return ()
    from verification_report import is_verifier_report_path
    acs = attested_ac_texts(spec_text)
    result = []
    seen = set()
    testing = re.compile(r'(?<![^\W_])(?:tests?|testing|suites?|samples?|pytest|junit|xctest|unittest)(?![^\W_])', re.I)
    native_name = re.compile(r'(?:pytest|junit|xctest|test[-_ ]?results?|test[-_ ]?reports?)', re.I)
    for entry in declared:
        if (not isinstance(entry, Mapping) or set(entry) != ATTESTED_EVIDENCE_FIELDS
                or any(not isinstance(entry[key], str) or not entry[key].strip()
                       or '\0' in entry[key] for key in ATTESTED_EVIDENCE_FIELDS)):
            raise AttestedEvidenceError('attestation_declaration_invalid', 'use the closed attested evidence entry shape')
        ac = entry['ac']
        if ac not in acs or entry['clause'] not in acs[ac]:
            raise AttestedEvidenceError('attestation_declaration_invalid', 'attested clause must belong to the exact existing AC text')
        source = entry['source']
        # Identifiers may contain a named anchor, but no absolute/home/env path
        # or file URL is permitted in a stored spec. Actual host bindings stay
        # parent-private and must be validated by the later admission boundary.
        if not attested_source_is_portable(source):
            raise AttestedEvidenceError('attestation_declaration_invalid', 'source must be a non-host identifier or anchored relative path')
        artifact = entry['artifact']
        if (not _attested_relative_path(artifact) or ':' in artifact
                or is_verifier_report_path(artifact)):
            raise AttestedEvidenceError('attestation_declaration_invalid', 'artifact must be a project-relative non-report path')
        if entry['reason'] not in ATTESTATION_REASONS:
            raise AttestedEvidenceError('attestation_declaration_invalid', 'unknown attestation reason')
        if testing.search(acs[ac]) or native_name.search(artifact):
            raise AttestedEvidenceError('attested_test_evidence', 'test evidence cannot be attested')
        row = {key: entry[key] for key in sorted(ATTESTED_EVIDENCE_FIELDS)}
        identity = tuple(row.items())
        if identity in seen:
            raise AttestedEvidenceError('attestation_declaration_invalid', 'duplicate attestation entry')
        seen.add(identity)
        result.append(row)
    return tuple(result)


def attested_evidence_sha256(declaration: Iterable[Mapping[str, str]]) -> str:
    """Canonical JSON identity for a previously normalized declaration block."""
    import hashlib
    try:
        values = list(declaration)
        if any(not isinstance(row, Mapping) for row in values):
            raise TypeError()
        rows = [dict(row) for row in values]
    except (TypeError, ValueError) as error:
        raise AttestedEvidenceError('attestation_declaration_invalid', 'hash input must be normalized declaration entries') from error
    if any(set(row) != ATTESTED_EVIDENCE_FIELDS or any(not isinstance(v, str) for v in row.values()) for row in rows):
        raise AttestedEvidenceError('attestation_declaration_invalid', 'hash input must be normalized declaration entries')
    body = json.dumps(rows, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')
    return hashlib.sha256(body).hexdigest()
