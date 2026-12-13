#!/usr/bin/env python3
"""SPEC-300-001 — shared write/read scope resolver.

Every SPEC-300 enforcement point (harness hook, git guard, evidence gate,
verifier) answers the same question through this module: "is this path
writable/readable for spec S in project P?" Nothing else re-implements the
matching (parent SPEC-300 R2).

Precedence (normative — mirrors SPEC-300 § Defaults/Enforcement)
------------------------------------------------------------------

For ``classify_write``, in order, first match wins:

1. ``malformed_target``  — universal. Evaluated on the raw, unresolved path
   before anything else. A destination whose basename contains ``:`` or a
   newline, or starts/ends with whitespace, is never writable.
2. ``spec_wrong_home``   — universal. A new ``SPEC-*.md`` / ``NFR-*.md`` /
   ``*-QUESTIONS-*.md`` path (and, since BUG-341-002, a ``BUG-<digits>*.md``
   bug spec, except under a ``reports`` directory) outside a known specs
   directory is denied
   regardless of ``write`` and regardless of whether a spec is active,
   UNLESS the path is the active spec's own file (``spec_self`` wins).
3. (scope is ``None``: return ``no_active_spec`` — allowed — here.)
4. ``spec_self``         — the path IS the spec's own file. Wins over deny.
5. ``heartbeat``         — the one sanctioned write outside the worktree
   root: ``.../reports/_wip/orchestrator-progress-<SPEC-ID>.md`` for the
   active spec's own ID.
6. ``denied_glob``       — ``scope.deny`` wins over ``write`` and the
   implicit-allow rules (but not over ``spec_self``).
7. ``implicit_kit_path`` — kit-owned evidence paths are always writable:
   ``reports/**``, ``metrics/**``, ``red-proofs/**``, ``runs/**``,
   ``knowledge/attempts/**``, ``release-handoffs/**``, ``reports/_wip/**``,
   relative to ``kit_dir``. A second, conditional member of this same
   category (SPEC-300-001-001): ``<kit_dir>/CHANGELOG.md`` and
   ``<kit_dir>/release-manifest.json`` are writable, reusing this same
   ``implicit_kit_path`` reason, **only when** the spec's own declared
   ``scope.write`` already names at least one file that is itself a member
   of ``nightshift-sync.py``'s ``CANONICAL_PROTOCOL_FILES`` (i.e. the spec is
   already legitimately editing managed canonical payload). A spec with no
   such relationship gets no exception for either file.
8. ``write_glob`` / ``default_root`` — matches an explicit ``scope.write``
   glob, or (when ``scope.write`` is empty) the project-root default.
9. ``outside_root``      — falls through: outside the project root, or
   inside it but not covered by a non-empty ``scope.write``.

When ``scope`` is ``None`` (no active spec resolvable — SPEC-300 R13),
``classify_write`` evaluates only rules 1 and 2 above and returns
``no_active_spec`` (allowed) for every other path.

``classify_read`` shares the same reason vocabulary and project-root
default; ``deny`` and the implicit-allow rules are write-only (SPEC-300
§ Scope — reads have no ``deny`` and no kit-evidence carve-out).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import yaml

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import spec_id as spec_id_grammar  # noqa: E402  (SPEC-416: the one shared ID grammar)
except ImportError:  # pragma: no cover - exercised by test_spec_id_scope_guard_fallback.py
    # This guard is copied alone into scratch kits and fails OPEN when it cannot
    # load, so a missing sibling must not disable it. The literals below mirror
    # spec_id.SPEC_FILENAME_RE / BUG_FILENAME_RE / id_from_stem; a test pins them.
    spec_id_grammar = None

# Controlled reason codes (SPEC-300 R2). Every Decision.reason is one of these.
REASONS = frozenset({
    "write_glob",
    "default_root",
    "implicit_kit_path",
    "spec_self",
    "heartbeat",
    "denied_glob",
    "outside_root",
    "spec_wrong_home",
    "malformed_target",
    "no_active_spec",
    "project_owned_known_flaky_register",
})

_IMPLICIT_KIT_GLOBS = (
    "reports/**",
    "metrics/**",
    "red-proofs/**",
    "runs/**",
    "knowledge/attempts/**",
    "release-handoffs/**",
    "reports/_wip/**",
)

# SPEC-300-001-001 R1/R2: the *only* two files eligible for the conditional
# canonical-payload exception below. Never widen this tuple.
_CANONICAL_PAYLOAD_EXCEPTION_FILES = frozenset({"CHANGELOG.md", "release-manifest.json"})

# SPEC-416: spec-home filename shapes come from the shared parser so legacy and
# R1 IDs (SPEC-/NFR-/QUESTIONS-/<CODE>-QUESTIONS-) are recognised in one place.
_SPEC_HOME_RE = (
    spec_id_grammar.SPEC_FILENAME_RE if spec_id_grammar is not None
    else re.compile(r"^(?:SPEC-.+|NFR-.+|QUESTIONS-.+|.+-QUESTIONS-.+)\.md$")
)
# BUG-341-002: a bug spec (`BUG-<digits>[-suffix].md`, sub-IDs included) is
# spec-shaped too. BUG only -- not EVAL or any other prefix. Kept separate from
# `_SPEC_HOME_RE` because bug-named REPORT artifacts are legitimate under a
# `reports` directory and that carve-out must not reach the existing patterns.
_BUG_SPEC_HOME_RE = (
    spec_id_grammar.BUG_FILENAME_RE if spec_id_grammar is not None
    else re.compile(r"^BUG-(?:[A-Z][A-Z0-9]*-)*\d+(?:-.+)?\.md$")
)
_FALLBACK_STEM_ID_RE = re.compile(
    r"^((?:SPEC|BUG|NFR|QUESTIONS|EVAL|FART)-(?:[A-Z][A-Z0-9]*-)*\d+(?:-\d+)*)"
)
_HEARTBEAT_RE = re.compile(r"(?:^|/)reports/_wip/orchestrator-progress-(?P<spec_id>.+)\.md$")
# SPEC-301 R1/R2: this only matches the manually-documented guides/run-3.md Step 5
# convention (`git worktree add -b nightshift/<SPEC-ID>-<run-id>`), used when
# a platform requires the parent to create the worktree by hand. It is
# deliberately NOT widened to also parse the harness's own
# `isolation: "worktree"` branch shape (observed in this repository as
# `worktree-agent-<hex>`, e.g. `worktree-agent-a3a859e1489cdd8d5`) because
# that hex ID has no derivable relationship to any spec ID — option (a) from
# SPEC-301 R2 is not viable. `NIGHTSHIFT_ACTIVE_SPEC` (checked first, below)
# is the only reliable resolution path for a harness-launched worker; see
# guides/run-2.md Step 4e for the boilerplate that tells every worker to set it
# inline on every `git commit` invocation.
_BRANCH_RE = re.compile(r"^nightshift/(?P<spec_id>.+)-(?P<run_id>\d{8}T\d+Z?)$")


@dataclass(frozen=True)
class Scope:
    """A spec's resolved ``scope:`` declaration."""

    write: list[str]
    deny: list[str]
    read: str | list[str]


# Absent `scope:` (or a resolved Scope with an empty write list) means the
# whole project root — never "anywhere" (SPEC-300 § Defaults).
DEFAULT_SCOPE = Scope(write=[], deny=[], read="unrestricted")


@dataclass(frozen=True)
class Decision:
    """The verdict for one path."""

    allowed: bool
    reason: str
    path: str

    def __post_init__(self) -> None:
        if self.reason not in REASONS:
            raise ValueError(f"unknown scope_guard reason: {self.reason!r}")


# ---------------------------------------------------------------------------
# Frontmatter / scope resolution
# ---------------------------------------------------------------------------


def resolve_scope(spec_text: str) -> Scope:
    """Parse a spec's ``scope:`` frontmatter block into a :class:`Scope`.

    Pure function of text — this is what lets ``scope_from_main`` compose
    ``git show <main>:<path>`` output directly with no intermediate file.
    Malformed or absent input always resolves to :data:`DEFAULT_SCOPE`
    (project-root default), never to a deny-all — a spec is never
    accidentally unimplementable because its scope failed to parse.
    """
    lines = spec_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return DEFAULT_SCOPE
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return DEFAULT_SCOPE
    fm_text = "\n".join(lines[1:end_idx])
    try:
        fm = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError:
        return DEFAULT_SCOPE
    if not isinstance(fm, dict):
        return DEFAULT_SCOPE
    raw = fm.get("scope")
    if not isinstance(raw, dict):
        return DEFAULT_SCOPE
    write = raw.get("write")
    deny = raw.get("deny")
    read = raw.get("read", "unrestricted")
    write = [str(item) for item in write] if isinstance(write, list) else []
    deny = [str(item) for item in deny] if isinstance(deny, list) else []
    if isinstance(read, list):
        read = [str(item) for item in read]
    elif read != "unrestricted":
        read = "unrestricted"
    return Scope(write=write, deny=deny, read=read)


def scope_from_main(repo: Path, spec_relpath: str, main_branch: str = "main") -> Scope:
    """Read ``scope:`` from ``<spec_relpath>`` as committed on ``main_branch``.

    Never reads the working tree or the worker's branch (SPEC-300 R3) — scope
    widening can only happen through a human-approved commit on main. Falls
    closed to the project-root default (not a deny-all) when the spec does
    not exist on main: a brand-new spec on a worker branch has no scope
    history to trust, so the widest permissible default applies and the
    spec-creation itself is judged by the spec-home rule, not this function.

    SPEC-302 R1/R3: the value read above is only *provisional* — before
    returning it, ``_reconcile_scope_widening`` checks it against the value
    that was in effect the last time this spec was ``ready`` on main. A
    widening with no covering ``## Scope Amendments`` row is rolled back
    (per field) to that prior value. This is the single reconciliation point
    both the evidence-gate embedded script (which calls this function
    directly) and the git guard (whose ``scope_guard.py check`` CLI also
    calls this function) share — see module docstring precedence note 6/8.
    """
    try:
        result = subprocess.run(
            ["git", "show", f"{main_branch}:{spec_relpath}"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
    except OSError:
        return DEFAULT_SCOPE
    if result.returncode != 0:
        return DEFAULT_SCOPE
    current = resolve_scope(result.stdout)
    return _reconcile_scope_widening(repo, spec_relpath, main_branch, current, result.stdout)


# ---------------------------------------------------------------------------
# SPEC-302 — mechanical scope-amendment gate
# ---------------------------------------------------------------------------

_SCOPE_AMENDMENTS_HEADING_RE = re.compile(
    r"^## Scope Amendments\s*$([\s\S]*?)(?=^## |\Z)", re.MULTILINE
)
_SCOPE_AMENDMENTS_SEPARATOR_RE = re.compile(r"^\|[\s:|-]*\|?$")
_AMENDMENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HUMAN_APPROVAL_RE = re.compile(r"^human(:.+)?$")


def merge_source_intake_inventory(surface: Path, paths: Iterable[str], *,
                                  env: dict[str, str] | None = None,
                                  refs: dict[str, str] | None = None) -> list[str]:
    """Retain original source names while optional bodies are withheld (BUG316).

    Only the same parent-generated, regular metadata blob at both immutable arm
    refs is read. Normal dispatch binds it into identity; final verdict checks
    still own expected identity/footprints. This helper grants no write scope.
    """
    relative = ".nightshift-verifier-intake.json"
    bodies = []
    for arm in ("baseline", "head"):
        ref = refs[arm] if refs is not None else f"verifier-{arm}"
        shown = subprocess.run(["git", "-C", str(surface), "show", f"{ref}:{relative}"],
                               capture_output=True, env=env)
        if shown.returncode:
            bodies.append(None)
            continue
        entry = subprocess.run(["git", "-C", str(surface), "ls-tree", ref, "--", relative],
                               capture_output=True, text=True, env=env)
        if entry.returncode or not entry.stdout.startswith("100644 blob "):
            raise ValueError("document intake metadata is not a regular committed file")
        bodies.append(shown.stdout)
    if bodies == [None, None]:
        return sorted(set(paths))
    if bodies[0] is None or bodies[0] != bodies[1]:
        raise ValueError("document intake metadata differs across assigned arms")
    data = json.loads(bodies[0])
    keys = {"schema_version", "spec_id", "baseline_revision_digest", "candidate_revision_digest",
            "source_changed_paths", "documents"}
    if (not isinstance(data, dict) or set(data) != keys or type(data["schema_version"]) is not int
            or data["schema_version"] != 1 or not isinstance(data["spec_id"], str)
            or not isinstance(data["documents"], list)
            or any(not isinstance(data[key], str) or not re.fullmatch(r"[0-9a-f]{64}", data[key])
                   for key in ("baseline_revision_digest", "candidate_revision_digest"))):
        raise ValueError("document intake scope metadata is malformed")
    names = data["source_changed_paths"]
    if (not isinstance(names, list) or any(not isinstance(p, str) or not p or p.startswith("/")
            or ".." in p.split("/") or p == relative for p in names)
            or names != sorted(set(names))):
        raise ValueError("document intake source inventory is malformed")
    return sorted((set(paths) - {relative}) | set(names))


def _spec_status_from_text(spec_text: str) -> str | None:
    """Best-effort ``status:`` frontmatter value, or ``None`` if absent/malformed."""
    lines = spec_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("status:"):
            return line.split(":", 1)[1].strip().strip("'\"") or None
    return None


def _scope_at_last_ready(
    repo: Path, spec_relpath: str, main_branch: str
) -> tuple[Scope, str] | None:
    """The ``Scope`` and commit hash of the most recent commit on ``main_branch``
    at which this spec's ``status:`` *transitioned into* ``ready``.

    SPEC-302-001 R1: walking history newest-first, a commit only qualifies
    when its own ``status:`` reads ``ready`` **and** the immediately
    preceding commit for this spec file (older, in ``--follow`` history) had
    a different ``status:`` — or no prior commit exists at all. A commit
    that merely *reads* ``ready`` because its predecessor was already
    ``ready`` is not a transition and is skipped; older history is searched
    for the actual last transition-into-``ready`` commit. This closes the
    widen-while-still-``ready`` bypass: a widening commit landed while
    ``status:`` stays ``ready`` (never passing through ``in_progress``) can
    no longer become its own reconciliation baseline.

    Returns ``None`` when no such commit exists — a spec that has never
    transitioned into ``ready`` on main has no widening to reconcile against
    (R5): the current value is used as-is, unconditionally.
    """
    try:
        log = subprocess.run(
            ["git", "log", "--format=%H", "--follow", main_branch, "--", spec_relpath],
            cwd=repo,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if log.returncode != 0:
        return None
    commits = log.stdout.split()
    # Third element distinguishes "genuinely no prior commit" (``end``, past
    # the end of history) from "a commit exists here but couldn't be read for
    # this path" (``unreadable`` — e.g. a `git show` failure this function
    # cannot otherwise explain, most plausibly a rename this pathspec-fixed
    # walk cannot follow). These are NOT the same thing for R1's transition
    # test: only the former licenses treating a `ready` commit as a fresh
    # transition. When a candidate's predecessor is unreadable, that specific
    # candidate is skipped rather than accepted as a transition (its
    # predecessor's status is unknown and must never be assumed to differ
    # from `ready`). This does not by itself guarantee no bypass: if every
    # remaining candidate is exhausted this way, the function returns
    # ``None`` and the caller (`_reconcile_scope_widening`) uses the current
    # value unconditionally — the same safe-default behavior R5 already
    # specifies for "never been ready", per this spec's stop-immediately
    # rule against falling closed to DENY. A residual, not a regression: the
    # pre-fix function had no transition test at all.
    cache: dict[int, tuple[str | None, str | None, str]] = {}

    def fetch(idx: int) -> tuple[str | None, str | None, str]:
        if idx not in cache:
            if idx >= len(commits):
                cache[idx] = (None, None, "end")
            else:
                try:
                    show = subprocess.run(
                        ["git", "show", f"{commits[idx]}:{spec_relpath}"],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                    )
                except OSError:
                    cache[idx] = (None, None, "unreadable")
                else:
                    if show.returncode != 0:
                        cache[idx] = (None, None, "unreadable")
                    else:
                        cache[idx] = (show.stdout, _spec_status_from_text(show.stdout), "ok")
        return cache[idx]

    for i in range(len(commits)):
        text, status, kind = fetch(i)
        if kind != "ok" or status != "ready":
            continue
        _, preceding_status, preceding_kind = fetch(i + 1)
        if preceding_kind == "unreadable":
            # Cannot prove the predecessor differed from `ready` — never
            # treat this as a transition; keep searching older history.
            continue
        if preceding_kind != "end" and preceding_status == "ready":
            continue
        return resolve_scope(text), commits[i]
    return None


def _commit_date(repo: Path, commit: str) -> str | None:
    """``YYYY-MM-DD`` (author date) for ``commit``, or ``None`` on failure."""
    try:
        result = subprocess.run(
            ["git", "show", "-s", "--format=%aI", commit],
            cwd=repo,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    stamp = result.stdout.strip()
    return stamp[:10] if len(stamp) >= 10 else None


def _widening_date_resolver(
    repo: Path, spec_relpath: str, main_branch: str, ready_commit: str
) -> Callable[[Callable[[Scope], bool]], str | None]:
    """SPEC-409: build ``date_of(present)``, the ``YYYY-MM-DD`` of the commit on
    ``main_branch`` that introduced one widened item.

    ``present(scope)`` is true while the widened state holds in a commit's
    ``Scope`` (an item in ``write``/``read``, an item missing from ``deny``, or
    the root/unrestricted collapse). Walking this spec file's history
    newest-first from head, the introducing commit is the *oldest* commit of the
    unbroken run in which ``present`` holds; an item dropped and later re-added
    is therefore dated by the re-add. The walk stops at ``ready_commit`` (the
    baseline, where no grant is present by construction).

    When a commit in the run cannot be read, the date falls back **strict** to
    the newest commit's date, never to the last-``ready`` date, so a row that
    predates head cannot cover an item whose introducing commit is unknown.
    ``None`` means no date could be determined at all (treated as uncovered).
    """
    history: list[tuple[str, Scope | None]] | None = None

    def load() -> list[tuple[str, Scope | None]]:
        nonlocal history
        if history is not None:
            return history
        history = []
        try:
            log = subprocess.run(
                ["git", "log", "--format=%H", "--follow", main_branch, "--", spec_relpath],
                cwd=repo,
                capture_output=True,
                text=True,
            )
        except OSError:
            return history
        if log.returncode != 0:
            return history
        for commit in log.stdout.split():
            if commit == ready_commit:
                break
            try:
                show = subprocess.run(
                    ["git", "show", f"{commit}:{spec_relpath}"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                )
            except OSError:
                history.append((commit, None))
                continue
            history.append((commit, resolve_scope(show.stdout) if show.returncode == 0 else None))
        return history

    def date_of(present: Callable[[Scope], bool]) -> str | None:
        commits = load()
        if not commits:
            return None
        introducing = commits[0][0]
        for commit, scope in commits:
            if scope is None:
                return _commit_date(repo, commits[0][0])
            if not present(scope):
                break
            introducing = commit
        return _commit_date(repo, introducing)

    return date_of


def normalize_scope_amendment_path(cell: str) -> str:
    """One optional Markdown code-span pair; all other backticks are invalid.

    BUG-NS-KIT-304: the widening resolver, pinned check6 and authoring validator
    use this same cell rule. This does not normalize scope.write or grant access.
    """
    path = cell.strip()
    if path.startswith("`") and path.endswith("`") and len(path) >= 2:
        path = path[1:-1].strip()
    if not path or "`" in path:
        raise ValueError("path cell must be bare or wrapped in one pair of backticks")
    return path


def amendment_path_matches_write(path: str, write: list[str]) -> bool:
    """Use existing literal/glob matching in either direction, not glob algebra.

    An amendment may name a file inside a declared directory, or cover several
    declared entries. Matching one entry does not authorize any other path;
    actual scope/deny/date/approval enforcement remains with the existing gate.
    """
    return any(isinstance(entry, str) and
               (_glob_match(path, entry) or _glob_match(entry, path)) for entry in write)


# ---------------------------------------------------------------------------
# BUG-NS-KIT-329 -- several entries in one Scope Amendments path cell
# ---------------------------------------------------------------------------

# One shared classification of a ``Path or glob`` cell for the authoring
# validator, the widening reconciliation and pinned check 6 (the 'Classify'
# step of SPEC-NS-KIT-327's formal/scope_authoring model). It only explains:
# it never enters the grant computation (normalize_scope_amendment_path,
# _valid_amendment_rows, _covered_by_amendment), so a row grants exactly what
# it granted before.
SCOPE_AMENDMENT_CELL_KINDS = ("single", "multi_entry", "ambiguous", "invalid")
_AMENDMENT_ENTRY_SEPARATOR_RE = re.compile(r"[,;]|\s")
_AMENDMENT_CODE_SPAN_RE = re.compile(r"`[^`]+`")


def _amendment_cell_entries(cell: str) -> list[str]:
    """The entries a cell names: its code spans, or its separated tokens."""
    spans = _AMENDMENT_CODE_SPAN_RE.findall(cell)
    if len(spans) >= 2:
        return [span[1:-1].strip() for span in spans]
    try:
        path = normalize_scope_amendment_path(cell)
    except ValueError:
        return []
    return [token for token in _AMENDMENT_ENTRY_SEPARATOR_RE.split(path) if token]


def classify_scope_amendment_cell(cell: str, write: list[str],
                                  exists: Callable[[str], bool] | None = None) -> str:
    """``single``, ``multi_entry``, ``ambiguous`` or ``invalid`` for one path cell.

    Two or more code spans, or a comma/semicolon/whitespace-separated list
    whose every entry matches a declared scope.write entry, is ``multi_entry``;
    a separated list naming anything undeclared is ``ambiguous``. A cell that
    is exactly a declared scope.write entry, or an existing file (``exists``),
    stays one ``single`` literal path even with spaces, commas or semicolons.
    A cell BUG-NS-KIT-304 cannot normalize is ``invalid``. Nothing is ever
    split into grants.
    """
    if len(_AMENDMENT_CODE_SPAN_RE.findall(cell)) >= 2:
        return "multi_entry"
    try:
        path = normalize_scope_amendment_path(cell)
    except ValueError:
        return "invalid"
    if not _AMENDMENT_ENTRY_SEPARATOR_RE.search(path):
        return "single"
    declared = [entry for entry in write if isinstance(entry, str)]
    if path in declared or (exists is not None and exists(path)):
        return "single"
    entries = [token for token in _AMENDMENT_ENTRY_SEPARATOR_RE.split(path) if token]
    if len(entries) >= 2 and all(amendment_path_matches_write(entry, declared) for entry in entries):
        return "multi_entry"
    return "ambiguous"


def explain_scope_amendment_cell(kind: str, cell: str) -> str:
    """The one reason text and correction every consumer prints for a cell."""
    entries = _amendment_cell_entries(cell)
    named = ", ".join(entries)
    if kind == "multi_entry":
        return (f"multiple_entries: names {len(entries)} entries ({named}); a row grants exactly one "
                "path or glob, so this row grants none of them. Put each entry in its own row, "
                "with its own Date and Approved by")
    if kind == "ambiguous":
        return (f"ambiguous_entries: separated into {len(entries)} parts ({named}) that are not all "
                "declared scope.write entries, and the cell is neither one declared scope.write entry "
                "nor an existing file, so it grants nothing as written. For several paths put each in "
                "its own row; for one literal path declare it exactly in scope.write (or create the "
                "file first) and keep it in one row")
    raise ValueError(f"no explanation for amendment cell kind {kind!r}")


@dataclass(frozen=True)
class AmendmentCellDiagnostic:
    """A ``## Scope Amendments`` row whose path cell names several entries."""

    row: int  # 1-based, over the table's data rows
    cell: str
    kind: str
    explanation: str


def scope_amendment_path_exists(root: Path) -> Callable[[str], bool]:
    """Whether a literal project-relative path exists under ``root`` (explanation only)."""
    base = Path(root)

    def exists(path: str) -> bool:
        parts = path.replace("\\", "/").split("/")
        if not path or path.startswith("/") or ".." in parts:
            return False
        try:
            return os.path.lexists(base / path)
        except (OSError, ValueError):
            return False

    return exists


def scope_amendment_cell_diagnostics(spec_text: str, write: list[str],
                                     exists: Callable[[str], bool] | None = None,
                                     ) -> list[AmendmentCellDiagnostic]:
    """Every five-cell row whose path cell is ``multi_entry`` or ``ambiguous``.

    Rows are numbered as the authoring validator reads the table: every
    non-separator data row after the ``Date`` header, from 1.
    """
    match = _SCOPE_AMENDMENTS_HEADING_RE.search(spec_text)
    if not match:
        return []
    found: list[AmendmentCellDiagnostic] = []
    number = 0
    for line in match.group(1).split("\n"):
        stripped = line.strip()
        if not stripped.startswith("|") or _SCOPE_AMENDMENTS_SEPARATOR_RE.match(stripped):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not any(cells) or cells[0] == "Date":
            continue
        number += 1
        if len(cells) < 5:
            continue
        kind = classify_scope_amendment_cell(cells[1], write, exists)
        if kind in ("multi_entry", "ambiguous"):
            found.append(AmendmentCellDiagnostic(number, cells[1], kind,
                                                 explain_scope_amendment_cell(kind, cells[1])))
    return found


def _rolled_back_items(current: Scope, effective: Scope) -> list[str]:
    """What a reconciliation dropped (write/read) or restored (deny), per field."""
    items = [f"write {g}" for g in current.write if g not in effective.write]
    if not current.write and effective.write:
        items.append("write ** (project-root default)")
    items += [f"deny {g}" for g in effective.deny if g not in current.deny]
    if isinstance(current.read, list) and isinstance(effective.read, list):
        items += [f"read {g}" for g in current.read if g not in effective.read]
    elif current.read == "unrestricted" and effective.read != "unrestricted":
        items.append("read unrestricted")
    return items


def _explain_ineffective_amendments(repo: Path, spec_relpath: str, spec_text_main: str,
                                    current: Scope, effective: Scope) -> None:
    """BUG-NS-KIT-329: say why a widening was rolled back when a row lists several entries.

    Writes to stderr only. The effective scope is already decided; this
    changes nothing it returns.
    """
    rolled = _rolled_back_items(current, effective)
    if not rolled:
        return
    for note in scope_amendment_cell_diagnostics(spec_text_main, current.write,
                                                 scope_amendment_path_exists(repo)):
        print(f"scope_guard: {spec_relpath}: scope widening rolled back ({'; '.join(rolled)}); "
              f"## Scope Amendments row {note.row} Path or glob {note.cell!r}: {note.explanation}",
              file=sys.stderr)


def _valid_amendment_rows(spec_text: str) -> list[tuple[str, str]]:
    """``(date, glob)`` pairs from every ``## Scope Amendments`` row with a
    parseable ``Date`` and a human ``Approved by`` (mirrors
    ``validate_specs.py``'s row-shape rules — same heading regex, same
    skip-header/separator/short-row logic — but this is R1's widening-gate
    read of the table, a different consumer than the pre-existing per-path
    ``amend_globs`` read in the embedded pinned-checks.md gate script).
    """
    match = _SCOPE_AMENDMENTS_HEADING_RE.search(spec_text)
    if not match:
        return []
    rows: list[tuple[str, str]] = []
    for line in match.group(1).split("\n"):
        stripped = line.strip()
        if not stripped.startswith("|") or _SCOPE_AMENDMENTS_SEPARATOR_RE.match(stripped):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not any(cells) or cells[0] == "Date" or len(cells) < 5:
            continue
        date, glob, approved_by = cells[0], cells[1], cells[4]
        if not glob or not approved_by or not date:
            continue
        if not _AMENDMENT_DATE_RE.match(date):
            continue
        if not _HUMAN_APPROVAL_RE.match(approved_by):
            continue
        try:
            glob = normalize_scope_amendment_path(glob)
        except ValueError:
            continue
        rows.append((date, glob))
    return rows


def _covered_by_amendment(item: str, rows: list[tuple[str, str]], min_date: str | None) -> bool:
    """Is ``item`` (a literal glob string this widening newly grants) covered
    by some valid amendment row dated on or after ``min_date``?

    SPEC-409: ``min_date`` is the date of the commit that introduced ``item``
    (see ``_widening_date_resolver``), not the last-``ready`` commit's date.

    Coverage is string-level via the same ``_glob_match`` used for path
    classification (an amendment row's glob pattern matching the granted
    item), not semantic glob subsumption — a row of ``src/**`` covers a
    grant of ``src/auth/**``, but two independently-phrased globs that
    happen to describe overlapping paths are not recognized as equivalent.
    """
    for date, glob in rows:
        if min_date is not None and date < min_date:
            continue
        if glob == item or _glob_match(glob, item):
            return True
    return False


def _reconcile_scope_widening(
    repo: Path,
    spec_relpath: str,
    main_branch: str,
    current: Scope,
    spec_text_main: str,
) -> Scope:
    """R1/R2/R3: fall back any *uncovered* widening (per field) to the value in
    effect when the spec was last ``ready`` on main; never touch a narrowing.

    A field only ever falls back to its last-ready value when that field
    specifically grew wider with no covering ``## Scope Amendments`` row —
    each of ``write``/``deny``/``read`` is judged independently, so an
    approved widening in one field never masks (or is masked by) an
    unrelated narrowing in another (R2).

    SPEC-302-001 R2: within a single field, reconciliation is never a
    per-field baseline-or-current binary choice. A commit that both narrows
    (drops an existing item) and widens (adds an uncovered item) the *same*
    field only reverts the specific uncovered addition — the dropped item
    stays dropped, because the human never asked to keep it.

    SPEC-409 (SPEC-302 R1): each widened item is judged against its *own*
    widening commit's date, so an older approval cannot cover a later widening.
    """
    baseline_info = _scope_at_last_ready(repo, spec_relpath, main_branch)
    if baseline_info is None:
        return current
    baseline, ready_commit = baseline_info
    if baseline == current:
        return current
    rows = _valid_amendment_rows(spec_text_main)
    date_of = _widening_date_resolver(repo, spec_relpath, main_branch, ready_commit)

    def covered(item: str, present: Callable[[Scope], bool]) -> bool:
        # SPEC-409 (SPEC-302 R1): the row must be dated on or after the commit
        # that introduced *this* item, not the last-ready commit. An item whose
        # introducing commit has no determinable date is never covered.
        introduced = date_of(present)
        return introduced is not None and _covered_by_amendment(item, rows, introduced)

    # write: baseline.write == [] is already the project-root default (the
    # widest possible value) — nothing can widen it further, so any current
    # value is a narrowing and always takes effect (R2).
    if baseline.write:
        if not current.write:
            # Collapsed to the project-root default — the maximal possible
            # widening with no per-item list to partially narrow. Binary by
            # construction: either the collapse itself is covered, or the
            # whole field reverts to baseline.
            write = current.write if covered("**", lambda s: not s.write) else baseline.write
        else:
            grants = [g for g in current.write if g not in baseline.write]
            uncovered = [g for g in grants if not covered(g, lambda s, g=g: g in s.write)]
            # Drop only the uncovered new grants; anything the commit already
            # narrowed out of `current.write` stays dropped (R2) — never
            # restored as a side effect of blocking the uncovered addition.
            write = [g for g in current.write if g not in uncovered]
            if not write:
                # SPEC-408: every grant in `current.write` was an uncovered
                # addition (an all-uncovered same-field swap, e.g. [a/**] ->
                # [b/**]). An empty list means the project-root default, i.e.
                # the widest possible scope, so the rollback must not end
                # there. Owner decision: enforce the last-ready value.
                write = list(baseline.write)
    else:
        write = current.write

    # deny: removing an entry widens (it uncovers whatever that entry denied);
    # adding an entry narrows and always takes effect immediately. Restore
    # only the specific uncovered removals — an entry the commit newly added
    # to `deny` in the same commit is never discarded as a side effect.
    removed = [g for g in baseline.deny if g not in current.deny]
    uncovered_removed = [
        g for g in removed if not covered(g, lambda s, g=g: g not in s.deny)
    ]
    deny = current.deny + [g for g in uncovered_removed if g not in current.deny]

    # read: baseline.read == "unrestricted" is already maximal; a list
    # baseline can widen either to "unrestricted" or by gaining new entries.
    if isinstance(baseline.read, list):
        if current.read == "unrestricted":
            # Collapsed to unrestricted — binary for the same reason as the
            # write collapse above: there is no per-item list to narrow.
            read = (
                current.read
                if covered("**", lambda s: s.read == "unrestricted")
                else baseline.read
            )
        elif isinstance(current.read, list):
            grants = [g for g in current.read if g not in baseline.read]
            uncovered = [
                g
                for g in grants
                if not covered(g, lambda s, g=g: isinstance(s.read, list) and g in s.read)
            ]
            read = [g for g in current.read if g not in uncovered]
        else:
            read = current.read
    else:
        read = current.read

    effective = Scope(write=write, deny=deny, read=read)
    # BUG-NS-KIT-329: explain (stderr only) a rollback that a several-entry row caused.
    _explain_ineffective_amendments(repo, spec_relpath, spec_text_main, current, effective)
    return effective


def active_spec(env: dict | None, branch_name: str | None) -> str | None:
    """Resolve the active spec ID from env or the worker branch name.

    ``NIGHTSHIFT_ACTIVE_SPEC`` always wins when set (SPEC-300 § Enforcement).
    Otherwise a ``nightshift/<SPEC-ID>-<run-id>`` branch name is parsed.
    Returns ``None`` on ``main`` (or any non-matching branch) with no env
    var — interactive multi-repository sessions are unaffected.

    SPEC-301: a harness-assigned `isolation: "worktree"` branch (observed
    shape: ``worktree-agent-<hex>``) never matches ``_BRANCH_RE`` and
    correctly falls through to ``None`` here — the hex ID carries no spec
    identity, so branch-name parsing cannot resolve it. This is the expected,
    safe behavior (R5): with no env var set, such a worker classifies as
    ``no_active_spec`` (allow) rather than a false deny. Real resolution for
    that shape depends entirely on ``NIGHTSHIFT_ACTIVE_SPEC`` being set.
    """
    value = (env or {}).get("NIGHTSHIFT_ACTIVE_SPEC")
    if value:
        return str(value)
    if not branch_name:
        return None
    match = _BRANCH_RE.match(branch_name)
    if not match:
        return None
    return match.group("spec_id")


# ---------------------------------------------------------------------------
# Glob matching — gitignore-style, ** crosses directories.
# ---------------------------------------------------------------------------


def _glob_to_regex(pattern: str) -> re.Pattern:
    pattern = pattern.replace("\\", "/").lstrip("/")
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 3] == "**/":
            out.append(r"(?:.*/)?")
            i += 3
            continue
        if pattern[i : i + 2] == "**":
            out.append(r".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append(r"[^/]*")
        elif c == "?":
            out.append(r"[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    # A wildcard-free directory pattern ("src/search") also matches its
    # contents, gitignore-style.
    return re.compile(rf"^{body}(?:/.*)?$")


def _glob_match(pattern: str, path: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("/")
    return bool(_glob_to_regex(pattern).match(normalized))


def _any_match(patterns: Iterable[str], path: str) -> bool:
    return any(_glob_match(pattern, path) for pattern in patterns)


# ---------------------------------------------------------------------------
# Malformed-target / spec-home universal rules
# ---------------------------------------------------------------------------


def _basename(path_str: str) -> str:
    normalized = path_str.replace("\\", "/")
    return normalized.rsplit("/", 1)[-1]


def _is_malformed(path_str: str) -> bool:
    basename = _basename(path_str)
    if not basename:
        return False
    if ":" in basename or "\n" in basename:
        return True
    if basename != basename.strip():
        return True
    return False


def _norm(path_str: str) -> str:
    """Normalize separators only — never resolve/collapse ``..`` here.

    ``outside_root`` must still see the raw ``../x`` shape; normalization is
    limited to backslash conversion so string comparisons are stable.
    """
    return path_str.replace("\\", "/")


def _discover_specs_dirs(project_root: Path) -> tuple[set[str], str | None]:
    """Fleet discovery, reusing ``doctor.py``'s ``find_projects`` (R12).

    Returns project-root-relative specs-directory strings. An empty result
    (with an explanatory warning) means discovery found nothing usable — the
    spec-home rule then falls open rather than producing a false denial.
    """
    here = Path(__file__).resolve().parent
    doctor_file = here.parent / "doctor.py"
    dirs: set[str] = set()
    try:
        if doctor_file.is_file():
            module_name = "_scope_guard_doctor"
            spec = importlib.util.spec_from_file_location(module_name, doctor_file)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                # BUG-341-001: doctor.py defines @dataclass classes, which look
                # themselves up in sys.modules while being created (Python
                # 3.14), so the module must be registered for the duration of
                # exec_module. Restore sys.modules exactly as found afterwards,
                # on success and on failure.
                missing = object()
                previous = sys.modules.get(module_name, missing)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                    projects = list(module.find_projects([project_root]))
                finally:
                    if previous is missing:
                        sys.modules.pop(module_name, None)
                    else:
                        sys.modules[module_name] = previous
                for project in projects:
                    candidate = project / ".nightshift" / "specs"
                    if candidate.is_dir():
                        try:
                            dirs.add(_norm(str(candidate.relative_to(project_root))))
                        except ValueError:
                            pass
    except Exception as exc:
        # Dynamic-import-based fleet discovery must never raise, but if it
        # does (e.g. a doctor.py/interpreter interaction), the always-safe
        # hardcoded fallback below must still run rather than the rule
        # falling open here (BUG-020). Only fall open if that fallback also
        # finds nothing usable. BUG-341-001: the failure is reported on stderr
        # (class and message); the return value is unchanged.
        print(
            f"scope_guard: doctor.py fleet discovery failed ({type(exc).__name__}: {exc}); "
            "using hardcoded specs directories",
            file=sys.stderr,
        )
    for fallback in (project_root / ".nightshift" / "specs", project_root / "canonical" / "specs"):
        if fallback.is_dir():
            dirs.add(_norm(str(fallback.relative_to(project_root))))
    if dirs:
        return dirs, None
    return set(), "scope_guard: no specs directory discovered; spec-home rule falls open"


def _known_specs_dirs(project_root: Path, known_specs_dirs: set[Path] | None) -> tuple[set[str], str | None]:
    # `None` (the default) means "discover for me". An explicitly empty set
    # means "discovery already ran and found nothing" — both fall open, but
    # only the unset case re-attempts discovery (R12).
    if known_specs_dirs is None:
        return _discover_specs_dirs(project_root)
    if not known_specs_dirs:
        return set(), "scope_guard: specs-directory discovery failed; spec-home rule falls open"
    rels: set[str] = set()
    for entry in known_specs_dirs:
        entry_path = Path(entry)
        try:
            rels.add(_norm(str(entry_path.resolve().relative_to(project_root.resolve()))))
        except ValueError:
            rels.add(_norm(str(entry)))
    return rels, None


def _managed_payload_names(kit_dir: Path) -> frozenset[str]:
    """Return the kit-relative paths the release manifest declares as payload.

    BUG-321: the spec-home rule matches on basename, and ``SPEC-GUIDE.md`` — the
    kit's authoring guide, a ``CANONICAL_PROTOCOL_FILES`` member that correctly
    lives at the kit root — matches it. Denying it makes every guarded release
    uncommittable in any repository whose ``pre-commit`` runs this guard, because
    ``release_coordinator.py`` stages exactly the manifest's payload.

    Membership is read from the kit itself, so a future managed file with a
    spec-shaped name needs no further patch:

    * ``release-marker.json`` embeds the complete per-file manifest and is
      written into every install (``release.apply_install``), so this works
      away from canonical;
    * ``release-manifest.json`` is the canonical checkout's own copy and is not
      itself delivered as payload.

    Fail-closed: anything missing, unreadable or malformed yields an empty set,
    which means "not managed payload" and leaves the violation firing (R3).
    """
    for name, extract in (
        ("release-marker.json", lambda d: d.get("release_manifest", {}).get("files", [])),
        ("release-manifest.json", lambda d: d.get("files", [])),
    ):
        source = kit_dir / name
        if not source.is_file():
            continue
        try:
            entries = extract(json.loads(source.read_text()))
            names = {
                _norm(str(entry["path"]))
                for entry in entries
                if isinstance(entry, dict) and entry.get("path")
            }
        except Exception:  # pragma: no cover - malformed kit metadata never raises
            continue
        if names:
            return frozenset(names)
    return frozenset()


_KIT_METADATA_NAMES = ("release-marker.json", "release-manifest.json")


def _candidate_kit_dirs(
    path_str: str, project_root: Path, kit_dir: Path | None
) -> list[Path]:
    """BUG-335: the kit directories a staged path might belong to, nearest first.

    A repository can hold more than one kit: the canonical source and any number
    of installs, including one nested inside the canonical source. The kit a path
    belongs to is the nearest ancestor carrying kit metadata -- exactly the files
    ``_managed_payload_names`` already reads, so this adds no second convention.
    ``release.apply_install`` writes ``release-marker.json`` into every install,
    so each install root is self-identifying without reaching back to canonical.

    The caller-supplied ``kit_dir`` is appended last as a fallback, preserving
    single-kit behaviour for paths with no metadata-bearing ancestor (R4).
    """
    candidates: list[Path] = []
    normalized = _norm(path_str)
    base = Path(normalized) if os.path.isabs(normalized) else (project_root / normalized)
    try:
        resolved = base.resolve()
        root = project_root.resolve()
    except OSError:
        resolved = None
        root = project_root
    if resolved is not None:
        for ancestor in resolved.parents:
            if any((ancestor / name).is_file() for name in _KIT_METADATA_NAMES):
                candidates.append(ancestor)
            if ancestor == root:
                break
    if kit_dir is not None and not any(
        _same_path(kit_dir, existing) for existing in candidates
    ):
        candidates.append(kit_dir)
    return candidates


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _is_spec_home_violation(
    path_str: str,
    project_root: Path,
    known_specs_dirs: set[Path] | None,
    kit_dir: Path | None = None,
) -> tuple[bool, str | None]:
    """Return ``(violation, warning)`` for the universal spec-home rule."""
    basename = _basename(path_str)
    # BUG-341-002: only a name that is spec-shaped through the BUG branch alone
    # (a `BUG-341-QUESTIONS-001.md` also matches `_SPEC_HOME_RE` and stays under
    # the existing rule, with no reports carve-out) may take that carve-out.
    bug_only = bool(_BUG_SPEC_HOME_RE.match(basename)) and not _SPEC_HOME_RE.match(basename)
    if not bug_only and not _SPEC_HOME_RE.match(basename):
        return False, None
    # BUG-321: the kit's own manifest-declared payload is never a misplaced
    # spec, wherever inside the kit it sits. Keyed on manifest membership, so
    # a spec-shaped path that is NOT payload is still denied (R2).
    #
    # BUG-335: resolve the kit per path, not once per invocation. A repository
    # may hold several kit directories -- the Nightshift repo holds `canonical/`
    # plus installs at `.nightshift/` and `canonical/.nightshift/` -- and
    # `release_coordinator.py` stages payload for all of them in one commit. A
    # single caller-supplied `kit_dir` recognises at most one of them, so the
    # rest were denied and a multi-install repository could not be released.
    # The caller's `kit_dir` remains the fallback (R4).
    for candidate in _candidate_kit_dirs(path_str, project_root, kit_dir):
        kit_rel = _kit_relative(path_str, project_root, candidate)
        if kit_rel is not None and kit_rel in _managed_payload_names(candidate):
            return False, None
    specs_dirs, warning = _known_specs_dirs(project_root, known_specs_dirs)
    if not specs_dirs:
        return False, warning
    # BUG-341: `specs_dirs` are project-root-RELATIVE strings, so the path's
    # parent must be compared in the same form. Claude Code's Write/Edit tools
    # supply an ABSOLUTE `file_path` (the git guard supplies project-relative
    # ones), and the raw parent of `/proj/.nightshift/specs/SPEC-3-x.md` can
    # never equal `.nightshift/specs`. Normalise exactly as the rest of this
    # module does (`_project_relative`: resolve both sides, so a symlinked
    # project root and `..` segments are handled). A path outside the project
    # root has no relative form and keeps its raw parent, which matches no
    # known directory, so it is still a violation.
    relative = _project_relative(path_str, project_root)
    parts = (relative if relative is not None else _norm(path_str)).rsplit("/", 1)
    parent_dir = parts[0] if len(parts) == 2 else ""
    # BUG-341-002 R3: a bug-named report artifact (for example
    # `.nightshift/reports/BUG-024-x.md` or `reports/_wip/BUG-025-x.md`) is not a
    # misplaced spec. Decided on the project-relative directory only, so a
    # `reports` ancestor above the project root never exempts anything and a
    # path outside the project (no relative form) is still denied.
    if bug_only and relative is not None and "reports" in parent_dir.split("/"):
        return False, None
    return parent_dir not in specs_dirs, None


# ---------------------------------------------------------------------------
# classify_write / classify_read
# ---------------------------------------------------------------------------


def classify_write(
    path: str,
    scope: Scope | None,
    project_root: Path,
    kit_dir: Path,
    spec_path: str | None,
    *,
    known_specs_dirs: set[Path] | None = None,
) -> Decision:
    """Classify ``path`` (project-root-relative or absolute) for a write."""
    path_str = str(path)

    if _is_malformed(path_str):
        return Decision(False, "malformed_target", path_str)

    # SPEC300: owner register edits use human validation, never worker/verifier scope.
    registries = {Path(kit_dir).resolve() / 'known-flaky.yaml',
                  (Path(project_root).resolve() / '.nightshift').resolve() / 'known-flaky.yaml'}
    target = Path(path_str)
    if (scope is not None or spec_path is not None) and (
        (not target.is_absolute() and ((Path(project_root) / target).parent.resolve() / target.name) in registries)
        or (target.is_absolute() and (target.parent.resolve() / target.name) in registries)
    ):
        return Decision(False, 'project_owned_known_flaky_register', path_str)

    is_spec_self = (
        scope is not None
        and spec_path is not None
        and _norm(path_str) == _norm(str(spec_path))
    )

    violation, warning = _is_spec_home_violation(
        path_str, project_root, known_specs_dirs, kit_dir
    )
    if warning:
        print(warning, file=sys.stderr)
    if violation and not is_spec_self:
        return Decision(False, "spec_wrong_home", path_str)

    if scope is None:
        return Decision(True, "no_active_spec", path_str)

    if is_spec_self:
        return Decision(True, "spec_self", path_str)

    heartbeat_match = _HEARTBEAT_RE.search(_norm(path_str))
    if heartbeat_match and spec_path is not None:
        spec_id = _spec_id_from_path(spec_path, project_root)
        if spec_id and heartbeat_match.group("spec_id") == spec_id:
            return Decision(True, "heartbeat", path_str)

    project_relative = _project_relative(path_str, project_root)

    if project_relative is not None and _any_match(scope.deny, project_relative):
        return Decision(False, "denied_glob", path_str)

    kit_relative = _kit_relative(path_str, project_root, kit_dir)
    if kit_relative is not None and _any_match(_IMPLICIT_KIT_GLOBS, kit_relative):
        return Decision(True, "implicit_kit_path", path_str)

    # SPEC-300-001-001 R1/R2: conditional exception for exactly these two
    # files, gated on the spec's own declared `scope.write` already touching
    # managed canonical payload. No relationship -> no exception (R5).
    if (
        kit_relative is not None
        and kit_relative in _CANONICAL_PAYLOAD_EXCEPTION_FILES
        and _touches_managed_canonical_payload(scope, project_root, kit_dir)
    ):
        return Decision(True, "implicit_kit_path", path_str)

    if project_relative is None:
        return Decision(False, "outside_root", path_str)

    if not scope.write:
        return Decision(True, "default_root", path_str)

    if _any_match(scope.write, project_relative):
        return Decision(True, "write_glob", path_str)

    return Decision(False, "outside_root", path_str)


def classify_read(path: str, scope: Scope | None, project_root: Path) -> Decision:
    """Classify ``path`` for a read. Reads have no ``deny`` or kit carve-out."""
    path_str = str(path)
    if scope is None:
        return Decision(True, "no_active_spec", path_str)
    if scope.read == "unrestricted":
        return Decision(True, "default_root", path_str)
    project_relative = _project_relative(path_str, project_root)
    if project_relative is None:
        return Decision(False, "outside_root", path_str)
    if isinstance(scope.read, list) and _any_match(scope.read, project_relative):
        return Decision(True, "write_glob", path_str)
    return Decision(False, "outside_root", path_str)


def _spec_id_from_path(spec_path: str, project_root: Path | None = None) -> str | None:
    """Best-effort spec ID for the heartbeat rule.

    Prefers the authoritative ``id:`` frontmatter field (filenames carry a
    free-text title suffix, e.g. ``SPEC-1-demo.md``, that a filename-only
    regex cannot distinguish from a multi-segment numeric ID such as
    ``SPEC-300-001``). Falls back to a numeric-suffix heuristic on the
    filename when the file cannot be read.
    """
    if project_root is not None:
        candidate = project_root / str(spec_path)
        try:
            text = candidate.read_text(encoding="utf-8")
        except OSError:
            text = None
        if text is not None:
            lines = text.split("\n")
            if lines and lines[0].strip() == "---":
                for line in lines[1:]:
                    if line.strip() == "---":
                        break
                    if line.startswith("id:"):
                        return line.split(":", 1)[1].strip().strip("'\"") or None
    basename = _basename(str(spec_path))
    stem = basename[:-3] if basename.endswith(".md") else basename
    if spec_id_grammar is not None:
        return spec_id_grammar.id_from_stem(stem)
    match = _FALLBACK_STEM_ID_RE.match(stem)
    return match.group(1) if match else None


def _project_relative(path_str: str, project_root: Path) -> str | None:
    """Project-root-relative posix path, or ``None`` if outside the root."""
    normalized = _norm(path_str)
    if os.path.isabs(normalized):
        try:
            resolved = Path(normalized).resolve()
            rel = resolved.relative_to(project_root.resolve())
        except (ValueError, OSError):
            return None
        return _norm(str(rel))
    try:
        resolved = (project_root / normalized).resolve()
        rel = resolved.relative_to(project_root.resolve())
    except (ValueError, OSError):
        return None
    return _norm(str(rel))


def _kit_relative(path_str: str, project_root: Path, kit_dir: Path) -> str | None:
    normalized = _norm(path_str)
    base = Path(normalized) if os.path.isabs(normalized) else (project_root / normalized)
    try:
        resolved = base.resolve()
        rel = resolved.relative_to(kit_dir.resolve())
    except (ValueError, OSError):
        return None
    return _norm(str(rel))


def _canonical_protocol_files(kit_dir: Path) -> frozenset[str] | None:
    """Load ``nightshift-sync.py``'s ``CANONICAL_PROTOCOL_FILES`` for the R1
    membership test, without importing it as a package module (it is itself
    tracked by the very same release manifest — SPEC-300-001-001 mirrors the
    load pattern already used by ``validate_install.py``'s ``_canonical_names``).

    Returns ``None`` when ``nightshift-sync.py`` cannot be located or loaded.
    This is a fail-closed helper: the conditional canonical-payload exception
    simply never fires in that case (R5) — it never fails open to a blanket
    allow.
    """
    sync_path = kit_dir.parent / "nightshift-sync.py"
    if not sync_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_scope_guard_nightshift_sync", sync_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return frozenset(str(f) for f in module.CANONICAL_PROTOCOL_FILES)
    except Exception:  # pragma: no cover - loader failure must never raise
        return None


def _touches_managed_canonical_payload(scope: Scope, project_root: Path, kit_dir: Path) -> bool:
    """R1 gate: does ``scope.write`` already name a file that is itself a
    member of the release manifest's managed set?

    This is the sole condition for the ``CHANGELOG.md``/``release-manifest.json``
    exception (R1, R5) — a spec whose ``scope.write`` has no overlap with
    ``CANONICAL_PROTOCOL_FILES`` gets no exception for either file.
    """
    protocol_files = _canonical_protocol_files(kit_dir)
    if not protocol_files:
        return False
    for declared in scope.write:
        kit_rel = _kit_relative(declared, project_root, kit_dir)
        if kit_rel is not None and kit_rel in protocol_files:
            return True
    return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class AmbiguousSpecFile(ValueError):
    """BUG-NS-KIT-007: several files answer to one spec ID; fail closed, name them."""

    def __init__(self, spec_id: str, candidates: Iterable[Path]):
        self.candidates = sorted(candidates)
        super().__init__(
            f"ambiguous spec file for {spec_id}: " + ", ".join(c.name for c in self.candidates)
        )


def _frontmatter_id(path: Path) -> str | None:
    """The frontmatter ``id`` of ``path`` (reads only the leading block), else None."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.readline().strip() != "---":
                return None
            lines = []
            for line in fh:
                if line.strip() == "---":
                    break
                lines.append(line)
            else:
                return None
        data = yaml.safe_load("".join(lines))
    except Exception:
        return None
    value = data.get("id") if isinstance(data, dict) else None
    return str(value) if value is not None else None


def find_spec_file(specs_dir: Path, spec_id: str) -> Path | None:
    """The one spec file whose frontmatter ``id`` is exactly ``spec_id``.

    Candidates are ``<ID>.md`` and ``<ID>-*.md`` (compared literally, no glob). A
    file declaring a child ``id`` (``<ID>-...``) never matches. With no exact-id
    match, files whose frontmatter is unreadable, lacks an ``id`` or declares an
    unrelated one match only if the name is ``<ID>.md`` or ``<ID>-<non-digit
    slug>.md``. Raises ``AmbiguousSpecFile`` (naming the candidates) on 2+ hits.
    """
    if not Path(specs_dir).is_dir():
        return None
    prefix = spec_id + "-"
    exact: list[Path] = []
    unknown: list[Path] = []
    for p in Path(specs_dir).iterdir():
        if not (p.name.endswith(".md") and (p.name[:-3] == spec_id or p.name.startswith(prefix))):
            continue
        found_id = _frontmatter_id(p)
        if found_id == spec_id:
            exact.append(p)
        elif (found_id is None or not found_id.startswith(prefix)) and (
            p.name[:-3] == spec_id or not p.name[len(prefix):][:1].isdigit()
        ):
            unknown.append(p)
    hits = exact or unknown
    if len(hits) > 1:
        raise AmbiguousSpecFile(spec_id, hits)
    return hits[0] if hits else None


def _locate_spec_file(project_root: Path, spec: str) -> Path | None:
    if "/" in spec or spec.endswith(".md"):
        candidate = project_root / spec
        return candidate if candidate.is_file() else None
    for specs_dir in (project_root / "canonical" / "specs", project_root / "specs", project_root / ".nightshift" / "specs"):
        if not specs_dir.is_dir():
            continue
        found = find_spec_file(specs_dir, spec)
        if found is not None:
            return found
    return None


# ----------------------------------------------------------------------------- BUG-NS-KIT-328
# Comparison-context classifier: is the supplied worker baseline still the right
# comparison point for the head, or has the head merged main history the
# baseline lacks? Every preparation/scope consumer calls this one function and
# maps a refusal through the reasons and exit class below (no other copy).
# Conforms to formal/scope_authoring (SPEC-NS-KIT-327), part "baseline".
#
# Git ancestry carries no main/worker label, so the model's labels are read off
# the graph: worker-only commits are those of head --not main; the head is stale
# when it is outside main and holds main history beyond the baseline. A
# candidate is named only when ancestry proves the split: every worker-only
# commit has a parent that is worker-only or in the baseline's history.
# Otherwise the decision is stale_no_candidate and the unprovable paths are
# reported as unattributed (stricter than the model for a worker that
# fast-forwarded onto main and kept committing, or main-absorbed worker history).
# One shape is not refused: a head inside main. Ancestry cannot tell main's own
# history from the worker's merged work there, so the pair proceeds unchanged
# and the original, unfiltered checks run (the model calls it stale).

COMPARISON_CONTEXT_EXIT = 2  # the shared invalid-intake exit class (prepare-dispatch, handoff, scope gate)
COMPARISON_CONTEXT_KINDS = ("fresh", "foreign", "unavailable", "unrelated", "ambiguous",
                            "stale_no_candidate", "stale")
COMPARISON_CONTEXT_REASONS = {
    "foreign": "comparison_context_foreign_main",
    "unavailable": "comparison_context_unavailable",
    "unrelated": "comparison_context_unrelated",
    "ambiguous": "comparison_context_ambiguous",
    "stale_no_candidate": "comparison_context_stale_no_candidate",
    "stale": "comparison_context_stale",
}
_CONTEXT_LIST_LIMIT = 12


class _ContextGitError(RuntimeError):
    pass


def _context_git(repo: Path, *args: str, stdin: bytes | None = None, ok: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, env=env,
                              check=False, timeout=600)
    except (OSError, subprocess.SubprocessError) as error:
        raise _ContextGitError(f"git {args[0]} could not run") from error
    if done.returncode not in ok:
        raise _ContextGitError(f"git {args[0]} exited {done.returncode}")
    return done.returncode, done.stdout


def _context_lines(raw: bytes) -> list[str]:
    return [line for line in raw.decode("utf-8", "surrogateescape").splitlines() if line]


@dataclass(frozen=True)
class ComparisonContext:
    """One early decision about a supplied (baseline, head) pair. Never rewrites the pair."""

    kind: str
    baseline: str
    head: str
    main_ref: str
    baseline_commit: str | None = None
    head_commit: str | None = None
    main_commit: str | None = None
    candidate: str | None = None
    merge_bases: tuple[str, ...] = ()
    incorporated_main: tuple[str, ...] = ()
    worker_commits: tuple[str, ...] = ()
    attribution_proven: bool = False
    worker_owned: tuple[str, ...] = ()
    inherited: tuple[str, ...] = ()
    unattributed: tuple[str, ...] = ()
    detail: str = ""
    shape: str = ""
    built_on_main: tuple[str, ...] = ()
    entry_points: tuple[str, ...] = ()

    @property
    def refused(self) -> bool:
        return self.kind != "fresh"

    @property
    def reason(self) -> str | None:
        return COMPARISON_CONTEXT_REASONS.get(self.kind)

    @property
    def proven_obsolete(self) -> bool:
        """The head provably merged main history the baseline lacks into attributable history."""
        return self.kind in ("stale", "stale_no_candidate", "ambiguous") and self.attribution_proven

    def as_dict(self) -> dict:
        return {
            "kind": self.kind, "reason": self.reason, "baseline": self.baseline, "head": self.head,
            "main_ref": self.main_ref, "baseline_commit": self.baseline_commit, "head_commit": self.head_commit,
            "main_commit": self.main_commit, "candidate": self.candidate, "merge_bases": list(self.merge_bases),
            "incorporated_main_count": len(self.incorporated_main),
            "incorporated_main": list(self.incorporated_main[:_CONTEXT_LIST_LIMIT]),
            "worker_commit_count": len(self.worker_commits), "attribution_proven": self.attribution_proven,
            "worker_owned": list(self.worker_owned), "inherited": list(self.inherited),
            "unattributed": list(self.unattributed), "detail": self.detail, "shape": self.shape,
            "built_on_main": list(self.built_on_main[:_CONTEXT_LIST_LIMIT]),
            "entry_points": list(self.entry_points[:_CONTEXT_LIST_LIMIT]),
            "correction": self.correction(),
            "exit_class": COMPARISON_CONTEXT_EXIT if self.refused else 0,
        }

    def render(self) -> str:
        """A bounded, display-safe diagnostic with the safe correction."""
        def show(items: Iterable[str]) -> str:
            items = list(items)
            text = ", ".join(json.dumps(item)[1:-1] for item in items[:_CONTEXT_LIST_LIMIT])
            more = len(items) - _CONTEXT_LIST_LIMIT
            return (text + (f" (+{more} more)" if more > 0 else "")) if items else "none"

        lines = [f"COMPARISON-CONTEXT: {self.kind}" + (f" ({self.reason})" if self.reason else ""),
                 f"pair: baseline {json.dumps(self.baseline)} = {self.baseline_commit or 'unresolved'}; "
                 f"head {json.dumps(self.head)} = {self.head_commit or 'unresolved'}; "
                 f"main {json.dumps(self.main_ref)} = {self.main_commit or 'unresolved'}"]
        if self.detail:
            lines.append("detail: " + self.detail)
        if self.kind in ("stale", "stale_no_candidate", "ambiguous"):
            lines.append(f"main history in head but not in the baseline: {len(self.incorporated_main)} commit(s): "
                         + show(sha[:12] for sha in self.incorporated_main))
            lines.append("merge bases of head and main: " + show(self.merge_bases))
            lines.append("worker-owned paths: " + show(self.worker_owned))
            lines.append("inherited from main: " + show(self.inherited))
            if self.unattributed:
                lines.append("unattributed (ancestry cannot tell worker from main): " + show(self.unattributed))
        if self.kind == "stale":
            lines.append(f"candidate: {self.candidate} (the unique merge base; it contains the baseline and no "
                         "worker-only commit)")
            lines.append(f"correction: run a NEW intake with baseline {self.candidate} and capture its evidence "
                         "again. The original pair, its receipts and evidence stay as they are; nothing is "
                         "rewritten, filtered or reused.")
        elif self.kind != "fresh":
            if self.built_on_main:
                lines.append("worker-only commit(s) built directly on main history the baseline lacks: "
                             + show(sha[:12] for sha in self.built_on_main) + "; on main commit(s): "
                             + show(self.entry_points))
            lines.append(f"shape: {self.shape}")
            lines.append("correction: " + self.correction())
        return "\n".join(lines)

    def correction(self) -> str:
        """What the operator can do, by shape. No refusal rewrites, filters or reuses anything."""
        keep = " The original pair, its receipts and evidence stay as they are."
        check = f" Check it first: scope_guard.py context --baseline <commit> --head {self.head_commit or self.head} must report fresh."
        texts = {
            "merged_main": f"run a NEW intake with baseline {self.candidate} and capture its evidence again.",
            "built_on_main": (f"the worker's own commits sit directly on main commit {self.replacement() or '(see above)'}, "
                              "which the baseline lacks, as after a rebase or fast-forward onto main. If the worker "
                              f"rebased or fast-forwarded onto it, that main commit is its start now: run a NEW intake "
                              f"with baseline {self.replacement() or '<that commit>'}."
                              + check + " It is named, not proven: ancestry cannot rule out that main took this "
                              "worker's own commits in instead; then those commits are already in main and the "
                              "original pair is the one to verify."),
            "criss_cross": (f"no candidate is offered: head and main have {len(self.merge_bases)} merge bases. Merge "
                            "main into the branch once more (one merge base), or run a NEW intake with an explicit "
                            "baseline you have verified." + check),
            "baseline_off_main": ("no candidate is offered: the merge base of head and main does not contain the "
                                  "baseline. Pass the main commit the worker started from as a NEW explicit baseline."
                                  + check),
            "baseline_not_in_head": ("the baseline is not in the head's history. Pass the commit the worker started "
                                     "from as a NEW explicit baseline." + check),
            "untrusted_main": ("pass the trusted local main branch (--main <name>, an existing refs/heads/<name>) or "
                               "correct the trusted main pin, then run the check again."),
            "missing_objects": ("make the needed history available (fetch the missing objects; for a shallow clone "
                                "git fetch --unshallow), then run the check again."),
        }
        return texts.get(self.shape, "") + (keep if self.shape else "")

    def replacement(self) -> str | None:
        """For built_on_main: the main commit the head is built on (the unique merge base of head
        and main, else the single entry point), named for an explicit operator decision only."""
        if len(self.merge_bases) == 1:
            return self.merge_bases[0]
        return self.entry_points[0] if len(self.entry_points) == 1 else None


class ComparisonContextRefusal(ValueError):
    """Raised by consumers before any preparation when the comparison context is not fresh."""

    def __init__(self, context: ComparisonContext) -> None:
        self.context = context
        self.reason = context.reason or "comparison_context_refused"
        self.detail = context.render()
        super().__init__(f"{self.reason}: {context.detail or context.kind}")


def _changed_paths(repo: Path, commits: Iterable[str]) -> frozenset:
    """Paths each commit writes: its diff to its parent, or for a merge the paths that
    differ from every parent (a resolution), as in the model's per-commit edits."""
    commits = list(commits)
    if not commits:
        return frozenset()
    _, raw = _context_git(repo, "diff-tree", "--stdin", "-r", "-z", "--name-only", "--no-renames", "-c",
                          stdin=("\n".join(commits) + "\n").encode())
    known = set(commits)
    return frozenset(token for token in raw.decode("utf-8", "surrogateescape").split("\0")
                     if token and token not in known)


def _history(parents: dict, start: str) -> set:
    """The commit and all its ancestors, from one 'rev-list --parents' walk."""
    seen, todo = set(), [start]
    while todo:
        node = todo.pop()
        if node not in seen:
            seen.add(node)
            todo.extend(parents.get(node, ()))
    return seen


def classify_comparison_context(repo: Path, *, baseline: str, head: str, main_branch: str = "main",
                                trusted_main: str | None = None) -> ComparisonContext:
    """Decide, read-only and before any preparation, whether *baseline* is a fit comparison
    point for *head* against the trusted local *main_branch* (optionally pinned to
    *trusted_main*). Decision order follows the model: foreign, unavailable, unrelated,
    fresh, ambiguous, stale_no_candidate, stale."""
    repo = Path(repo)
    supplied = dict(baseline=str(baseline), head=str(head), main_ref=str(main_branch))

    def make(kind: str, **fields) -> ComparisonContext:
        return ComparisonContext(kind=kind, **supplied, **fields)

    # foreign: only the exact local branch refs/heads/<main_branch> is trusted.
    name, wanted = str(main_branch), f"refs/heads/{main_branch}"
    try:
        listed = [] if not name or name.startswith(("-", "refs/")) or "\n" in name else [
            line.split(" ", 1) for line in _context_lines(_context_git(
                repo, "for-each-ref", "--format=%(refname) %(objectname)", wanted)[1])]
    except _ContextGitError:
        return make("unavailable", shape="missing_objects", detail="the repository could not be read")
    exact = [sha for ref, sha in listed if ref == wanted]
    if len(exact) != 1:
        return make("foreign", shape="untrusted_main", detail=f"main {name!r} is not one local branch ({wanted})")
    main_commit = exact[0]
    if trusted_main is not None and trusted_main != main_commit:
        return make("foreign", main_commit=main_commit, shape="untrusted_main",
                    detail=f"{wanted} is {main_commit}, not the trusted main {trusted_main}")

    # unavailable: the baseline, the head and every commit of their and main's history must exist.
    try:
        if _context_lines(_context_git(repo, "rev-parse", "--is-shallow-repository")[1]) != ["false"]:
            return make("unavailable", main_commit=main_commit, shape="missing_objects",
                        detail="shallow repository: ancestry is incomplete")
        refs = (str(baseline), str(head))
        if any(not ref or "\n" in ref for ref in refs):
            return make("unavailable", main_commit=main_commit, shape="missing_objects",
                        detail="the baseline or head is not a revision")
        _, out = _context_git(repo, "cat-file", "--batch-check",
                              stdin="".join(f"{ref}^{{commit}}\n" for ref in refs).encode())
        rows = [line.split() for line in _context_lines(out)]
        if len(rows) != 2 or any(len(row) != 3 or row[1] != "commit" for row in rows):
            return make("unavailable", main_commit=main_commit, shape="missing_objects",
                        detail="the baseline or head does not resolve to a commit")
        base_commit, head_commit = rows[0][0], rows[1][0]
        known = dict(baseline_commit=base_commit, head_commit=head_commit, main_commit=main_commit)
        parents = {}
        for line in _context_lines(_context_git(repo, "rev-list", "--parents", head_commit, main_commit,
                                                base_commit)[1]):
            sha, *rest = line.split()
            parents[sha] = tuple(rest)
    except _ContextGitError as error:
        return make("unavailable", main_commit=main_commit, shape="missing_objects",
                    detail=f"a needed object is missing ({error})")
    in_head, in_main, in_base = (_history(parents, commit) for commit in (head_commit, main_commit, base_commit))
    related = base_commit in in_head
    span = in_head - in_base
    worker = span - in_main
    incorporated = sorted(span & in_main)
    head_in_main = head_commit in in_main
    if not related:
        return make("unrelated", **known, shape="baseline_not_in_head", detail="the baseline is not an ancestor of the head")
    if head_in_main or not incorporated:
        return make("fresh", **known, worker_commits=tuple(sorted(worker)))
    try:
        bases = tuple(sorted(_context_lines(_context_git(repo, "merge-base", "--all", head_commit, main_commit,
                                                         ok=(0, 1))[1])))
        _, delta_raw = _context_git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-z",
                                    "--name-only", base_commit, head_commit, "--")
        delta = frozenset(p for p in delta_raw.decode("utf-8", "surrogateescape").split("\0") if p)
        owned = _changed_paths(repo, sorted(worker))
    except _ContextGitError as error:
        return make("unavailable", **known, shape="missing_objects", detail=f"a needed object is missing ({error})")
    candidate_ok = bool(bases) and base_commit in _history(parents, bases[0])
    proven = _attribution_proven(parents, span, worker, head_in_main)
    built_on = sorted(sha for sha in worker
                      if not any(parent in worker or parent not in span for parent in parents.get(sha, ())))
    explained = dict(
        built_on_main=tuple(built_on), entry_points=tuple(sorted({p for sha in built_on for p in parents[sha]})),
        incorporated_main=tuple(incorporated), worker_commits=tuple(sorted(worker)), merge_bases=bases,
        attribution_proven=proven, worker_owned=tuple(sorted(owned)),
        inherited=tuple(sorted(delta - owned)) if proven else (),
        unattributed=() if proven else tuple(sorted(delta - owned)))
    if len(bases) != 1:
        return make("ambiguous", **known, **explained, shape="criss_cross",
                    detail=f"head and main have {len(bases)} merge bases; no replacement is guessed")
    if not (candidate_ok and proven):
        why = ("the merge base does not contain the baseline" if not candidate_ok else
               "ancestry cannot prove which commits between the baseline and the merge base are the worker's")
        return make("stale_no_candidate", **known, **explained,
                    shape="baseline_off_main" if not candidate_ok else "built_on_main",
                    detail=f"the head holds main history the baseline lacks; {why}")
    return make("stale", **known, **explained, candidate=bases[0], shape="merged_main",
                detail="the head merged main history the baseline lacks; the baseline is obsolete")


def _attribution_proven(parents: dict, span: set, worker: set, head_in_main: bool) -> bool:
    """True when ancestry proves the worker/main split: the head is outside main and every
    worker-only commit has a parent that is worker-only or in the baseline's history (a
    parent outside the span is in the baseline's history, since the span is head --not base).
    A worker-only commit whose parents are all main history beyond the baseline may sit on
    absorbed worker work or on a fast-forwarded main commit; ancestry cannot tell which."""
    if head_in_main:
        return False
    return all(any(parent in worker or parent not in span for parent in parents.get(sha, ())) for sha in worker)


def refuses(context: ComparisonContext, consumer: str) -> bool:
    """The one consumer policy. A scope consumer ('scope': check 6, handoff's scope step, rules
    --diff) compares BASE..HEAD and refuses every decision but fresh. Verifier preparation
    ('preparation') refuses a pair proven obsolete; any other pair keeps preparation's
    existing contract and guards (a missing main, an unrelated arm pair, missing objects)."""
    if consumer == "scope":
        return context.refused
    if consumer == "preparation":
        return context.proven_obsolete
    raise ValueError(f"unknown comparison-context consumer {consumer!r}")


def require_fresh_comparison_context(repo: Path, *, consumer: str = "scope", **kwargs) -> ComparisonContext:
    """The consumer seam: return the context, or raise ComparisonContextRefusal when *consumer* refuses it."""
    context = classify_comparison_context(repo, **kwargs)
    if refuses(context, consumer):
        raise ComparisonContextRefusal(context)
    return context


def _cli_context(args: argparse.Namespace) -> int:
    context = classify_comparison_context(Path(args.root).resolve(), baseline=args.baseline, head=args.head,
                                          main_branch=args.main, trusted_main=args.trusted_main)
    print(json.dumps(context.as_dict(), indent=2, sort_keys=True) if args.json else context.render())
    return COMPARISON_CONTEXT_EXIT if context.refused else 0


def _cli_check(args: argparse.Namespace) -> int:
    project_root = Path(args.root).resolve()
    try:
        spec_file = _locate_spec_file(project_root, args.spec)
    except AmbiguousSpecFile as exc:
        print(f"DENY ambiguous_spec {exc}")
        return 1
    if spec_file is not None:
        spec_relpath = _norm(str(spec_file.relative_to(project_root)))
        kit_dir = spec_file.parent.parent
        scope = scope_from_main(project_root, spec_relpath, args.main)
    else:
        spec_relpath = args.spec
        kit_dir = project_root / "canonical" if (project_root / "canonical").is_dir() else project_root / ".nightshift"
        scope = None

    if args.paths_from_stdin:
        paths = [line.strip() for line in sys.stdin if line.strip()]
    else:
        paths = list(args.paths)

    decisions = [
        classify_write(path, scope, project_root, kit_dir, spec_relpath)
        for path in paths
    ]

    if args.json:
        print(json.dumps([
            {"allowed": d.allowed, "reason": d.reason, "path": d.path} for d in decisions
        ], indent=2))
    else:
        for d in decisions:
            print(f"{'ALLOW' if d.allowed else 'DENY'} {d.reason} {d.path}")

    return 0 if all(d.allowed for d in decisions) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scope_guard.py")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="Classify paths against a spec's declared write scope.")
    check.add_argument("--spec", required=True, help="Spec ID or path (project-root-relative).")
    check.add_argument("--root", required=True, help="Project root (git toplevel).")
    check.add_argument("--main", default="main", help="Main branch to read scope: from (default: main).")
    check.add_argument("--json", action="store_true", help="Emit JSON instead of text lines.")
    check.add_argument("--paths-from-stdin", action="store_true", help="Read newline-separated paths from stdin.")
    check.add_argument("paths", nargs="*", help="Paths to classify.")
    check.set_defaults(func=_cli_check)

    context = sub.add_parser("context", help="Classify a (baseline, head) comparison pair against main (BUG-NS-KIT-328).")
    context.add_argument("--root", required=True, help="Repository root.")
    context.add_argument("--baseline", required=True, help="The supplied comparison baseline.")
    context.add_argument("--head", required=True, help="The worker head.")
    context.add_argument("--main", default="main", help="Trusted local main branch (default: main).")
    context.add_argument("--trusted-main", default=None, help="Optional commit the main branch must equal.")
    context.add_argument("--json", action="store_true", help="Emit JSON instead of the text diagnostic.")
    context.set_defaults(func=_cli_context)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
