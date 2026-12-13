"""SPEC-291: typed, indexed per-spec artifacts under ``reports/<SPEC-ID>/artifacts/``.

A spec's lifecycle decisions are made on evidence that evaporates the moment
the decision is committed. This module gives the single lifecycle owner
(``status_store.transition_commit_backed`` and the promotion entrypoint in
``spec_promotion.py``) a durable place to write *why* a transition happened:
one JSON artifact file per record, indexed by a machine-readable
``artifacts/index.json`` that a later reader can recall from without the
acting session's transcript.

No new concurrent writer is introduced (NFR-001 waiver): every write here
happens synchronously, inline, from the single durable-transition choke
point that was already the sole writer of the status checkpoint and the
frontmatter.
"""
from __future__ import annotations

import dependency_registry

import argparse
import base64
import errno
import json
import os
import re
import stat
import sys
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import lifecycle
from lifecycle import ARTIFACT_INDEX_FIELDS, ARTIFACT_TYPES, is_judgment_transition

ARTIFACTS_SUBDIR = "artifacts"
INDEX_FILENAME = "index.json"

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class ArtifactError(RuntimeError):
    """Raised when a spec artifact cannot be durably written or read."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def reports_root_for_spec_path(spec_path: Path) -> Path:
    """Return the ``reports/`` directory that is a sibling of ``spec_path``'s specs dir.

    Mirrors ``status_store.default_db_path_for_specs_dir``'s rule: the specs
    directory (``spec_path``'s parent) and ``reports/`` are siblings under the
    same project/nightshift root, whether that root is ``canonical/`` or a
    plain test fixture directory.
    """
    specs_dir = Path(spec_path).resolve().parent
    root = specs_dir.parent if specs_dir.name == "specs" else specs_dir
    return root / "reports"


# ---------------------------------------------------------------------------
# SPEC-386: a status edit a terminal durable row will never honour is
# rejected at commit time (validate_specs.py --staged, R1/R2) and at
# ``record-transition`` (R3), with one shared message so operators see the
# same wording regardless of which surface catches it. Lives here (not
# status_store.py) because validate_specs.py already imports this module.
# ---------------------------------------------------------------------------

TERMINAL_STATUS_UNBLOCK_DOC = (
    'SKILL.md § "`/nightshift unblock <spec-id>` — Evidence-backed Recovery"'
)
TERMINAL_STATUS_LIFECYCLE_DOC = (
    'SPEC-GUIDE.md § "Durable status governs terminal transitions (SPEC-386)"'
)


def terminal_status_conflict_message(spec_id: str, file_status: str, durable_status: str) -> str:
    """SPEC-386 R2: the spec ID, both statuses, why (SPEC-296-008), and what
    to do instead (``unblock_spec.py`` or an operator-authorized
    ``transition_commit_backed``, ``done`` is final), pointing at
    documentation sections that exist in the kit.
    """
    return (
        f"{spec_id}: frontmatter status {file_status!r} will not take effect -- "
        f"the durable status store already has this spec at {durable_status!r}, "
        "a terminal status that is immutable via frontmatter (SPEC-296-008; BUG-313 R2). "
        "To move a durable 'blocked' spec forward, use unblock_spec.py "
        f"(prepare / record_attempt / finalize -- {TERMINAL_STATUS_UNBLOCK_DOC}); "
        "for an explicit operator decision, call StatusStore.transition_commit_backed "
        f"with a reason ({TERMINAL_STATUS_LIFECYCLE_DOC}). "
        "'done' is final and cannot be reopened by any frontmatter edit."
    )


def durable_terminal_conflict(
    specs_dir: Path, spec_id: str, new_status: str,
) -> tuple[str | None, str | None]:
    """SPEC-386 R1/R3: look up ``spec_id``'s latest durable row under
    ``specs_dir`` and decide whether ``new_status`` conflicts with it.

    Returns ``(message, warning)``:

    - ``(None, None)`` -- no conflict (no store, no durable row, durable row
      already equals ``new_status``, or durable row is not terminal).
    - ``(message, None)`` -- a blocking conflict; ``message`` is the R2 text.
    - ``(None, warning)`` -- the store exists but could not be read (R4): a
      warning naming the store path, never a silent pass, never a block.
    """
    import status_store

    db_path = status_store.default_db_path_for_specs_dir(Path(specs_dir))
    if not db_path.exists():
        return None, None  # R4: no store at all -- pass exactly as today
    if not db_path.is_file():
        return None, f"WARNING: SPEC-386 status-store check could not open {db_path}: not a regular file"
    # ``read_durable_states_readonly`` fails open: it returns ``{}`` both when
    # the store cannot be opened/read AND would return ``{}`` for a request
    # naming no spec ids, but never for a non-empty request against a real,
    # openable file -- a successful read always seeds every requested id with
    # at least ``None`` before querying. An empty result here therefore means
    # the existing file could not be opened, which R4 requires as a warning,
    # never a silent pass.
    states = status_store.read_durable_states_readonly(db_path, [spec_id])
    if not states:
        return None, f"WARNING: SPEC-386 status-store check could not open {db_path}"
    state = states.get(spec_id)
    if state is None:
        return None, None
    durable_status = str(state.get("status") or "")
    if not durable_status or durable_status not in status_store.TERMINAL_DURABLE_STATUSES:
        return None, None
    if durable_status == new_status:
        return None, None
    return terminal_status_conflict_message(spec_id, new_status, durable_status), None


def artifacts_dir(reports_root: Path, spec_id: str) -> Path:
    return Path(reports_root) / spec_id / ARTIFACTS_SUBDIR


def index_path(reports_root: Path, spec_id: str) -> Path:
    return artifacts_dir(reports_root, spec_id) / INDEX_FILENAME


def read_index(reports_root: Path, spec_id: str) -> list[dict[str, Any]]:
    """Return the artifact index entries for ``spec_id``, or ``[]`` if absent.

    Best-effort: a missing or malformed index is treated as no artifacts
    rather than raised, so read paths (board panel, kickoff brief) never
    break on an unrelated spec's absent history (R7 non-retroactivity).
    """
    path = index_path(reports_root, spec_id)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return list(entries) if isinstance(entries, list) else []


# SPEC-360 R2/R4/R5: index diagnostics and the bounded, index-bound content reader used by the
# board. The reader treats every artifact as untrusted display data: it resolves only an exact
# key present in the owning spec's own index, checks realpath containment on the file it
# actually opens, and decides size and type before any content is returned.
TEXT_PREVIEW_LIMIT_BYTES = 1024 * 1024
RASTER_PREVIEW_LIMIT_BYTES = 10 * 1024 * 1024
_TEXT_PREVIEW_MEDIA = {
    ".json": "application/json", ".jsonl": "application/x-ndjson", ".md": "text/markdown",
    ".txt": "text/plain", ".log": "text/plain", ".py": "text/x-python",
}
_RASTER_PREVIEW_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_INDEX_STATE_NAMES = {"absent": "missing", "malformed": "invalid", "unavailable": "unavailable"}


class ArtifactReadError(Exception):
    """A rejected artifact read: an HTTP status, a closed error code and a content-free message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def read_index_state(reports_root: Path, spec_id: str) -> tuple[str, list[dict[str, Any]], str]:
    """Return ``(state, entries, detail)`` distinguishing every index condition.

    ``state`` is ``missing`` (no index file), ``invalid`` (not a well-formed index of this
    spec), ``unavailable`` (an I/O error, not absence), ``empty`` (valid, no entries) or
    ``available``. ``entries`` is ``[]`` unless the index is valid; ``detail`` never carries a
    host path. ``read_index`` keeps its lenient ``[]`` contract for its other callers.
    """
    status, entries, detail = _read_index_strict(reports_root, spec_id)
    if status == "ok":
        return ("available" if entries else "empty"), entries, ""
    return _INDEX_STATE_NAMES[status], [], detail


def _raster_signature_matches(media_type: str, head: bytes) -> bool:
    if media_type == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    return media_type == "image/webp" and head[:4] == b"RIFF" and head[8:12] == b"WEBP"


_OUTSIDE_MESSAGE = "the artifact resolves outside this spec's artifact directory"
_NOT_FOUND_MESSAGE = "no such artifact is indexed for this spec"
_UNREADABLE_MESSAGE = "the artifact could not be read"


def _open_at(parent: int, name: str, flags: int) -> int:
    """Open one path component below ``parent`` without following a symlink, or raise a typed refusal."""
    try:
        return os.open(name, flags | getattr(os, "O_CLOEXEC", 0), dir_fd=parent)
    except OSError as exc:
        try:
            linked = stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
        except OSError:
            linked = False
        if linked or exc.errno == errno.ELOOP:
            raise ArtifactReadError(400, "invalid_path", _OUTSIDE_MESSAGE) from None
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            raise ArtifactReadError(404, "artifact_not_found", _NOT_FOUND_MESSAGE) from None
        raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None


def _open_regular_file(reports_root: Path, spec_id: str, members: list[str]) -> int:
    """Open ``<reports root>/<spec id>/artifacts/<members>`` and return the descriptor of a regular file.

    The path is walked one component at a time from the reports root, each step ``O_NOFOLLOW``
    relative to the previous directory descriptor, so a symlink at any component below the reports
    root (the spec directory, ``artifacts``, a subdirectory or the file) is refused and can never
    redefine where the spec's artifact directory is. The reports root itself is the trust anchor.
    Anything that is not a regular file (directory, FIFO, device, socket) is refused without being
    opened, and the final open is ``O_NONBLOCK`` so a FIFO swapped in mid-request cannot block.
    Every descriptor opened here is closed on every path; only the returned one is the caller's.
    """
    names = [spec_id, ARTIFACTS_SUBDIR, *members]
    try:
        parent = os.open(reports_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None
    try:
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        for name in names[:-1]:
            child = _open_at(parent, name, directory_flags)
            os.close(parent)
            parent = child
        try:
            info = os.stat(names[-1], dir_fd=parent, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            raise ArtifactReadError(404, "artifact_not_found", _NOT_FOUND_MESSAGE) from None
        except OSError:
            raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None
        if stat.S_ISLNK(info.st_mode):
            raise ArtifactReadError(400, "invalid_path", _OUTSIDE_MESSAGE)
        if not stat.S_ISREG(info.st_mode):
            raise ArtifactReadError(404, "artifact_not_found", _NOT_FOUND_MESSAGE)
        fd = _open_at(parent, names[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                      | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0))
    finally:
        os.close(parent)
    try:
        regular = stat.S_ISREG(os.fstat(fd).st_mode)  # the entry could have been swapped after the check above
    except OSError:
        os.close(fd)
        raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None
    if not regular:
        os.close(fd)
        raise ArtifactReadError(404, "artifact_not_found", _NOT_FOUND_MESSAGE)
    return fd


def read_indexed_artifact(reports_root: Path, spec_id: str, key: Any) -> dict[str, Any]:
    """Read one indexed artifact for the board, or raise ``ArtifactReadError``.

    ``key`` must be an exact index key ``artifacts/<relative-member>`` of *this* spec. The spec's
    ``artifacts`` directory must be the real directory ``<reports root>/<spec id>/artifacts``: a
    symlink anywhere between the reports root and the file is refused, not followed.
    """
    prefix = f"{ARTIFACTS_SUBDIR}/"
    if (not isinstance(key, str) or not key.startswith(prefix) or "\x00" in key or len(key) > 1024
            or not lifecycle.is_safe_relative_posix_path(key)):
        raise ArtifactReadError(400, "invalid_path", "path must be an exact artifact index key such as artifacts/<file>")
    if (not isinstance(spec_id, str) or spec_id in ("", ".", "..") or "/" in spec_id or "\x00" in spec_id
            or os.path.islink(Path(reports_root) / spec_id) or os.path.islink(artifacts_dir(reports_root, spec_id))):
        # Refused before the index is read, so a linked target's index cannot be probed either.
        raise ArtifactReadError(400, "invalid_path", _OUTSIDE_MESSAGE)
    state, entries, _ = read_index_state(reports_root, spec_id)
    if state == "missing":
        raise ArtifactReadError(404, "index_missing", "this spec has no artifact index")
    if state == "invalid":
        raise ArtifactReadError(409, "index_invalid", "this spec's artifact index is not valid")
    if state == "unavailable":
        raise ArtifactReadError(503, "artifact_unavailable", "the artifact index could not be read")
    entry = next((item for item in entries if item.get("path") == key), None)
    if entry is None:
        raise ArtifactReadError(404, "artifact_not_found", _NOT_FOUND_MESSAGE)
    fd = _open_regular_file(reports_root, spec_id, key[len(prefix):].split("/"))
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)  # fdopen does not take ownership of the descriptor when it fails
        raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None
    try:
        with handle:
            info = os.fstat(handle.fileno())
            suffix = os.path.splitext(key)[1].lower()
            media_type = _TEXT_PREVIEW_MEDIA.get(suffix)
            raster = False
            if media_type is None:
                media_type = _RASTER_PREVIEW_MEDIA.get(suffix)
                raster = media_type is not None
            if media_type is None:
                raise ArtifactReadError(415, "preview_unsupported", "this artifact type has no safe preview")
            limit = RASTER_PREVIEW_LIMIT_BYTES if raster else TEXT_PREVIEW_LIMIT_BYTES
            if info.st_size > limit:
                raise ArtifactReadError(413, "artifact_too_large", f"artifact exceeds the {limit // (1024 * 1024)} MiB preview limit")
            data = handle.read(limit + 1)
    except ArtifactReadError:
        raise
    except OSError:
        raise ArtifactReadError(503, "artifact_unavailable", _UNREADABLE_MESSAGE) from None
    if len(data) > limit:  # the file grew after the size check
        raise ArtifactReadError(413, "artifact_too_large", f"artifact exceeds the {limit // (1024 * 1024)} MiB preview limit")
    if raster:
        if not _raster_signature_matches(media_type, data[:12]):
            raise ArtifactReadError(415, "preview_unsupported", "the file content does not match its image type")
        content, encoding = base64.b64encode(data).decode("ascii"), "base64"
    else:
        try:
            content, encoding = data.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            raise ArtifactReadError(415, "preview_unsupported", "the artifact is not valid UTF-8 text") from None
    return {
        "spec_id": spec_id, "path": key, "type": entry.get("type"), "summary": entry.get("summary"),
        "media_type": media_type, "encoding": encoding, "content": content, "size_bytes": len(data),
    }


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.strip().lower()).strip("-")
    return slug or "artifact"


def write_artifact(
    reports_root: Path,
    spec_id: str,
    *,
    type: str,
    actor: str,
    summary: str,
    content: Mapping[str, Any],
    created: str | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    """Write one artifact JSON file and append its entry to the spec's index.

    Returns the index entry that was appended.
    """
    if type not in ARTIFACT_TYPES:
        raise ArtifactError(
            f"artifact type {type!r} is not on the registry: {sorted(ARTIFACT_TYPES)}"
        )
    if not isinstance(actor, str) or not actor.strip():
        raise ArtifactError("artifact actor must be a non-empty string")
    if not isinstance(summary, str) or not summary.strip():
        raise ArtifactError("artifact summary must be a non-empty string")

    created_at = created or _utc_now()
    directory = artifacts_dir(reports_root, spec_id)
    if _symlinked_index_component(reports_root, spec_id):
        # SPEC-370 R2: refuse before any directory is created or any byte is written -- a
        # symlinked spec dir, artifacts dir or index file is never a supported write target.
        raise ArtifactError(
            f"refusing to write artifact for {spec_id}: its artifacts location is not a "
            "supported layout (a symlinked path component)"
        )
    directory.mkdir(parents=True, exist_ok=True)

    stamp = created_at.replace(":", "").replace("-", "")
    stem = filename or f"{stamp}-{_slugify(type)}-{_slugify(summary)[:40]}"
    if not stem.endswith(".json"):
        stem = f"{stem}.json"
    target = directory / stem
    suffix = 2
    while target.exists():
        target = directory / f"{stem[:-5]}-{suffix}.json"
        suffix += 1

    payload = {
        "kind": "spec_artifact",
        "schema_version": 1,
        "spec_id": spec_id,
        "type": type,
        "created": created_at,
        "actor": actor,
        "summary": summary,
        **dict(content),
    }
    target.write_text(
        json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    relative_path = f"{ARTIFACTS_SUBDIR}/{target.name}"
    entry = {
        "type": type,
        "created": created_at,
        "actor": actor,
        "summary": summary,
        "path": relative_path,
    }
    _append_index_entry(reports_root, spec_id, entry)
    return entry


def _append_index_entry(reports_root: Path, spec_id: str, entry: Mapping[str, Any]) -> None:
    path = index_path(reports_root, spec_id)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArtifactError(f"artifact index unreadable: {path}") from exc
        entries = data.get("entries") if isinstance(data, dict) else None
        entries = list(entries) if isinstance(entries, list) else []
    else:
        entries = []
    entries.append(dict(entry))
    path.write_text(
        json.dumps({"schema_version": 1, "spec_id": spec_id, "entries": entries}, indent=2) + "\n",
        encoding="utf-8",
    )


def write_status_transition_artifact(
    reports_root: Path,
    spec_id: str,
    *,
    from_status: str,
    to_status: str,
    actor: str,
    reason: str,
    evidence: Iterable[str] = (),
    run_id: str | None = None,
    created: str | None = None,
    spec_path: Path | None = None,
    expected_status: str | None = None,
    reconsider_when: str | None = None,
    state_rationale_evidence: Iterable[Mapping[str, Any]] = (),
    provenance: str = "authored",
    closure: Mapping[str, Any] | None = None,
    lift_evidence: str | None = None,
    superseded_by: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Write the R3 ``status-transition`` artifact for one durable transition.

    SPEC-357 R2: when ``spec_path`` is given, the artifact additionally
    carries an additive ``state_rationale`` snapshot, and the spec's
    ``## State rationale`` section is upserted with ``record`` pointing at
    this exact artifact -- through :func:`capture_state_rationale`, the one
    shared routine every mutation boundary calls. Omitting ``spec_path``
    (a caller with no addressable file) skips capture entirely.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ArtifactError("status-transition artifact requires a non-empty reason")
    content = {
        "from": from_status,
        "to": to_status,
        "reason": reason.strip(),
        "evidence": list(evidence),
        "run_id": run_id,
    }
    if closure is not None:
        content["closure"] = dict(closure)
    if lift_evidence is not None:
        content["lift_evidence"] = lift_evidence
    if superseded_by is not None:  # SPEC-NS-KIT-352 R7: the normalised successor targets
        content["superseded_by"] = [dict(row) for row in superseded_by]
    if to_status == "closed" or from_status == "closed":
        lifecycle.validate_closure_transition(from_status, to_status, closure=closure,
            latest_closure=latest_closure_record(reports_root, spec_id),
            lift_evidence=lift_evidence, reason=reason)
    summary = f"{from_status} -> {to_status}: {reason.strip()[:120]}"
    if spec_path is not None:
        captured = capture_state_rationale(
            reports_root, spec_id, Path(spec_path),
            artifact_type="status-transition", actor=actor, summary=summary,
            artifact_content=content, status=to_status, reason=reason,
            reconsider_when=reconsider_when, evidence=state_rationale_evidence,
            provenance=provenance, created=created, expected_status=expected_status,
            closure=closure, lift_evidence=lift_evidence,
        )
        if captured["unchanged"]:
            for item in reversed(read_index(reports_root, spec_id)):
                if item.get("path") == captured["record"]:
                    return item
            raise ArtifactError(
                f"state rationale record {captured['record']!r} does not resolve "
                f"in the artifact index for {spec_id}"
            )
        return captured["artifact"]
    return write_artifact(
        reports_root, spec_id,
        type="status-transition", actor=actor,
        summary=summary, content=content, created=created,
    )


def latest_closure_record(reports_root: Path, spec_id: str) -> dict[str, Any] | None:
    """Newest indexed closure wins, including a malformed newest record (fail closed)."""
    for entry in reversed(read_index(reports_root, spec_id)):
        if entry.get("type") != "status-transition":
            continue
        artifact = read_indexed_artifact(reports_root, spec_id, entry["path"])
        content = json.loads(artifact["content"])
        if content.get("to") == "closed":
            return content.get("closure")
    return None


def capture_state_rationale(
    reports_root: Path,
    spec_id: str,
    spec_path: Path,
    *,
    artifact_type: str,
    actor: str,
    summary: str,
    artifact_content: Mapping[str, Any],
    status: str,
    reason: str,
    reconsider_when: str | None = None,
    evidence: Iterable[Mapping[str, Any]] = (),
    provenance: str = "authored",
    created: str | None = None,
    expected_status: str | None = None,
    expected_record: str | None = None,
    closure: Mapping[str, Any] | None = None,
    lift_evidence: str | None = None,
) -> dict[str, Any]:
    """SPEC-357 R3: the single shared state-rationale capture routine.

    Writes one typed artifact carrying an additive ``state_rationale``
    snapshot, then upserts the spec's ``## State rationale`` section with
    ``record`` set to that artifact's indexed path -- artifact first, since
    the section's ``record`` names it (R2). Returns
    ``{"unchanged": bool, "record": str, "artifact": dict | None}``;
    ``artifact`` is ``None`` only when ``unchanged`` is ``True``.

    Idempotent: repeating an identical already-applied capture (same
    six-field snapshot, section's ``record`` already set) is a no-op that
    returns the existing record rather than writing duplicate history.
    ``expected_status``/``expected_record`` name what the caller believes is
    currently true; a mismatch is refused as a stale/competing revision
    rather than silently overwritten (R3).

    A caller that omits ``reconsider_when`` for a ``draft``/``planned``/
    ``blocked`` status (SPEC-358 owns *enforcing* that it be supplied; this
    spec owns capture only) is not refused outright -- refusing would break
    every pre-existing caller of a boundary this spec did not get to update
    everywhere at once (e.g. the board UI, which does not yet send it). The
    plain artifact is still written with no ``state_rationale`` key and the
    section is left untouched, so a reader honestly sees ``legacy_missing``
    (R5) rather than a knowingly schema-invalid declaration with
    ``reconsider_when: null``. Any *other* validation failure (a malformed
    evidence locator, wrong schema_version, ...) is a genuine caller bug and
    is still refused before any write (see ``mapping_errors`` below).
    """
    from spec_frontmatter import parse_spec_file

    reason = reason.strip() if isinstance(reason, str) else ""
    mapping: dict[str, Any] = {
        "schema_version": lifecycle.STATE_RATIONALE_SCHEMA_VERSION,
        "status": status,
        "reason": reason,
        "reconsider_when": reconsider_when,
        "evidence": [dict(item) for item in evidence],
        "provenance": provenance,
        "record": None,
    }
    if closure is not None:
        mapping["closure"] = dict(closure)
    if lift_evidence is not None:
        mapping["lift_evidence"] = lift_evidence
    mapping_errors = lifecycle.validate_state_rationale_mapping(mapping)
    missing_trigger_only = mapping_errors == [
        "reconsider_when is required (non-empty) when status is draft/planned/blocked"
    ]
    if mapping_errors and not missing_trigger_only:
        raise ArtifactError("state rationale is invalid: " + "; ".join(mapping_errors))

    spec_path = Path(spec_path)
    parsed = parse_spec_file(spec_path)
    current_section = lifecycle.parse_state_rationale(parsed.body)
    current_status = str(parsed.frontmatter.get("status") or "")
    current_record = current_section.get("record") if current_section else None

    if expected_status is not None and current_status != expected_status:
        raise ArtifactError(
            f"state rationale capture refused for {spec_id}: expected status "
            f"{expected_status!r}, found {current_status!r} (stale revision)"
        )
    if expected_record is not None and current_record != expected_record:
        raise ArtifactError(
            f"state rationale capture refused for {spec_id}: expected record "
            f"{expected_record!r}, found {current_record!r} (stale revision)"
        )
    if missing_trigger_only:
        entry = write_artifact(
            reports_root, spec_id, type=artifact_type, actor=actor, summary=summary,
            content=dict(artifact_content), created=created,
        )
        return {"unchanged": False, "record": None, "artifact": entry, "skipped": True}
    if (
        current_section is not None and current_record
        and lifecycle.state_rationale_snapshots_equal(current_section, mapping)
    ):
        return {"unchanged": True, "record": current_record, "artifact": None}

    entry = write_artifact(
        reports_root, spec_id, type=artifact_type, actor=actor, summary=summary,
        content={**dict(artifact_content), "state_rationale": lifecycle.state_rationale_snapshot(mapping)},
        created=created,
    )
    mapping["record"] = entry["path"]
    _write_state_rationale_section(spec_path, parsed, mapping)
    return {"unchanged": False, "record": entry["path"], "artifact": entry}


def _write_state_rationale_section(spec_path: Path, parsed: Any, mapping: Mapping[str, Any]) -> None:
    """Rewrite ``spec_path`` with ``mapping`` upserted into its body section.

    Reuses ``spec_frontmatter``'s low-level serialiser/atomic-write helpers
    read-only rather than adding a second public frontmatter writer -- this
    module owns no frontmatter field, only the body section.
    """
    from spec_frontmatter import _atomic_write, _serialise_frontmatter

    new_body = lifecycle.upsert_state_rationale_section(parsed.body, mapping)
    fm_text = _serialise_frontmatter(parsed.frontmatter)
    new_content = (
        f"---\n{fm_text}---\n{new_body}" if parsed.end_delim_trailing_newline
        else f"---\n{fm_text}---{new_body}"
    )
    _atomic_write(spec_path, new_content)


def record_authoring_decision(
    spec_path: Path,
    *,
    status: str,
    reason: str,
    actor: str,
    reconsider_when: str | None = None,
    evidence: Iterable[Mapping[str, Any]] = (),
    provenance: str = "authored",
    findings: Iterable[str] = (),
) -> dict[str, Any]:
    """SPEC-357 R2/R3: the authoring / reason-only-revision capture boundary.

    Initial creation of a draft/planned spec -- or any later change to its
    declaration with no accompanying lifecycle-status transition -- reuses
    the existing ``decision`` artifact type/shape rather than inventing a
    synthetic status transition to explain it.
    """
    from spec_frontmatter import parse_spec_file

    spec_path = Path(spec_path)
    spec_id = str(parse_spec_file(spec_path).frontmatter.get("id") or "")
    if not spec_id:
        raise ArtifactError(f"spec id missing from {spec_path.name}")
    decision = lifecycle.decision_record(
        trigger="state_rationale_authoring", current_state=status, candidates=[status],
        reason=reason, findings=list(findings), resolution=reason, rationale=reason,
        authority=actor,
    )
    return capture_state_rationale(
        reports_root_for_spec_path(spec_path), spec_id, spec_path,
        artifact_type="decision", actor=actor,
        summary=f"state rationale authored: {status} -- {reason.strip()[:100]}",
        artifact_content={"decision": decision},
        status=status, reason=reason, reconsider_when=reconsider_when,
        evidence=evidence, provenance=provenance,
    )


def _git_index_paths(root: Path, relatives: list[str]) -> set[str] | None:
    """Repo-relative paths (of ``relatives``) present in HEAD or the index; None if git is unusable."""
    import subprocess
    if not relatives:
        return set()
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "-z", "--", *relatives],
            capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return {item for item in done.stdout.decode("utf-8", "replace").split("\0") if item}


def untracked_references(spec_path: Path) -> dict[str, list[str]]:
    """BUG-NS-KIT-127 R1: referenced files that are neither tracked in HEAD nor staged.

    References: checked LE evidence, ``proof/evidence.json`` ``sources`` (repo-root
    relative), ``artifacts/index.json`` entries, and the release handoff when
    ``release_handoff.impact`` is ``required``. Only existing files count. Returns
    ``stage_with_done`` (the spec file and anything under ``reports/<ID>/``) and
    ``outside`` (repo-root-relative paths); both empty when git is unavailable.
    """
    from spec_frontmatter import parse_spec_file

    spec_path = Path(spec_path).resolve()
    empty: dict[str, list[str]] = {"stage_with_done": [], "outside": []}
    parsed = parse_spec_file(spec_path)
    spec_id = str(parsed.frontmatter.get("id") or "")
    root = _find_git_root(spec_path.parent)
    if not spec_id or root is None:
        return empty
    root = root.resolve()
    kit_dir = spec_path.parent.parent
    report_dir = (reports_root_for_spec_path(spec_path) / spec_id).resolve()
    candidates: list[Path] = [spec_path]

    import validate_specs
    _checked, _unchecked, refs = validate_specs._live_execution_items(parsed.body.splitlines())
    for reference in refs.values():
        if reference and validate_specs._evidence_reference_exists(reference, spec_path):
            for base in (spec_path.parent, kit_dir, kit_dir.parent):
                if (base / reference).is_file():
                    candidates.append(base / reference)
                    break

    def load(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    proof = load(report_dir / "artifacts" / "proof" / "evidence.json")
    if isinstance(proof, dict) and isinstance(proof.get("sources"), dict):
        candidates += [root / str(name) for name in proof["sources"]]
    index = load(report_dir / "artifacts" / INDEX_FILENAME)
    if isinstance(index, dict) and isinstance(index.get("entries"), list):
        for entry in index["entries"]:
            name = str(entry.get("path", "")) if isinstance(entry, dict) else ""
            if name and not name.startswith("/") and ".." not in Path(name).parts:
                candidates.append(report_dir / name)
    declaration = parsed.frontmatter.get("release_handoff")
    if isinstance(declaration, dict) and declaration.get("impact") == "required":
        candidates.append(kit_dir / "release-handoffs" / f"{spec_id}.json")

    relatives: dict[str, Path] = {}
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            relative = resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            relatives[relative] = resolved
    known = _git_index_paths(root, sorted(relatives))
    if known is None:
        return empty
    result: dict[str, list[str]] = {"stage_with_done": [], "outside": []}
    for relative in sorted(set(relatives) - known):
        inside = relatives[relative] == spec_path or relatives[relative].is_relative_to(report_dir)
        result["stage_with_done" if inside else "outside"].append(relative)
    return result


def validate_artifact_index(
    reports_root: Path,
    spec_id: str,
    *,
    allowed_types: Collection[str] = ARTIFACT_TYPES,
    tracked_paths: Collection[str] | None = None,
    canonical_relative_prefix: str = "",
) -> list[str]:
    """Validate one spec's ``artifacts/index.json`` (R6).

    Returns an empty list when the spec has no ``artifacts/`` directory at
    all (R7: absence is never a finding). When the directory exists, checks:
    schema-conformant entries, on-registry types, every listed path exists
    (and is git-tracked when ``tracked_paths`` is supplied), and every file
    physically present under ``artifacts/`` is listed in the index (orphan
    detection).

    ``canonical_relative_prefix`` lets a caller whose ``tracked_paths`` are
    canonical-root-relative (e.g. ``reports/SPEC-1/artifacts/x.json``) supply
    that prefix so path membership can be checked correctly.
    """
    directory = artifacts_dir(reports_root, spec_id)
    if not directory.is_dir():
        return []

    errors: list[str] = []
    path = index_path(reports_root, spec_id)
    if not path.is_file():
        errors.append(f"{spec_id}: artifacts/ exists with no index.json")
        return errors

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{spec_id}: artifacts/index.json is not valid JSON: {exc}"]

    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return [f"{spec_id}: artifacts/index.json must be a mapping with an 'entries' list"]

    listed_names: set[str] = set()
    for position, entry in enumerate(data["entries"]):
        prefix = f"{spec_id}: artifacts/index.json entries[{position}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix} must be a mapping")
            continue
        missing = [field for field in ARTIFACT_INDEX_FIELDS if not str(entry.get(field, "")).strip()]
        if missing:
            errors.append(f"{prefix} missing required field(s): {', '.join(missing)}")
            continue
        entry_type = entry["type"]
        if entry_type not in allowed_types:
            errors.append(
                f"{prefix} has off-registry type {entry_type!r}; allowed: {sorted(allowed_types)}"
            )
        entry_path = str(entry["path"])
        if not entry_path.startswith(f"{ARTIFACTS_SUBDIR}/") or "/../" in entry_path or entry_path.startswith("/"):
            errors.append(f"{prefix} path must be a safe relative artifacts/<file> path, got {entry_path!r}")
            continue
        listed_names.add(entry_path.split("/", 1)[1])
        artifact_file = directory / entry_path.split("/", 1)[1]
        if not artifact_file.is_file():
            errors.append(f"{prefix} lists missing file: {entry_path}")
        if tracked_paths is not None:
            relative = f"{canonical_relative_prefix}reports/{spec_id}/{entry_path}"
            if relative not in tracked_paths:
                errors.append(f"{prefix} references an untracked artifact file: {entry_path}")

    for artifact_file in sorted(directory.glob("*")):
        if artifact_file.is_dir() or artifact_file.name == INDEX_FILENAME:
            continue
        if artifact_file.name not in listed_names:
            errors.append(
                f"{spec_id}: orphan artifact file not listed in index.json: "
                f"{ARTIFACTS_SUBDIR}/{artifact_file.name}"
            )

    return errors


# ---------------------------------------------------------------------------
# SPEC-359 R4/R5/R6: read-only resolution of a spec's current rationale record
# and of its persisted-versus-working provenance.
#
# Nothing here writes, stages, commits or promotes. The record is selected by
# the EXACT path the spec's own ``## State rationale`` section names -- never by
# newest timestamp, commit subject or matching title -- and every failure mode
# is a distinct quality rather than a raised error, so one spec's corrupt index
# affects that spec only.
# ---------------------------------------------------------------------------

_RECORD_TYPES = frozenset({"decision", "status-transition"})
_HISTORY_CANDIDATES = 5


def parse_rationale_section(body: str) -> tuple[str, Any]:
    """Parse ``body`` once: ``("absent"|"present"|"malformed", section-or-error-text)``."""
    try:
        section = lifecycle.parse_state_rationale(body)
    except lifecycle.StateRationaleError as exc:
        return "malformed", str(exc)
    return ("absent", None) if section is None else ("present", section)


def rationale_stamp(reports_root: Path, spec_id: str, record: str | None) -> tuple:
    """Stat-only stamp of the files a spec's rationale resolution reads (R6)."""
    stamps = []
    paths = [index_path(reports_root, spec_id)]
    if isinstance(record, str) and record.startswith(f"{ARTIFACTS_SUBDIR}/"):
        paths.append(Path(reports_root) / spec_id / record)
    for path in paths:
        try:
            stat = path.stat()
            stamps.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def _symlinked_index_component(reports_root: Path, spec_id: str) -> bool:
    """SPEC-370 R1/R2: is the spec dir, its ``artifacts`` dir, or the index file itself a symlink?

    Mirrors ``read_indexed_artifact``'s caller-level guard (SPEC-368): the reports root is the
    trust anchor, so a symlink at any component between it and the index file redefines nothing
    and is refused rather than followed. Existence is not implied either way -- a component that
    does not exist at all is simply not a symlink.
    """
    spec_dir = Path(reports_root) / spec_id
    directory = artifacts_dir(reports_root, spec_id)
    path = index_path(reports_root, spec_id)
    return os.path.islink(spec_dir) or os.path.islink(directory) or os.path.islink(path)


def _read_index_strict(reports_root: Path, spec_id: str) -> tuple[str, list[dict[str, Any]], str]:
    """Return ``(status, entries, detail)``; status is ok, absent, unavailable or malformed."""
    path = index_path(reports_root, spec_id)
    if _symlinked_index_component(reports_root, spec_id):
        # Refused before the index is read, so a relocated target's entries are never disclosed
        # (matches read_indexed_artifact's reader-level refusal for the same layout).
        return "unavailable", [], "artifacts/index.json is not reachable: a symlinked path component"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "absent", [], "artifacts/index.json does not exist"
    except (OSError, UnicodeDecodeError) as exc:
        return "unavailable", [], f"artifacts/index.json cannot be read: {type(exc).__name__}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return "malformed", [], f"artifacts/index.json is not valid JSON: {exc}"
    entries = data.get("entries") if isinstance(data, dict) else None
    if (not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries)
            or data.get("spec_id") not in (None, spec_id)):
        return "malformed", [], "artifacts/index.json must be a mapping of this spec with an 'entries' list of mappings"
    return "ok", entries, ""


def _historical_context(frontmatter: Mapping[str, Any], reports_root: Path, spec_id: str) -> dict[str, Any] | None:
    """Candidate history for a spec with no rationale section -- never asserted current (R4)."""
    status, entries, _ = _read_index_strict(reports_root, spec_id)
    candidates = [
        item for item in entries
        if item.get("type") in _RECORD_TYPES and isinstance(item.get("path"), str)
        and lifecycle.is_safe_relative_posix_path(item["path"])
    ][-_HISTORY_CANDIDATES:]
    facts: list[str] = []
    if candidates:
        facts.append(f"{len(candidates)} candidate artifact(s), in index order (none is claimed to be the current decision)")
    gap = frontmatter.get("promotion_gap")
    if isinstance(gap, Mapping) and gap:
        facts.append("promotion_gap: " + "; ".join(
            f"{key}={str(gap[key])[:120]}" for key in ("reason", "upstream", "resolution") if gap.get(key)))
    if frontmatter.get("block_reason") or frontmatter.get("blocker_class"):
        facts.append(
            f"blocker fields: class {frontmatter.get('blocker_class')}, reason "
            f"{str(frontmatter.get('block_reason') or '')[:160]}")
    if not facts:
        return None
    return {
        "reason": "; ".join(facts),
        "evidence": [{"kind": "artifact", "spec": spec_id, "path": item["path"]} for item in candidates],
    }


def resolve_state_rationale(
    frontmatter: Mapping[str, Any],
    parsed: tuple[str, Any],
    reports_root: Path,
) -> dict[str, Any] | None:
    """SPEC-359 R4: resolve the exact current rationale record, without writing.

    Returns ``None`` for an excluded family (main/questions/NFR) with no
    optional declaration, else ``{quality, provenance, reason, reconsider_when,
    record, evidence, diagnostics}``. ``quality`` is one of ``recorded``,
    ``reconstructed``, ``legacy_missing``, ``stale``, ``malformed`` or
    ``unavailable`` -- ``recorded`` means the section and its record agree, not
    that the content is true or committed.
    """
    spec_id = str(frontmatter.get("id") or "")
    kind, data = parsed
    diagnostics: list[dict[str, Any]] = []
    if not spec_id or "/" in spec_id or spec_id in (".", ".."):
        # The id names a directory under reports/; an unsafe one is never joined into a path.
        return {"quality": "unavailable", "provenance": None, "reason": None, "reconsider_when": None,
                "record": None, "evidence": [],
                "diagnostics": [{"code": "rationale_index_unavailable",
                                 "reason": "the spec id is not a safe artifact owner name", "evidence": []}]}

    def out(quality: str, section: Mapping[str, Any] | None = None) -> dict[str, Any]:
        section = section or {}
        evidence = section.get("evidence") if isinstance(section.get("evidence"), list) else []
        return {
            "quality": quality,
            "provenance": section.get("provenance") if section.get("provenance") in lifecycle.STATE_RATIONALE_PROVENANCES else None,
            "reason": section.get("reason") if isinstance(section.get("reason"), str) else None,
            "reconsider_when": section.get("reconsider_when") if isinstance(section.get("reconsider_when"), str) else None,
            "record": section.get("record") if isinstance(section.get("record"), str) else None,
            "evidence": [dict(item) for item in evidence if isinstance(item, Mapping)],
            "diagnostics": diagnostics,
        }

    def note(code: str, reason: str, evidence: list[dict[str, Any]] | None = None) -> None:
        diagnostics.append({"code": code, "reason": reason[:1000], "evidence": evidence or []})

    if kind == "absent":
        if not lifecycle.requires_state_rationale(frontmatter):
            return None
        note("rationale_legacy_missing",
             "no '## State rationale' section exists: the original decision is not recorded, and the "
             "generic status-mapping reason does not establish it")
        history = _historical_context(frontmatter, reports_root, spec_id)
        if history:
            note("rationale_historical_context",
                 "historical context only, not asserted to be the current decision: " + history["reason"],
                 history["evidence"])
        return out("legacy_missing")
    if kind == "malformed":
        note("rationale_malformed", str(data))
        return out("malformed")

    section: Mapping[str, Any] = data
    errors = lifecycle.validate_state_rationale_mapping(section)
    if type(section.get("schema_version")) is not int:
        errors.append("schema_version must be an integer")
    if errors:
        note("rationale_malformed", "; ".join(errors[:5]))
        return out("malformed")
    if lifecycle.evidence_quality_label(frontmatter, section) == "stale":
        note("rationale_stale",
             f"the section records status {section.get('status')!r} but the spec's status is "
             f"{frontmatter.get('status')!r}; the record describes an earlier decision")
        return out("stale", section)
    record = section.get("record")
    if not record:
        note("rationale_record_not_declared",
             "the section names no record artifact, so the decision provenance cannot be inspected")
        return out("unavailable", section)

    locator = [{"kind": "artifact", "spec": spec_id, "path": record}]
    status, entries, detail = _read_index_strict(reports_root, spec_id)
    if status in ("absent", "unavailable"):
        note("rationale_index_unavailable", detail, locator)
        return out("unavailable", section)
    if status == "malformed":
        note("rationale_index_malformed", detail, locator)
        return out("malformed", section)
    matching = [item for item in entries if item.get("path") == record]
    if len(matching) > 1:
        note("rationale_index_malformed", "the selected record has duplicate index entries", locator)
        return out("malformed", section)
    if not matching:
        note("rationale_record_not_indexed",
             f"the section's record {record!r} is not listed in the artifact index; "
             "no other entry is substituted", locator)
        return out("unavailable", section)
    if matching[0].get("type") not in _RECORD_TYPES:
        note("rationale_record_wrong_type",
             f"the indexed type {matching[0].get('type')!r} is not a decision or status-transition", locator)
        return out("malformed", section)
    root = Path(reports_root).resolve() / spec_id / ARTIFACTS_SUBDIR
    artifact = (root / record.split("/", 1)[1]).resolve()
    if root != artifact.parent and root not in artifact.parents:
        note("rationale_record_path_escape", "the record path resolves outside the spec's artifacts directory", locator)
        return out("malformed", section)
    try:
        content = json.loads(artifact.read_text(encoding="utf-8"))
    except FileNotFoundError:
        note("rationale_record_unavailable", "the record file does not exist", locator)
        return out("unavailable", section)
    except (OSError, UnicodeDecodeError) as exc:
        note("rationale_record_unavailable", f"the record file cannot be read: {type(exc).__name__}", locator)
        return out("unavailable", section)
    except ValueError as exc:
        note("rationale_record_malformed", f"the record file is not valid JSON: {exc}", locator)
        return out("malformed", section)
    if (not isinstance(content, dict) or content.get("kind") != "spec_artifact"
            or content.get("spec_id") != spec_id or content.get("type") != matching[0].get("type")):
        note("rationale_record_malformed",
             "the record's identity (kind, owner or type) does not match its index entry", locator)
        return out("malformed", section)
    snapshot = content.get("state_rationale")
    if not isinstance(snapshot, dict):
        note("rationale_snapshot_mismatch", "the record carries no rationale snapshot", locator)
        return out("stale", section)
    if not lifecycle.state_rationale_snapshots_equal(section, snapshot):
        note("rationale_snapshot_mismatch",
             "the record's rationale snapshot differs from the current section", locator)
        return out("stale", section)
    if content.get("type") == "status-transition" and content.get("to") != section.get("status"):
        note("rationale_snapshot_mismatch",
             f"the record's transition target {content.get('to')!r} differs from the section status "
             f"{section.get('status')!r}", locator)
        return out("stale", section)
    return out("reconstructed" if section.get("provenance") == "reconstructed" else "recorded", section)


class PersistenceSnapshot:
    """One batched, read-only Git/index snapshot for a project (SPEC-359 R5/R6).

    Built with at most two Git processes for the whole project regardless of
    how many specs it has: one ``status`` over the project's spec and artifact
    globs, and -- only when some spec differs from HEAD -- one ``cat-file
    --batch`` for those specs' committed frontmatter. Labels are per
    project-relative path and never spawn a process. ``--no-optional-locks``
    keeps the read from touching the index.
    """

    def __init__(self, project_root: Path, *, policy: str = "commit-backed",
                 repo_root: Path | None = None, entries: dict[str, str] | None = None,
                 ignored_dirs: Iterable[str] = (), head_status: dict[str, str | None] | None = None,
                 error: str | None = None, processes: int = 0) -> None:
        self.project_root = Path(project_root)
        self.policy = policy
        self.repo_root = repo_root
        self.entries = entries or {}
        self.ignored_dirs = tuple(ignored_dirs)
        self.head_status = head_status or {}
        self.error = error
        self.processes = processes
        self._prefix = ""
        if repo_root is not None:
            try:
                rel = self.project_root.relative_to(repo_root).as_posix()
                self._prefix = "" if rel == "." else rel + "/"
            except ValueError:
                self.repo_root = None

    @property
    def available(self) -> bool:
        return self.policy == "private-local" or (self.repo_root is not None and self.error is None)

    def _git_path(self, relative: str) -> str:
        return self._prefix + relative

    def label(self, relative: str) -> str:
        """committed, staged, working_tree_only, private_local or unknown for one project-relative path."""
        if self.policy == "private-local":
            return "private_local"
        if self.repo_root is None or self.error is not None:
            return "unknown"
        git_path = self._git_path(relative)
        if not (self.project_root / relative).exists():
            return "unknown"
        code = self.entries.get(git_path)
        if code is None:
            if any(git_path.startswith(prefix) for prefix in self.ignored_dirs):
                return "private_local"
            return "committed"
        if code == "!!":
            return "private_local"
        if code == "??":
            return "working_tree_only"
        index, worktree = code[0], code[1]
        if worktree != " ":
            return "working_tree_only"
        return "staged" if index != " " else "committed"

    def partially_staged(self, relatives: Iterable[str]) -> list[str]:
        """Paths staged AND further modified in the working tree (index holds older bytes)."""
        found = []
        for relative in relatives:
            code = self.entries.get(self._git_path(relative))
            if code and code[0] not in (" ", "?", "!") and code[1] not in (" ", "?", "!"):
                found.append(relative)
        return found

    def committed_status(self, relative: str, working_status: str) -> str | None:
        """HEAD's lifecycle status for a spec file, or None when it is not committed."""
        if self.policy == "private-local" or self.repo_root is None or self.error is not None:
            return None
        git_path = self._git_path(relative)
        code = self.entries.get(git_path)
        if code is None:
            return working_status if self.label(relative) == "committed" else None
        if code in ("??", "!!"):
            return None
        return self.head_status.get(git_path)


def _read_state_policy(project_root: Path) -> str:
    config = Path(project_root) / "config.yaml"
    try:
        import yaml
        merged: dict[str, Any] = {}
        for document in yaml.safe_load_all(config.read_text(encoding="utf-8")):
            if isinstance(document, dict):
                merged.update(document)
    except Exception:  # a missing or broken config never breaks a read
        return "commit-backed"
    section = merged.get("nightshift_state")
    return "private-local" if isinstance(section, dict) and section.get("policy") == "private-local" else "commit-backed"


def _find_git_root(start: Path) -> Path | None:
    for candidate in [start, *start.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _frontmatter_status(text: str) -> str | None:
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    for line in parts[1].splitlines():
        if line.startswith("status:"):
            return line.split(":", 1)[1].strip().strip("'\"") or None
    return None


_MAX_HEAD_LOOKUPS = 200


def collect_persistence_snapshot(specs_dir: Path, *, timeout: float = 20.0) -> PersistenceSnapshot:
    """Build the project's persistence snapshot (see :class:`PersistenceSnapshot`)."""
    import subprocess

    specs_dir = Path(specs_dir).resolve()
    project_root = specs_dir.parent if specs_dir.name == "specs" else specs_dir
    if _read_state_policy(project_root) == "private-local":
        return PersistenceSnapshot(project_root, policy="private-local")
    repo_root = _find_git_root(project_root)
    if repo_root is None:
        return PersistenceSnapshot(project_root)
    snapshot = PersistenceSnapshot(project_root, repo_root=repo_root)
    prefix = snapshot._prefix
    specs_rel = specs_dir.relative_to(project_root).as_posix() if specs_dir != project_root else "."
    spec_glob = "*.md" if specs_rel == "." else f"{specs_rel}/*.md"
    pathspecs = [f":(glob){prefix}{spec_glob}", f":(glob){prefix}reports/*/artifacts/*"]
    try:
        completed = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo_root), "status", "--porcelain=v1", "-z",
             "--no-renames", "--ignored=matching", "-uall", "--", *pathspecs],
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return PersistenceSnapshot(project_root, repo_root=repo_root, error=f"git status failed: {type(exc).__name__}",
                                   processes=1)
    if completed.returncode != 0:
        return PersistenceSnapshot(project_root, repo_root=repo_root,
                                   error="git status failed: " + _decode(completed.stderr).strip()[:200], processes=1)
    entries: dict[str, str] = {}
    ignored_dirs: list[str] = []
    for item in _decode(completed.stdout).split("\0"):
        if len(item) < 4:
            continue
        code, path = item[:2], item[3:]
        if code == "!!" and path.endswith("/"):
            ignored_dirs.append(path)
        entries[path] = code
    processes = 1
    changed = [
        path for path, code in entries.items()
        if code not in ("??", "!!") and path.startswith(prefix) and path.endswith(".md")
        and "/artifacts/" not in path
    ][:_MAX_HEAD_LOOKUPS]
    head_status: dict[str, str | None] = {}
    if changed:
        processes = 2
        try:
            batch = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(repo_root), "cat-file", "--batch"],
                input="".join(f"HEAD:{path}\n" for path in changed).encode("utf-8"),
                capture_output=True, timeout=timeout, check=False,
            )
            data, position = batch.stdout, 0
            for path in changed:
                newline = data.find(b"\n", position)
                if newline < 0:
                    break
                header = _decode(data[position:newline]).split()
                position = newline + 1
                if len(header) == 3 and header[1] == "blob" and header[2].isdigit():
                    size = int(header[2])
                    head_status[path] = _frontmatter_status(_decode(data[position:position + size]))
                    position += size + 1
                else:
                    head_status[path] = None
        except (OSError, subprocess.SubprocessError, ValueError):
            head_status = {}
    snapshot.entries, snapshot.ignored_dirs = entries, tuple(ignored_dirs)
    snapshot.head_status, snapshot.processes = head_status, processes
    return snapshot


def persistence_stamp(specs_dir: Path) -> tuple:
    """Stat-only stamp of the Git state and policy the snapshot depends on (R6).

    The signature it feeds must never spawn a process, so this reads only the
    index, HEAD, the current branch ref, packed-refs and ``config.yaml``.
    """
    specs_dir = Path(specs_dir)
    project_root = specs_dir.parent if specs_dir.name == "specs" else specs_dir

    def stat(path: Path) -> tuple | None:
        try:
            info = path.stat()
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    stamps: list[tuple | None] = [stat(project_root / "config.yaml")]
    repo_root = _find_git_root(project_root)
    if repo_root is None:
        return tuple(stamps)
    git_dir = repo_root / ".git"
    common = git_dir
    try:
        if git_dir.is_file():
            pointer = git_dir.read_text(encoding="utf-8").strip()
            if pointer.startswith("gitdir:"):
                git_dir = (repo_root / pointer.split(":", 1)[1].strip()).resolve()
                common_file = git_dir / "commondir"
                common = (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve() \
                    if common_file.is_file() else git_dir
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return tuple(stamps)
    stamps += [stat(git_dir / "index"), stat(git_dir / "HEAD"), stat(common / "packed-refs")]
    if head_text.startswith("ref:"):
        stamps.append(stat(common / head_text.split(":", 1)[1].strip()))
    return tuple(stamps)


def project_config_path(specs_dir: Path) -> Path:
    """The project's ``config.yaml`` beside its specs directory (the board reads the same file)."""
    specs_dir = Path(specs_dir)
    return (specs_dir.parent if specs_dir.name == "specs" else specs_dir) / "config.yaml"


def explanation_layout(specs_dir: Path) -> tuple[Path, str]:
    """``(reports_root, specs_prefix)`` for a specs directory: where its artifacts live and the
    project-relative prefix of its spec files. Shared by the board and the CLI."""
    specs_dir = Path(specs_dir)
    reports_root = reports_root_for_spec_path(specs_dir / "placeholder.md")
    try:
        relative = specs_dir.resolve().relative_to(reports_root.parent).as_posix()
    except ValueError:
        relative = "."
    return reports_root, "" if relative == "." else relative + "/"


HEARTBEAT_MAX_BYTES = 8192
_HEARTBEAT_STATES = frozenset({"worker-started", "worker-done", "worker-blocked", "parent-seeded"})
_HEARTBEAT_TIMESTAMP_KEYS = frozenset({"time", "timestamp_utc", "timestamp"})
_HEARTBEAT_REASONS = {
    "heartbeat_absent": "no heartbeat file exists for this spec",
    "heartbeat_unreadable": "the heartbeat file is not a readable regular file",
    "heartbeat_oversized": f"the heartbeat file is larger than {HEARTBEAT_MAX_BYTES} bytes",
    "heartbeat_unparsable": "the heartbeat file does not parse as a heartbeat",
    "heartbeat_no_timestamp": "the heartbeat file declares no timestamp",
}


class _HeartbeatProblem(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _heartbeat_unknown(spec_id: str, code: str) -> dict[str, Any]:
    reason = _HEARTBEAT_REASONS[code]
    return {"result": "unknown", "text": f"unknown ({reason})", "diagnostic": lifecycle._diagnostic(
        code, f"heartbeat liveness is unknown: {reason}",
        [{"kind": "file", "path": f"reports/_wip/orchestrator-progress-{spec_id}.md"}])}


def _read_heartbeat_bytes(reports_root: Path, name: str) -> bytes:
    """One bounded read of ``<reports root>/_wip/<name>``; nothing below the reports root is followed."""
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | cloexec
    try:
        root = os.open(reports_root, directory)
    except (FileNotFoundError, NotADirectoryError):
        raise _HeartbeatProblem("heartbeat_absent") from None
    except OSError:
        raise _HeartbeatProblem("heartbeat_unreadable") from None
    fd = wip = None
    try:
        try:
            wip = os.open("_wip", directory | getattr(os, "O_NOFOLLOW", 0), dir_fd=root)
            info = os.stat(name, dir_fd=wip, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            raise _HeartbeatProblem("heartbeat_absent") from None
        except OSError:
            raise _HeartbeatProblem("heartbeat_unreadable") from None
        if not stat.S_ISREG(info.st_mode):
            raise _HeartbeatProblem("heartbeat_unreadable")
        if info.st_size > HEARTBEAT_MAX_BYTES:
            raise _HeartbeatProblem("heartbeat_oversized")
        try:
            fd = os.open(name, os.O_RDONLY | cloexec | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0), dir_fd=wip)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _HeartbeatProblem("heartbeat_unreadable")
            data = b""
            while len(data) <= HEARTBEAT_MAX_BYTES:  # bounded even if the file grows after the stat
                chunk = os.read(fd, HEARTBEAT_MAX_BYTES + 1 - len(data))
                if not chunk:
                    break
                data += chunk
        except OSError:
            raise _HeartbeatProblem("heartbeat_unreadable") from None
        if len(data) > HEARTBEAT_MAX_BYTES:
            raise _HeartbeatProblem("heartbeat_oversized")
        return data
    finally:
        for descriptor in (fd, wip, root):
            if descriptor is not None:
                os.close(descriptor)


def read_heartbeat_evidence(reports_root: Path, spec_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """SPEC-366: what an in-progress spec's own heartbeat file says, as the classifier's result.

    Reads at most one file, ``<reports root>/_wip/orchestrator-progress-<spec id>.md`` (the name
    ``scope_guard`` defines), and hands the declared ``heartbeat_state``, ``phase``,
    ``expected_duration_min`` and an age computed from its declared timestamp to the existing
    ``liveness_classifier.classify_heartbeat``. File mtime, commits and branch movement are never
    inputs. Returns ``{"result", "text", "diagnostic"}``; ``text`` is built only from the
    classifier result, the declared state (a closed set) and the age, with narrowly bounded
    approval-wait command text. Other free text (phase, blockers, evidence) never reaches an export. Anything unusable is ``unknown``
    with a typed diagnostic.
    """
    spec_id = str(spec_id)
    if not spec_id or spec_id.startswith(".") or "/" in spec_id or "\\" in spec_id or "\x00" in spec_id:
        return _heartbeat_unknown(spec_id, "heartbeat_absent")
    try:
        data = _read_heartbeat_bytes(Path(reports_root), f"orchestrator-progress-{spec_id}.md")
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            raise _HeartbeatProblem("heartbeat_unparsable") from None
        fields: dict[str, str] = {}
        stamp = None
        for index, line in enumerate(lines):
            key, separator, value = line.partition(":")
            key, value = key.strip(), value.strip().strip("'\"")
            if index == 0 and (not separator or key != "heartbeat_state"):
                raise _HeartbeatProblem("heartbeat_unparsable")
            if separator:
                fields.setdefault(key, value)
                if key in _HEARTBEAT_TIMESTAMP_KEYS and stamp is None:
                    stamp = value
        state = fields.get("heartbeat_state")
        if state not in _HEARTBEAT_STATES:
            raise _HeartbeatProblem("heartbeat_unparsable")
        if stamp is None:
            raise _HeartbeatProblem("heartbeat_no_timestamp")
        declared = lifecycle._parse_declared_time(stamp)
        if declared is None:
            raise _HeartbeatProblem("heartbeat_unparsable")
    except _HeartbeatProblem as problem:
        return _heartbeat_unknown(spec_id, problem.code)
    import liveness_classifier  # shared heartbeat-only classifier (SPEC-225 / SPEC-231)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    age = max(0.0, (current - declared).total_seconds() / 60)  # a timestamp ahead of the clock is age 0
    entry: dict[str, Any] = {"heartbeat_state": state, "age_min": age}
    if fields.get("phase"):
        entry["phase"] = fields["phase"]
    try:
        expected = float(fields["expected_duration_min"])
        if expected >= 0 and expected != float("inf"):
            entry["expected_duration_min"] = expected
    except (KeyError, ValueError):
        pass
    if fields.get("waiting_on") == "owner_approval":
        entry["waiting_on"] = "owner_approval"
    result = str(liveness_classifier.classify_heartbeat(entry))
    if result == "waiting_on_approval":
        command = liveness_classifier.sanitize_waiting_command(fields.get("waiting_command"))
        wait_age = liveness_classifier.waiting_age_min(fields.get("waiting_since"), now=current)
        duration = "wait age unknown" if wait_age is None else f"waiting {int(wait_age)} min"
        return {"result": result, "diagnostic": None, "waiting_on": "owner_approval",
                "waiting_command": command, "waiting_age_min": wait_age,
                "text": f"{result} ({state}, {duration}; command: {command or 'not declared'})"}
    return {"result": result, "diagnostic": None,
            "text": f"{result} ({state}, {int(age)} min since its declared timestamp)"}


_UNRESOLVED = object()


def compose_run_state_explanation(
    item: Mapping[str, Any],
    *,
    file_frontmatter: Mapping[str, Any],
    rationale_parsed: tuple[str, Any],
    mtime: float,
    path: Path,
    durable_state: Mapping[str, Any] | None,
    admission: Any,
    hold: Mapping[str, Any] | None,
    admission_specs: Mapping[str, Mapping[str, Any]] | None,
    dependency_errors: Mapping[str, str] | None,
    parallel_decision: Mapping[str, Any] | None,
    qualified: Mapping[str, Any] | None,
    snapshot: PersistenceSnapshot,
    reports_root: Path,
    specs_prefix: str = "",
    rationale: Any = _UNRESOLVED,
    now: Any = None,
    heartbeat_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """SPEC-359 R1: the ONE per-spec composition the board and the CLI both call.

    ``item`` carries the effective status and is what admission was derived
    from; ``file_frontmatter`` is the file's own frontmatter (the rationale
    section binds to *its* status). Everything else is a result some producer
    already computed for the same snapshot. ``rationale`` may be supplied by a
    caller that memoizes its resolution; otherwise it is resolved here.
    Read-only: no write, staging, status change or Git process (the snapshot
    was collected once by the caller). ``heartbeat_evidence`` (SPEC-366, from
    ``read_heartbeat_evidence``) is quoted for an in-progress spec only.
    """
    import status_store

    spec_id = str(item.get("id") or "")
    file_status = str(file_frontmatter.get("status", "draft"))
    view = status_store.effective_status_view(file_status, dict(durable_state) if durable_state else None,
                                              mtime, path)
    view["effective"] = str(item.get("status", view["effective"]))
    if snapshot.policy == "private-local" and view["source"] == "frontmatter":
        view["source"] = "private_local"
    if rationale is _UNRESOLVED:
        rationale = resolve_state_rationale(file_frontmatter, rationale_parsed, reports_root)
    record = rationale.get("record") if rationale else None
    if record and not lifecycle.is_safe_relative_posix_path(record):
        record = None
    spec_rel = f"{specs_prefix}{Path(path).name}"
    record_rel = f"reports/{spec_id}/{record}" if record else None
    index_rel = f"reports/{spec_id}/{ARTIFACTS_SUBDIR}/{INDEX_FILENAME}" if record else None
    persistence = {
        "spec": snapshot.label(spec_rel),
        "record": snapshot.label(record_rel) if record_rel else "not_applicable",
        "index": snapshot.label(index_rel) if index_rel else "not_applicable",
    }
    view["committed"] = snapshot.committed_status(spec_rel, file_status)
    in_progress = item.get("status") == "in_progress"
    run_evidence: dict[str, Any] = {"checkpoint": dict(durable_state)} if durable_state and in_progress else {}
    if heartbeat_evidence is not None and in_progress:
        run_evidence["heartbeat"] = heartbeat_evidence["text"]
    explanation = lifecycle.run_state_explanation(
        item, admission=admission, specs=admission_specs, dependency_errors=dependency_errors,
        authorization_hold=hold, parallel_decision=parallel_decision, qualified=qualified,
        lifecycle_view=view, rationale=rationale, persistence=persistence,
        persistence_notes={"partially_staged": snapshot.partially_staged(
            [rel for rel in (spec_rel, record_rel, index_rel) if rel])},
        run_evidence=run_evidence or None,
        legacy_run_state=item.get("run_state"), now=now,
    )
    diagnostic = (heartbeat_evidence or {}).get("diagnostic") if in_progress else None
    if diagnostic:
        explanation["diagnostics"] = ([dict(diagnostic)] + explanation["diagnostics"])[: lifecycle._LIST_BOUND * 2]
        if not (durable_state and durable_state.get("status")):
            for context in explanation["gates"]:  # only unknown evidence: the gate must not read as a pass
                if context.get("code") == "execution_context":
                    context["result"] = "unknown"
    return explanation


def _ac_evidence_items(text: str) -> dict[str, str]:
    block = re.search(r'^## Acceptance Criteria\s*$([\s\S]*?)(?=^## |\Z)', text, re.M)
    if block is None:
        raise ArtifactError('acceptance criteria missing')
    items = re.findall(r'^- \[[ x]\]\s*(AC\d+\b[^\n]*)', block.group(1), re.M)
    result = {}
    for item in items:
        identity = re.match(r'AC\d+', item).group(0)
        if identity in result:
            raise ArtifactError('ambiguous acceptance criterion identity')
        result[identity] = item
    return result


def amend_ac_evidence(spec_path: Path, request: Mapping[str, Any]) -> dict[str, Any]:
    """Record one explicitly approved locator-only amendment through existing indexed artifacts."""
    import hashlib
    import subprocess
    import yaml
    from datetime import date
    import validate_specs
    from spec_frontmatter import parse_spec_file

    spec_path = Path(spec_path).resolve()
    if not isinstance(request, Mapping):
        raise ArtifactError('amendment request must be a mapping')
    approval = request.get('approval')
    if (not isinstance(approval, Mapping) or approval.get('kind') != 'explicit-user'
            or not re.fullmatch(r'human:\s*\S[^\n|]*', str(approval.get('actor', '')))
            or not all(isinstance(approval.get(key), str) and approval[key].strip()
                       and not any(c in approval[key] for c in '\n\r|') for key in ('reason', 'evidence'))):
        raise ArtifactError('genuine explicit user approval, actor, reason and provenance required')
    try:
        stamp = approval['date']
        if not isinstance(stamp, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', stamp):
            raise ValueError()
        date.fromisoformat(stamp)
        baseline = validate_specs.ready_ac_baseline(spec_path)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        raise ArtifactError('actual ready baseline and approval date required') from exc
    if (request.get('ready_revision') != baseline['revision']
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', baseline['revision'])):
        raise ArtifactError('pinned ready baseline does not match actual ready object')
    parsed = parse_spec_file(spec_path)
    spec_id = parsed.frontmatter.get('id')
    baseline_fm = yaml.safe_load(re.match(r'\A---\r?\n(.*?)\r?\n---', baseline['text'], re.S).group(1))
    if not isinstance(spec_id, str) or not spec_id or request.get('spec_id') != spec_id or baseline_fm.get('id') != spec_id:
        raise ArtifactError('spec/ready baseline identity mismatch')
    current = spec_path.read_bytes()
    digest = hashlib.sha256(json.dumps(dict(request), sort_keys=True).encode()).hexdigest()
    reports = reports_root_for_spec_path(spec_path)
    state, entries, detail = _read_index_strict(reports, spec_id)
    if state not in ('ok', 'absent'):
        raise ArtifactError(detail)
    if _symlinked_index_component(reports, spec_id):
        raise ArtifactError('artifact index path is unsafe')
    for entry in entries:
        if entry.get('type') != 'decision':
            continue
        try:
            artifact = json.loads(read_indexed_artifact(reports, spec_id, entry['path'])['content'])
        except (ValueError, ArtifactReadError) as exc:
            raise ArtifactError('indexed authoring history unavailable') from exc
        amendment = artifact.get('amendment', {})
        if isinstance(amendment, dict) and amendment.get('request_sha256') == digest:
            if amendment.get('request') != dict(request) or amendment.get('ready_revision') != baseline['revision']:
                raise ArtifactError('applied amendment provenance mismatch')
            if hashlib.sha256(current).hexdigest() != amendment.get('source_after_sha256'):
                raise ArtifactError('source drift after applied amendment')
            return {'entry': entry, 'replayed': True, 'request_sha256': digest}
    if hashlib.sha256(current).hexdigest() != request.get('source_sha256'):
        raise ArtifactError('source drift before amendment')
    ac_id = request.get('ac_id')
    old, new = request.get('old_text'), request.get('new_text')
    before = _ac_evidence_items(current.decode())
    ready = _ac_evidence_items(baseline['text'])
    if (ac_id not in ready or before.get(ac_id) != old or not isinstance(new, str)
            or not re.match(r'^' + re.escape(str(ac_id)) + r'\b', new)
            or any(c in str(old) + new + ready[ac_id] for c in '\n\r|')):
        raise ArtifactError('AC identity or exact old/new wording mismatch')
    offset = request.get('annotation_offset')
    prior, annotation = request.get('old_annotation'), request.get('new_annotation')
    pattern = r' ?\(evidence: ([^()\n\r]+)\)'
    if (type(offset) is not int or not 0 <= offset <= len(old) or not isinstance(prior, str)
            or (prior and not re.fullmatch(pattern, prior)) or not isinstance(annotation, str)
            or not re.fullmatch(pattern, annotation) or old[offset:offset + len(prior)] != prior
            or new != old[:offset] + annotation + old[offset + len(prior):] or new == old):
        raise ArtifactError('not locator-only; substantive changes require existing independent AC-review authority')
    locator = re.fullmatch(pattern, annotation).group(1)
    relative = Path(locator)
    project = spec_path.parent.parent if spec_path.parent.name == 'specs' else spec_path.parent
    target = project / relative
    if (relative.is_absolute() or '..' in relative.parts or not target.is_file()
            or any(parent.is_symlink() for parent in (target, *target.parents))):
        raise ArtifactError('exact evidence locator must name an existing safe project-relative file')
    if ready[ac_id] != old and validate_specs.validate_ac_amendments(current.decode(), spec_path):
        raise ArtifactError('prior substantive amendment must satisfy the existing approval contract first')
    updated = re.sub(r'(?m)^(- \[[ x]\]\s*)' + re.escape(old) + r'$', lambda match: match.group(1) + new,
                     current.decode(), count=1)
    row = (f"| {stamp} | {ac_id} | {ready[ac_id]} → {new} | runtime-captured | {approval['reason']} | "
           f"{approval['actor']} (explicit user approval: {approval['evidence']}) |\n")
    table = re.search(r'^## AC Amendments\s*$([\s\S]*?)(?=^## |\Z)', updated, re.M)
    if table:
        insertion = table.end()
        while insertion > table.start() and updated[insertion - 1] in '\r\n':
            insertion -= 1
        updated = updated[:insertion] + '\n' + row + updated[insertion:]
    else:
        updated += ('\n## AC Amendments\n\n| Date | AC | Change (old → new) | Kind | Justification | Reviewer |\n'
                    '| --- | --- | --- | --- | --- | --- |\n' + row)
    if validate_specs.validate_ac_amendments(updated, spec_path) or validate_specs.validate_ac_amendment_unapplied(updated):
        raise ArtifactError('result rejected by existing amendment rules')
    index = index_path(reports, spec_id)
    index_before = index.read_bytes() if index.exists() else None
    # All refusal checks precede artifact/spec writes; recheck the immutable baseline and current bytes.
    if (validate_specs.ready_ac_baseline(spec_path) != baseline or spec_path.read_bytes() != current
            or (index.read_bytes() if index.exists() else None) != index_before):
        raise ArtifactError('concurrent baseline/source/index drift')
    decision = lifecycle.decision_record(trigger='ac_evidence_amendment', current_state=parsed.frontmatter.get('status'),
        candidates=[parsed.frontmatter.get('status')], reason=approval['reason'], findings=[],
        resolution='runtime-captured', rationale='Only exact approved evidence annotation bytes change.', authority=approval['actor'])
    entry = write_artifact(reports, spec_id, type='decision', actor=approval['actor'],
        summary=f'{ac_id} exact evidence locator amendment', content={'decision': decision, 'amendment': {
            'request_sha256': digest, 'request': dict(request), 'ready_revision': baseline['revision'],
            'ready_text': ready[ac_id], 'old_text': old, 'new_text': new,
            'source_before_sha256': hashlib.sha256(current).hexdigest(),
            'source_after_sha256': hashlib.sha256(updated.encode()).hexdigest()}})
    if spec_path.read_bytes() != current:
        # Preserve the concurrent source edit and roll back only this newly created artifact/index append.
        (reports / spec_id / entry['path']).unlink()
        if index_before is None:
            index.unlink()
        else:
            index.write_bytes(index_before)
        raise ArtifactError('concurrent source drift; amendment artifact rolled back')
    spec_path.write_text(updated)
    return {'entry': entry, 'replayed': False, 'request_sha256': digest}


def _attestation_approval_fields(approval: Mapping[str, Any]) -> dict[str, str]:
    """The existing AC-amendment explicit-user shape; caller authority is a premise."""
    from datetime import date
    if (not isinstance(approval, Mapping)
            or set(approval) != {'kind', 'actor', 'date', 'reason', 'evidence'}
            or approval.get('kind') != 'explicit-user'
            or not isinstance(approval.get('actor'), str)
            or not re.fullmatch(r'human:\s*\S[^\n\r|]*', str(approval.get('actor', '')))
            or any(not isinstance(approval.get(key), str) or not approval[key].strip()
                   or any(c in approval[key] for c in '\n\r|') for key in ('reason', 'evidence'))):
        raise ArtifactError('attestation_approval_mismatch: explicit user approval and provenance required')
    try:
        stamp = approval['date']
        if not isinstance(stamp, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', stamp):
            raise ValueError()
        date.fromisoformat(stamp)
    except (KeyError, ValueError) as error:
        raise ArtifactError('attestation_approval_mismatch: valid explicit approval date required') from error
    return dict(approval)


def find_attested_evidence_approval(reports_root: Path, spec_id: str, declaration_sha256: str) -> dict[str, Any]:
    """Read the newest indexed approval for these exact bytes, never a filename waiver.

    The trusted caller selects the parent-owned reports root. This validates the
    stored declaration, not the real-world identity of a person or process.
    Malformed newer approval records cannot fall back to older approval.
    """
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate approval key')
            result[key] = value
        return result

    state, entries, _ = _read_index_strict(reports_root, spec_id)
    if state != 'ok':
        raise ArtifactError('attestation_approval_mismatch: approval index unavailable')
    for entry in reversed(entries):
        if entry.get('type') != 'decision':
            continue
        marked = (str(entry.get('summary', '')).startswith('attested-evidence approval')
                  or str(entry.get('path', '')).split('/')[-1].startswith('attested-evidence-approval-'))
        try:
            payload = json.loads(read_indexed_artifact(reports_root, spec_id, entry.get('path'))['content'],
                                 object_pairs_hook=unique_object)
        except (ArtifactReadError, ValueError) as error:
            if marked:
                raise ArtifactError('attestation_approval_mismatch: indexed approval unreadable') from error
            continue
        if not isinstance(payload, dict) or 'attested_evidence_approval' not in payload:
            if marked:
                raise ArtifactError('attestation_approval_mismatch: indexed approval malformed')
            continue
        record = payload['attested_evidence_approval']
        base_fields = {'schema_version', 'spec_id', 'declaration_sha256', 'approval', 'unreachable_sources'}
        if (not isinstance(record, dict) or set(record) not in (base_fields, base_fields | {'capture_sha256'})
                or type(record.get('schema_version')) is not int or record['schema_version'] != 1
                or record.get('spec_id') != spec_id
                or not isinstance(record.get('declaration_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', record['declaration_sha256'])
                or not isinstance(record.get('unreachable_sources'), list)
                or any(not isinstance(s, str) or not s for s in record['unreachable_sources'])
                or record['unreachable_sources'] != sorted(set(record['unreachable_sources']))):
            raise ArtifactError('attestation_approval_mismatch: indexed approval malformed')
        captures = record.get('capture_sha256', {})
        if (not isinstance(captures, dict) or any(not isinstance(path, str)
                or not lifecycle.is_safe_relative_posix_path(path) or not isinstance(digest, str)
                or not re.fullmatch(r'[0-9a-f]{64}', digest) for path, digest in captures.items())):
            raise ArtifactError('attestation_approval_mismatch: malformed capture approval')
        approval = _attestation_approval_fields(record['approval'])
        if (payload.get('kind') != 'spec_artifact' or type(payload.get('schema_version')) is not int
                or payload['schema_version'] != 1 or payload.get('type') != 'decision'
                or payload.get('spec_id') != spec_id or payload.get('actor') != approval['actor']
                or entry.get('actor') != approval['actor']):
            raise ArtifactError('attestation_approval_mismatch: approval owner mismatch')
        if record['declaration_sha256'] == declaration_sha256:
            return {**record, 'capture_sha256': captures, 'artifact': entry['path']}
    raise ArtifactError('attestation_approval_mismatch: no approval for exact declaration')


def record_attested_evidence_approval(spec_path: Path, *, declaration_sha256: str,
                                     approval: Mapping[str, Any], unreachable_sources=(),
                                     declaration: list[dict[str, str]] | None = None,
                                     capture_sha256: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Append a genuine parent-supplied approval to the existing decision index.

    The explicit expected digest prevents approving bytes changed since review.
    This records no lifecycle transition, capture result or accepted verdict.
    """
    from spec_frontmatter import parse_spec_file, normalize_attested_evidence, attested_evidence_sha256
    checked = _attestation_approval_fields(approval)
    parsed = parse_spec_file(Path(spec_path))
    spec_id = parsed.frontmatter.get('id')
    if not isinstance(spec_id, str) or not spec_id:
        raise ArtifactError('attestation_approval_mismatch: spec identity required')
    prospective = dict(parsed.frontmatter)
    if declaration is not None:
        prospective['attested_evidence'] = declaration
    rows = normalize_attested_evidence(prospective, parsed.body)
    if (not rows and declaration is None) or attested_evidence_sha256(rows) != declaration_sha256:
        raise ArtifactError('attestation_approval_mismatch: declaration changed since approval')
    if not isinstance(unreachable_sources, (list, tuple)):
        raise ArtifactError('attestation_approval_mismatch: explicit unreachable source list required')
    unknown = list(unreachable_sources)
    if (any(not isinstance(source, str) or not source for source in unknown)
            or len(set(unknown)) != len(unknown) or not set(unknown) <= {row['source'] for row in rows}):
        raise ArtifactError('attestation_approval_mismatch: unknown unreachable source acknowledgement')
    captures = {} if capture_sha256 is None else capture_sha256
    if (not isinstance(captures, Mapping) or not set(captures) <= {row['artifact'] for row in rows}
            or any(not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                   for digest in captures.values())):
        raise ArtifactError('attestation_approval_mismatch: capture approval must bind declared artifacts')
    if captures:
        from verification_report import _contained_retained_path
        import hashlib
        kit_root = Path(spec_path).resolve().parent.parent if Path(spec_path).parent.name == 'specs' else Path(spec_path).resolve().parent
        project_root = kit_root.parent if kit_root.name in ('.nightshift', 'canonical') else kit_root
        for relative, expected in captures.items():
            contained = _contained_retained_path(project_root, relative)
            try:
                if contained is None or not contained[1].is_file():
                    raise OSError('capture unavailable')
                observed = hashlib.sha256(contained[1].read_bytes()).hexdigest()
            except OSError as error:
                raise ArtifactError('attestation_approval_mismatch: capture unavailable') from error
            if observed != expected:
                raise ArtifactError('attestation_approval_mismatch: capture changed since approval')
    reports = reports_root_for_spec_path(Path(spec_path))
    state, _, _ = _read_index_strict(reports, spec_id)
    if state not in {'ok', 'absent'}:
        raise ArtifactError('attestation_approval_mismatch: approval index unavailable')
    record = {'schema_version': 1, 'spec_id': spec_id, 'declaration_sha256': declaration_sha256,
              'approval': checked, 'unreachable_sources': sorted(unknown), 'capture_sha256': dict(captures)}
    try:
        prior = find_attested_evidence_approval(reports, spec_id, declaration_sha256)
    except ArtifactError:
        prior = None  # a new explicit approval may supersede a bad artifact; never rewrite it
    if prior is not None and {key: prior[key] for key in record} == record:
        return {'artifact': prior['artifact'], 'declaration_sha256': declaration_sha256, 'replayed': True}
    entry = write_artifact(reports, spec_id, type='decision', actor=checked['actor'],
        summary='attested-evidence approval', content={'attested_evidence_approval': record},
        filename='attested-evidence-approval-'+declaration_sha256)
    return {'artifact': entry['path'], 'declaration_sha256': declaration_sha256, 'replayed': False}


def read_attested_capture_history(reports_root: Path, spec_id: str) -> list[dict[str, Any]]:
    """Read exact retained generations for negative containment checks only.

    Uses the existing indexed, no-follow regular-file reader with a separate
    bounded internal envelope size; the board's one-MiB preview stays unchanged.
    Returned bodies are transient bytes, never approvals or verifier evidence.
    """
    import hashlib
    from verification_report import _unique_json_object, is_verifier_report_path
    from spec_frontmatter import _attested_relative_path
    if not isinstance(spec_id, str) or spec_id in ('', '.', '..') or any(c in spec_id for c in '/\\\0'):
        raise ArtifactError('attestation_declaration_invalid: unsafe capture history owner')
    state, entries, _ = _read_index_strict(reports_root, spec_id)
    if state == 'absent':
        return []
    if state != 'ok':
        raise ArtifactError('attestation_declaration_invalid: capture history index unavailable')
    history = []
    for entry in entries:
        marked = (str(entry.get('summary', '')).startswith('attested-evidence capture generation')
                  or str(entry.get('path', '')).split('/')[-1].startswith('attested-capture-'))
        if not marked:
            continue
        key = entry.get('path')
        try:
            if (not isinstance(key, str) or not key.startswith('artifacts/')
                    or not lifecycle.is_safe_relative_posix_path(key)):
                raise ValueError('unsafe history key')
            fd = _open_regular_file(reports_root, spec_id, key[len('artifacts/'):].split('/'))
            with os.fdopen(fd, 'rb') as stream:
                raw = stream.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError('oversized history envelope')
            payload = json.loads(raw, object_pairs_hook=_unique_json_object)
            actor = entry.get('actor')
            if (not isinstance(payload, dict) or payload.get('kind') != 'spec_artifact'
                    or type(payload.get('schema_version')) is not int or payload['schema_version'] != 1
                    or payload.get('type') != 'validation-evidence' or entry.get('type') != 'validation-evidence'
                    or payload.get('spec_id') != spec_id or not isinstance(actor, str)
                    or not re.fullmatch(r'parent:\S[^\r\n|]*', actor) or payload.get('actor') != actor):
                raise ValueError('history provenance mismatch')
            record = payload.get('attested_capture_history')
            if (not isinstance(record, dict) or set(record) != {'schema_version', 'artifact', 'sha256', 'bytes_base64'}
                    or type(record.get('schema_version')) is not int or record['schema_version'] != 1
                    or not isinstance(record.get('artifact'), str)
                    or not _attested_relative_path(record['artifact']) or ':' in record['artifact']
                    or is_verifier_report_path(record['artifact'])
                    or not isinstance(record.get('sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', record['sha256'])
                    or not isinstance(record.get('bytes_base64'), str)):
                raise ValueError('malformed capture generation')
            body = base64.b64decode(record['bytes_base64'], validate=True)
            if len(body) > 1024 * 1024 or hashlib.sha256(body).hexdigest() != record['sha256']:
                raise ValueError('capture generation identity mismatch')
        except (OSError, ValueError, ArtifactReadError, RecursionError) as error:
            raise ArtifactError('attestation_declaration_invalid: retained capture generation unavailable') from error
        history.append({'artifact': record['artifact'], 'sha256': record['sha256'],
                        'byte_count': len(body), 'record': key, 'body': body,
                        'envelope_sha256': hashlib.sha256(raw).hexdigest(),
                        'envelope_byte_count': len(raw), 'envelope': raw})
    return history


def publish_attested_capture(project_root: Path, reports_root: Path, spec_id: str, *,
                             artifact: str, body: bytes, actor: str) -> dict[str, Any]:
    """Retain generations in the existing index before replacing a current capture.

    This is the existing single parent writer, not a concurrent publication
    service. History keeps exact bytes, including a pre-existing current file.
    A retained generation is evidence of capture custody, never owner approval.
    """
    import hashlib
    import secrets
    from verification_report import is_verifier_report_path
    if (not lifecycle.is_safe_relative_posix_path(artifact) or is_verifier_report_path(artifact)
            or not isinstance(body, bytes) or len(body) > 1024 * 1024
            or not isinstance(actor, str) or not re.fullmatch(r'parent:\S[^\r\n|]*', actor)):
        raise ArtifactError('attestation_declaration_invalid: invalid capture publication')
    state, _, _ = _read_index_strict(reports_root, spec_id)
    if state not in {'ok', 'absent'}:
        raise ArtifactError('attestation_declaration_invalid: capture history index unavailable')
    directory_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    directory = os.open(project_root, directory_flags)
    temporary = None
    try:
        members = artifact.split('/')
        for member in members[:-1]:
            try:
                os.mkdir(member, dir_fd=directory)
            except FileExistsError:
                pass
            child = os.open(member, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child

        def read_current():
            try:
                fd = os.open(members[-1], os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                    | getattr(os, 'O_NONBLOCK', 0), dir_fd=directory)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ArtifactError('attestation_declaration_invalid: capture must be a regular singly linked file')
                previous = stream.read(1024 * 1024 + 1)
            if len(previous) > 1024 * 1024:
                raise ArtifactError('attestation_declaration_invalid: existing capture exceeds size bound')
            return previous

        previous = read_current()
        retained = []
        for raw in ([previous] if previous is not None and previous != body else []) + [body]:
            digest = hashlib.sha256(raw).hexdigest()
            entry = write_artifact(reports_root, spec_id, type='validation-evidence', actor=actor,
                summary='attested-evidence capture generation',
                content={'attested_capture_history': {'schema_version': 1, 'artifact': artifact,
                    'sha256': digest, 'bytes_base64': base64.b64encode(raw).decode('ascii')}},
                filename='attested-capture-'+digest)
            retained.append(entry['path'])
        # Failed publication leaves retained generations available for diagnosis.
        # It never discards the original file or silently overwrites a new writer.
        if read_current() != previous:
            raise ArtifactError('attestation_drift: current capture changed during retention')
        temporary = '.attested-capture-' + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, members[-1], src_dir_fd=directory, dst_dir_fd=directory)
        temporary = None
        return {'artifact': artifact, 'sha256': hashlib.sha256(body).hexdigest(), 'history': retained}
    finally:
        if temporary is not None:
            os.unlink(temporary, dir_fd=directory)
        os.close(directory)


def approve_attested_evidence_request(spec_path: Path, request: Mapping[str, Any]) -> dict[str, Any]:
    """Record the exact reviewed request through the existing approval writer.

    A prospective declaration is explicit, including an empty removal list. The
    caller must supply the reviewed digest; this entrypoint never approves a
    newly computed digest on the user's behalf.
    """
    required = {'declaration_sha256', 'approval'}
    optional = {'declaration', 'capture_sha256', 'unreachable_sources'}
    if (not isinstance(request, Mapping) or not required <= set(request)
            or set(request) - required - optional
            or ('declaration' in request and not isinstance(request['declaration'], list))):
        raise ArtifactError('attestation_approval_mismatch: malformed approval request')
    return record_attested_evidence_approval(Path(spec_path), **dict(request))


def _read_attested_approval_request(path: Path) -> dict[str, Any]:
    """Bounded regular-file JSON input; duplicate keys are never approvals."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ArtifactError('attestation_approval_mismatch: duplicate request key')
            result[key] = value
        return result

    def constant(value):
        raise ArtifactError('attestation_approval_mismatch: non-JSON request value')

    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ArtifactError('attestation_approval_mismatch: request must be a regular file')
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ArtifactError('attestation_approval_mismatch: request exceeds size bound')
    request = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(request, dict):
        raise ArtifactError('attestation_approval_mismatch: request must be an object')
    return request


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser(
        "record-transition",
        help=(
            "Write the status-transition artifact for a transition already "
            "applied to a spec's frontmatter by other means (e.g. SKILL.md "
            "Step 2/6's commit-backed Edit + git commit)."
        ),
    )
    record.add_argument("spec_file", type=Path)
    record.add_argument("--from", dest="from_status", required=True)
    record.add_argument("--to", dest="to_status", required=True)
    record.add_argument("--run-id", required=True)
    record.add_argument("--actor", default="coordinator")
    record.add_argument("--reason")
    record.add_argument("--evidence", action="append", default=[])
    record.add_argument(
        "--reconsider-when",
        help=(
            "SPEC-357 R1: required (non-empty) when --to is draft/planned/blocked -- "
            "the concrete completion condition, decision, date, or review trigger."
        ),
    )
    record.add_argument(
        "--state-evidence", action="append", default=[], dest="state_evidence",
        metavar="JSON",
        help='One typed evidence locator as JSON, e.g. \'{"kind": "file", "path": "..."}\'.',
    )
    record.add_argument("--provenance", default="authored", choices=("authored", "reconstructed"))

    author = sub.add_parser(
        "author-decision",
        help=(
            "SPEC-357 R3: record the state-rationale decision for a freshly "
            "authored spec (or a reason-only revision), reusing the existing "
            "`decision` artifact type rather than a synthetic transition."
        ),
    )
    author.add_argument("spec_file", type=Path)
    author.add_argument("--status", required=True)
    author.add_argument("--reason", required=True)
    author.add_argument("--actor", default="coordinator")
    author.add_argument("--reconsider-when")
    author.add_argument("--state-evidence", action="append", default=[], dest="state_evidence")
    author.add_argument("--provenance", default="authored", choices=("authored", "reconstructed"))
    author.add_argument("--finding", action="append", default=[])
    untracked = sub.add_parser(
        "untracked-refs",
        help="BUG-NS-KIT-127 R3: list referenced files not tracked or staged; exit 1 when any is outside the done commit.",
    )
    untracked.add_argument("spec_file", type=Path)
    amendment = sub.add_parser('amend-ac-evidence', help='Record an exact explicitly approved AC locator amendment')
    amendment.add_argument('spec_file', type=Path)
    amendment.add_argument('--request', type=Path, required=True)
    attestation = sub.add_parser('approve-attested-evidence',
        help='Index an explicit user approval bound to reviewed declaration and capture hashes')
    attestation.add_argument('spec_file', type=Path)
    attestation.add_argument('--request', type=Path, required=True)
    return parser


def _parse_state_evidence(raw_entries: list[str]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for raw in raw_entries:
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ArtifactError(f"--state-evidence is not valid JSON: {raw!r}") from exc
        if not isinstance(entry, dict):
            raise ArtifactError(f"--state-evidence must decode to a JSON object: {raw!r}")
        parsed.append(entry)
    return parsed


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)

    from spec_frontmatter import parse_spec_file

    if ns.command == 'approve-attested-evidence':
        try:
            result = approve_attested_evidence_request(ns.spec_file,
                _read_attested_approval_request(ns.request))
        except (ArtifactError, ValueError, OSError) as exc:
            print(json.dumps({'ok': False, 'error': str(exc)}))
            return 1
        print(json.dumps({'ok': True, **result}, indent=2))
        return 0

    if ns.command == 'amend-ac-evidence':
        try:
            result = amend_ac_evidence(ns.spec_file, json.loads(ns.request.read_text()))
        except (ArtifactError, ValueError, OSError) as exc:
            print(json.dumps({'ok': False, 'error': str(exc)}))
            return 1
        print(json.dumps({'ok': True, **result}, indent=2))
        return 0

    if ns.command == "untracked-refs":
        found = untracked_references(ns.spec_file)
        print(json.dumps(found, indent=2))
        return 1 if found["outside"] else 0

    if ns.command == "author-decision":
        spec_path = Path(ns.spec_file).resolve()
        try:
            state_evidence = _parse_state_evidence(ns.state_evidence)
            result = record_authoring_decision(
                spec_path, status=ns.status, reason=ns.reason, actor=ns.actor,
                reconsider_when=ns.reconsider_when, evidence=state_evidence,
                provenance=ns.provenance, findings=ns.finding,
            )
        except ArtifactError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1
        print(json.dumps({"ok": True, **result}, indent=2, default=str))
        return 0

    if ns.command != "record-transition":  # pragma: no cover - argparse enforces choices
        return 1

    spec_path = Path(ns.spec_file).resolve()
    frontmatter = parse_spec_file(spec_path).frontmatter
    if ns.from_status == "ready" and ns.to_status == "in_progress":
        gate = dependency_registry.start_gate(spec_path.parent, frontmatter)
        if not gate["ok"]:
            print(json.dumps({"ok": False, "error": "The frontmatter flip must be reverted. " + "; ".join(r["message"] for r in gate["reasons"]), "reasons": gate["reasons"]}))
            return 1
    spec_id = str(frontmatter.get("id") or "")
    if not spec_id:
        print(json.dumps({"ok": False, "error": f"spec id missing from {spec_path.name}"}))
        return 1

    # SPEC-386 R3: a `--from` that is itself terminal and whose durable row is
    # terminal and not already `--to` will never take effect on the board --
    # refuse before writing anything (no artifact, no `## State rationale`
    # change), with the same message R1/R2 use at commit time. R4: an
    # unopenable store is a warning, never a blocking error here either --
    # print it to stderr and let the transition proceed, matching the
    # commit-time check.
    import status_store as _status_store_module
    if ns.from_status in _status_store_module.TERMINAL_DURABLE_STATUSES:
        message, warning = durable_terminal_conflict(spec_path.parent, spec_id, ns.to_status)
        if message is not None:
            print(json.dumps({"ok": False, "error": message}))
            return 1
        if warning is not None:
            print(warning, file=sys.stderr)

    reason = (ns.reason or "").strip()
    if is_judgment_transition(ns.from_status, ns.to_status) and not reason:
        print(json.dumps({
            "ok": False,
            "error": (
                f"transition {ns.from_status!r} -> {ns.to_status!r} for {spec_id} is a "
                "judgment transition and requires a non-empty --reason"
            ),
        }))
        return 1
    if not reason:
        reason = f"mechanical transition to {ns.to_status!r} via run {ns.run_id}"

    try:
        state_evidence = _parse_state_evidence(ns.state_evidence)
        entry = write_status_transition_artifact(
            reports_root_for_spec_path(spec_path), spec_id,
            from_status=ns.from_status, to_status=ns.to_status,
            actor=ns.actor, reason=reason, evidence=ns.evidence, run_id=ns.run_id,
            spec_path=spec_path, reconsider_when=ns.reconsider_when,
            state_rationale_evidence=state_evidence, provenance=ns.provenance,
        )
    except ArtifactError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "entry": entry}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


UNCHECKED_LE_PROJECTION_REFUSAL = 'first projection must bind every checked LE item exactly once'


def retained_terminal_projection_trailers(inputs, retained, history_trailers=()):
    """Reproduce the original parent's message contract for writer and store."""
    from record_metrics import (render_terminal_trailers, verdict_evidence,
                                verdict_attested_acs, TERMINAL_EVIDENCE_SCHEMA)

    frozen = retained.get('terminal_trailers')
    if 'terminal_trailers' in retained and not isinstance(frozen, str):
        raise ArtifactError('first projection retained trailer block is malformed')
    markers = [line for line in (frozen or '').splitlines()
               if line.startswith('Nightshift-Evidence-Schema:')]
    if markers not in ([], ['Nightshift-Evidence-Schema: ' + TERMINAL_EVIDENCE_SCHEMA]):
        raise ArtifactError('first projection retained terminal schema is unknown or duplicated')
    verifier, acs = verdict_evidence(inputs['verifier'])
    try:
        lines = render_terminal_trailers(**inputs['evidence_values'],
            verifier=verifier, acs=acs, parent_tool_calls=inputs['parent_tool_calls'],
            resolution_kind='verifier-dispatched', model='coordinator',
            attested=verdict_attested_acs(inputs['verifier']),
            evidence_schema=TERMINAL_EVIDENCE_SCHEMA if markers else 'legacy')
    except ValueError as error:
        raise ArtifactError('first projection retained schema cannot hide attested claims') from error
    lines.extend(history_trailers)
    if 'terminal_trailers' in retained and frozen != '\n'.join(lines):
        raise ArtifactError('first projection retained trailers disagree with accepted evidence')
    return lines


def derive_terminal_first_projection(
    repo_root: Path, spec_id: str, run_id: str, decision: Mapping[str, Any],
    relative: str, base_head: str, inputs: Mapping[str, Any], *, publication_store=None,
) -> tuple[dict[str, bytes], list[str]]:
    """Original strict checked-only first projection; never ticks a checklist."""
    return _derive_terminal_projection_closure(repo_root, spec_id, run_id, decision,
        relative, base_head, inputs, publication_store=publication_store)


def _derive_terminal_projection_closure(
    repo_root: Path, spec_id: str, run_id: str, decision: Mapping[str, Any],
    relative: str, base_head: str, inputs: Mapping[str, Any], *, publication_store=None, accepted_unchecked_ids=None, metadata_base_head=None,
) -> tuple[dict[str, bytes], list[str]]:
    """Seal complete first-projection metadata from explicit parent inputs.

    The immutable accepted decision supplies evidence classifications. Git blobs
    supply the contract and proof, and official rationale capture supplies the
    artifact/index closure. Neither caller replacement bytes nor worker claims
    can nominate a target.
    """
    import hashlib
    import subprocess
    import tempfile
    import yaml
    from record_metrics import render_terminal_trailers, verdict_evidence, verdict_attested_acs
    from spec_frontmatter import _split_frontmatter, parse_spec_file
    from validate_specs import _live_execution_items, validate_file

    root = Path(repo_root).resolve()
    # Durable receipts sort nested JSON keys. Derive the same official bytes
    # before recording and after restart, independent of caller insertion order.
    if not isinstance(inputs, Mapping):
        raise ArtifactError("first projection parent envelope must be a mapping")
    encoded_inputs = json.dumps(inputs, sort_keys=True)
    if len(json.dumps({key: value for key, value in inputs.items() if key != "publication"}, sort_keys=True).encode()) > 1024 * 1024:
        raise ArtifactError('first projection parent envelope exceeds 1 MiB')
    inputs = json.loads(encoded_inputs)
    keys = {'schema_version', 'spec_id', 'run_id', 'decision_id', 'repo_common_dir',
            'checkout_root', 'base_head', 'candidate_revision', 'reason', 'created',
            'le_evidence', 'evidence_values', 'verifier', 'parent_tool_calls'}
    completion = (decision.get('payload') or {}).get('completion_evidence')
    fresh_main = (decision.get('payload') or {}).get('fresh_main')
    if (not isinstance(inputs, Mapping) or set(inputs) - {"publication"} != keys
        or inputs.get('schema_version') != 1 or inputs.get('spec_id') != spec_id
        or inputs.get('run_id') != run_id or inputs.get('decision_id') != decision.get('decision_id')
        or decision.get('decision') != 'done' or inputs.get('base_head') != base_head
        or not isinstance(completion, dict) or completion.get('ok') is not True
        or completion.get('outcome') != 'accepted'):
        raise ArtifactError('first projection completion input/decision identity mismatch')
    if (not isinstance(fresh_main, dict) or fresh_main.get('ok') is not True
        or fresh_main.get('revision') != base_head or not isinstance(fresh_main.get('output'), str)):
        raise ArtifactError('first projection base does not match accepted fresh-main evidence')
    common = subprocess.run(['git', 'rev-parse', '--git-common-dir'], cwd=root,
                            capture_output=True, text=True, check=True).stdout.strip()
    common = str((root / common).resolve())
    candidate = completion.get('candidate_revision')
    if (inputs['repo_common_dir'] != common or inputs['checkout_root'] != str(root)
        or not isinstance(candidate, str) or not re.fullmatch(r'[0-9a-f]{40}', candidate)
        or inputs['candidate_revision'] != candidate
        or subprocess.run(['git', 'merge-base', '--is-ancestor', candidate, base_head],
                          cwd=root, capture_output=True).returncode):
        raise ArtifactError('first projection repository/candidate binding mismatch')
    values = inputs['evidence_values']
    if (not isinstance(values, dict) or set(values) != {'report', 'tests', 'code'}
        or values != completion.get('evidence_values')
        or any(value not in {'pass', 'fail', 'unknown', 'absent'} for value in values.values())
        or inputs['verifier'] != completion.get('verifier')):
        raise ArtifactError('first projection cannot rewrite accepted evidence or verdict')
    verdict = inputs['verifier']
    if not isinstance(verdict, dict) or set(verdict) != {'verdict', 'acs', 'sha256'}:
        raise ArtifactError('first projection requires hash-bound accepted verifier classifications')
    if not re.fullmatch(r'[0-9a-f]{64}', str(verdict['sha256'])):
        raise ArtifactError('first projection verifier hash is invalid')
    verifier, acs = verdict_evidence(verdict)
    if verifier not in {'pass', 'disputes_premise'} or acs != 'pass':
        raise ArtifactError('first projection verifier is not an accepted terminal verdict')
    try:
        attested = verdict_attested_acs(verdict)
    except ValueError as error:
        raise ArtifactError('first projection attestation disclosure is malformed') from error
    premise = completion.get('premise_acceptance')
    if verifier == 'disputes_premise' and (
        not isinstance(premise, dict) or set(premise) != {'path', 'sha256'}
        or not lifecycle.is_safe_relative_posix_path(premise.get('path'))
        or not re.fullmatch(r'[0-9a-f]{64}', str(premise.get('sha256')))
    ):
        raise ArtifactError('first projection dispute lacks retained parent acceptance')
    tally = inputs['parent_tool_calls']
    if tally != 'unavailable' and (type(tally) is not int or tally < 0):
        raise ArtifactError('first projection requires measured or unavailable parent tally')
    reason, created = inputs['reason'], inputs['created']
    if (not isinstance(reason, str) or not reason.strip() or reason != reason.strip()
        or len(reason) > 4096 or not isinstance(created, str)
        or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', created)):
        raise ArtifactError('first projection requires bounded rationale and explicit UTC timestamp')
    datetime.strptime(created, '%Y-%m-%dT%H:%M:%SZ')

    def blob(name, *, revision=None):
        revision = revision or base_head
        if not lifecycle.is_safe_relative_posix_path(name):
            raise ArtifactError(f'first projection unsafe repository evidence path: {name!r}')
        mode = subprocess.run(['git', 'ls-tree', revision, '--', name], cwd=root,
                              capture_output=True, text=True, check=True).stdout
        if not mode.startswith(('100644 ', '100755 ')):
            raise ArtifactError(f'first projection missing regular base blob: {name}')
        result = subprocess.run(['git', 'show', f'{revision}:{name}'], cwd=root,
                                capture_output=True, check=True).stdout
        return result

    base = blob(relative)
    fm_text, body, end_nl = _split_frontmatter(base.decode('utf-8'))
    fm = yaml.safe_load(fm_text)
    if not isinstance(fm, dict) or fm.get('id') != spec_id:
        raise ArtifactError('first projection base spec identity mismatch')
    ac_ids = set(re.findall(r'(?m)^\s*- \[[xX ]\]\s*(?:\*\*)?(AC[1-9][0-9]*)\b', body))
    accepted_acs = verdict['acs']
    if (not isinstance(accepted_acs, list) or not accepted_acs
        or any(not isinstance(item, dict) for item in accepted_acs)
        or len(accepted_acs) != len(ac_ids)
        or {item.get('id') for item in accepted_acs} != ac_ids):
        raise ArtifactError('first projection accepted verifier AC coverage differs from contract')
    evidence = inputs['le_evidence']
    checked, unchecked, refs = _live_execution_items(body.splitlines())
    permitted = checked
    if accepted_unchecked_ids is not None:
        # Only the separate original-acceptance/failure-bound recovery derives
        # this set. The public first-projection wrapper has no opt-in parameter.
        original_evidence = completion.get('le_evidence')
        if (not isinstance(original_evidence, dict) or evidence != original_evidence
            or frozenset(original_evidence) != accepted_unchecked_ids
            or not checked <= accepted_unchecked_ids <= checked | unchecked
            or not accepted_unchecked_ids.intersection(unchecked)):
            raise ArtifactError('unchecked LE recovery authority differs from original acceptance')
        permitted = set(accepted_unchecked_ids)
    if not isinstance(evidence, dict) or set(evidence) != permitted or len(evidence) > 256:
        raise ArtifactError(UNCHECKED_LE_PROJECTION_REFUSAL)
    evidence_bytes = {}
    kit = Path(relative).parent.parent
    for item, proof in evidence.items():
        if not isinstance(proof, dict) or set(proof) != {'path', 'sha256'}:
            raise ArtifactError(f'first projection malformed evidence binding: {item}')
        name = proof['path']
        data = blob(name)
        if len(data) > 8 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != proof['sha256']:
            raise ArtifactError(f'first projection evidence hash disagrees with base blob: {name}')
        if refs.get(item):
            candidates = [str(prefix / refs[item]) for prefix in (Path(relative).parent, kit, kit.parent)]
            if name not in candidates:
                raise ArtifactError(f'first projection cannot replace existing LE reference: {item}')
        evidence_bytes[name] = data
    # SPEC289: preserve actual retained source-of-truth bytes in the captured
    # temporary evidence snapshot. Its validator gets the real pinned Git
    # coordinate separately; a non-Git temp directory cannot choose its head.
    from verify_cli import parse_verifier, ReceiptSourceContext
    from config_migrations import validate_config_structure
    receipt_refs = _live_execution_items([line.replace('(evidence:', '(ordinary-evidence:')
                                         for line in body.splitlines()])[2]
    if any(receipt_refs.values()):
        verify_contract = parse_verifier(validate_config_structure(blob(str(kit / 'config.yaml')).decode()))
        if verify_contract is None:
            raise ArtifactError('prove receipt requires configured verifier contract')
        for le_id, reference in receipt_refs.items():
            if reference:
                receipt_name = evidence[le_id]['path']
                for source_path in verify_contract['sources'].values():
                    name = str(Path(receipt_name).parent / source_path)
                    evidence_bytes[name] = blob(name)
    if sum(map(len, evidence_bytes.values())) > 8 * 1024 * 1024:
        raise ArtifactError('first projection evidence closure exceeds 8 MiB')
    lines = body.splitlines(keepends=True)
    in_live = False
    for i, line in enumerate(lines):
        if line.startswith('## '):
            in_live = line.strip() == '## Live Execution Checklist'
        match = re.match(r'^\s*- \[[xX ]\]\s+(?:\*\*)?(LE[1-9][0-9]*):(?:\*\*)?', line)
        if in_live and match and match[1] in evidence:
            if accepted_unchecked_ids is not None and match[1] in unchecked:
                line = re.sub(r'^(\s*- \[) (\])', r'\1x\2', line, count=1)
            if not refs.get(match[1]):
                ending = '\n' if line.endswith('\n') else ''
                line = line.removesuffix('\n') + f" (evidence: {evidence[match[1]]['path']})" + ending
            lines[i] = line
    target_fm, replaced = re.subn(r'(?m)^status:.*$', 'status: done', fm_text)
    if replaced != 1:
        raise ArtifactError('first projection requires one explicit status field')
    pending = ('---\n' + target_fm + '\n---' + ('\n' if end_nl else '') + ''.join(lines)).encode()
    reports = str(kit / 'reports')
    prefix = f'{reports}/{spec_id}/artifacts/'
    metadata_head = metadata_base_head or base_head
    old_names = subprocess.run(['git', 'ls-tree', '-r', '--name-only', metadata_head, '--', prefix],
                               cwd=root, capture_output=True, text=True, check=True).stdout.splitlines()
    old_files = {name: blob(name, revision=metadata_head) for name in old_names}
    config_relative = str(kit / 'config.yaml')
    with tempfile.TemporaryDirectory(prefix='nightshift-first-projection-') as scratch:
        sandbox = Path(scratch)
        for name, data in {**old_files, **evidence_bytes, relative: pending,
                           config_relative: blob(config_relative, revision=metadata_head)}.items():
            target = sandbox / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        target_spec = sandbox / relative
        binding = {key: inputs[key] for key in ('spec_id', 'run_id', 'decision_id',
                   'candidate_revision', 'evidence_values', 'verifier', 'parent_tool_calls', 'le_evidence')}
        binding['repository_sha256'] = hashlib.sha256((common + '\0' + str(root)).encode()).hexdigest()
        if premise is not None:
            binding['premise_acceptance'] = premise
        capture_state_rationale(sandbox / reports, spec_id, target_spec,
            artifact_type='status-transition', actor='coordinator',
            summary=f"{fm.get('status')} -> done: {reason[:120]}",
            artifact_content={'from': fm.get('status'), 'to': 'done', 'reason': reason,
                              'run_id': run_id, 'evidence': sorted(evidence_bytes),
                              'completion_binding': binding},
            status='done', reason=reason, created=created, expected_status='done')
        # Preserve every original frontmatter byte except its status field.
        _, captured_body, _ = _split_frontmatter(target_spec.read_text())
        target_spec.write_text('---\n' + target_fm + '\n---' + ('\n' if end_nl else '') + captured_body)
        corpus = []
        names = subprocess.run(['git', 'ls-tree', '-r', '--name-only', metadata_head, '--', str(kit / 'specs')],
                               cwd=root, capture_output=True, text=True, check=True).stdout.splitlines()
        for name in names:
            if name.endswith('.md') and not Path(name).name.startswith('_'):
                corpus.append(yaml.safe_load(_split_frontmatter(blob(name, revision=metadata_head).decode())[0]) or {})
        findings = validate_file(target_spec, config_path=sandbox / config_relative,
                                 all_specs=corpus, check_adoption=False,
                                 prove_source_context=ReceiptSourceContext(root, base_head, relative))
        errors = [finding for finding in findings if not finding.startswith('WARNING:')]
        if errors:
            raise ArtifactError('first projection target validation failed: ' + '; '.join(errors))
        closure = {relative: target_spec.read_bytes()}
        for target in (sandbox / prefix).glob('*.json'):
            name = target.relative_to(sandbox).as_posix()
            if old_files.get(name) != target.read_bytes():
                closure[name] = target.read_bytes()
    trailers = render_terminal_trailers(**values, verifier=verifier, acs=acs,
        parent_tool_calls=tally, resolution_kind='verifier-dispatched', model='coordinator',
        attested=attested)
    if 'publication' in inputs:
        from telemetry_state import validate_close_publication
        from status_store import StatusStore
        store = publication_store or StatusStore.for_specs_dir((root / relative).parent)
        telemetry_closure, history_trailers = validate_close_publication(root, relative, spec_id, run_id, inputs['publication'], store)
        if set(closure) & set(telemetry_closure):
            raise ArtifactError('telemetry closure overlaps terminal authority')
        closure.update(telemetry_closure)
        trailers.extend(history_trailers)
    return closure, trailers


def derive_terminal_metadata_recovery(
    repo_root: Path, spec_id: str, run_id: str, decision: Mapping[str, Any],
    original: Mapping[str, Any], request: Mapping[str, Any],
) -> dict[str, bytes]:
    """Derive a bounded completion closure without writing the integration tree.

    Caller bytes/hashes never nominate a replacement spec. Only official rationale
    capture and evidence annotations on already checked LE items may change it.
    The original status-only receipt is independently recomputed from Git.
    """
    import hashlib
    import subprocess
    import tempfile
    import yaml
    from spec_frontmatter import _split_frontmatter, _serialise_frontmatter, parse_spec_file
    from validate_specs import _live_execution_items, validate_file

    root = Path(repo_root).resolve()
    receipt = original['payload']
    identity_keys = ('event', 'phase', 'decision_id', 'terminal', 'spec_path',
                     'repo_common_dir', 'checkout_root', 'base_head',
                     'before_sha256', 'expected_sha256')
    if 'terminal_trailers' in receipt:
        identity_keys += ('terminal_trailers',)
    allowed = set(identity_keys) | {'original_event_id', 'spec_id', 'run_id',
                                   'reason', 'created', 'le_evidence'}
    if (not isinstance(request, Mapping) or set(request) - {'recovery_base_head'} != allowed
        or any(request[key] != receipt.get(key) for key in identity_keys)
        or request['original_event_id'] != original['event_id']
        or request['spec_id'] != spec_id or request['run_id'] != run_id
        or decision.get('decision_id') != receipt['decision_id']
        or decision.get('decision') != 'done' or receipt['terminal'] != 'done'
        or receipt['phase'] != 'started'):
        raise ArtifactError('metadata recovery original receipt identity mismatch')
    reason, created = request['reason'], request['created']
    if (not isinstance(reason, str) or not reason.strip()
        or reason != reason.strip() or not isinstance(created, str)
        or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', created)):
        raise ArtifactError('metadata recovery requires explicit reason and UTC timestamp')
    datetime.strptime(created, '%Y-%m-%dT%H:%M:%SZ')

    def safe_path(relative: str) -> Path:
        from pathlib import PurePosixPath
        if (not isinstance(relative, str) or not relative or '\\' in relative
            or ':' in relative or relative.startswith('~')):
            raise ArtifactError('metadata recovery path is unsafe')
        pure = PurePosixPath(relative)
        if pure.is_absolute() or '..' in pure.parts or pure.as_posix() != relative:
            raise ArtifactError('metadata recovery path is unsafe')
        current = root
        for member in pure.parts:
            current = current / member
            if current.is_symlink():
                raise ArtifactError('metadata recovery symlink path is unsafe')
        if current.exists() and (not current.is_file() or current.stat().st_nlink != 1):
            raise ArtifactError('metadata recovery requires safe regular local files')
        return current

    def blob(relative: str, *, optional: bool = False) -> bytes | None:
        safe_path(relative)
        result = subprocess.run(['git', 'show', f"{receipt['base_head']}:{relative}"],
                                cwd=root, capture_output=True)
        if result.returncode:
            if optional:
                return None
            raise ArtifactError('metadata recovery base blob unavailable')
        mode = subprocess.run(['git', 'ls-tree', receipt['base_head'], '--', relative],
                              cwd=root, capture_output=True, text=True, check=True).stdout
        if not mode.startswith(('100644 ', '100755 ')):
            raise ArtifactError('metadata recovery base blob is not regular')
        return result.stdout

    relative = receipt['spec_path']
    base = blob(relative)
    fm_text, body, end_nl = _split_frontmatter(base.decode('utf-8'))
    fm = yaml.safe_load(fm_text)
    if not isinstance(fm, dict) or fm.get('id') != spec_id:
        raise ArtifactError('metadata recovery spec identity mismatch')
    target_fm = _serialise_frontmatter({**fm, 'status': 'done'})
    old_target = (f'---\n{target_fm}---' + ('\n' if end_nl else '') + body).encode()
    if (hashlib.sha256(base).hexdigest() != receipt['before_sha256']
        or hashlib.sha256(old_target).hexdigest() != receipt['expected_sha256']):
        raise ArtifactError('metadata recovery original hashes conflict with canonical base')
    recovery_base = request.get('recovery_base_head', receipt['base_head'])
    if not isinstance(recovery_base, str) or not re.fullmatch(r'[0-9a-f]{40}', recovery_base):
        raise ArtifactError('metadata recovery base must be an exact commit revision')
    revision = subprocess.run(['git', 'rev-parse', '--verify', f'{recovery_base}^{{commit}}'],
                              cwd=root, capture_output=True, text=True)
    ancestry = subprocess.run(['git', 'merge-base', '--is-ancestor', receipt['base_head'], recovery_base],
                              cwd=root, capture_output=True)
    recovery_spec = subprocess.run(['git', 'show', f'{recovery_base}:{relative}'],
                                  cwd=root, capture_output=True)
    recovery_mode = subprocess.run(['git', 'ls-tree', recovery_base, '--', relative],
                                   cwd=root, capture_output=True, text=True)
    if (revision.returncode or revision.stdout.strip() != recovery_base or ancestry.returncode
        or recovery_spec.returncode or recovery_spec.stdout != base
        or recovery_mode.returncode or not recovery_mode.stdout.startswith(('100644 ', '100755 '))):
        raise ArtifactError('metadata recovery base is not a descendant with unchanged original spec')
    if not lifecycle.requires_state_rationale(fm):
        raise ArtifactError('metadata recovery requires a rationale-bearing spec')
    evidence = request['le_evidence']
    checked, _, old_refs = _live_execution_items(body.splitlines())
    if not isinstance(evidence, dict) or not evidence or not set(evidence) <= checked:
        raise ArtifactError('metadata recovery evidence may annotate only checked LE items')
    evidence_bytes = {}
    for item, proof in evidence.items():
        if not isinstance(proof, dict) or set(proof) != {'path', 'sha256'}:
            raise ArtifactError('metadata recovery evidence binding is malformed')
        path = safe_path(proof['path'])
        if not path.is_file():
            raise ArtifactError('metadata recovery evidence is missing')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != proof['sha256']:
            raise ArtifactError('metadata recovery evidence hash changed')
        if old_refs.get(item):
            raise ArtifactError('metadata recovery cannot replace existing LE evidence')
        evidence_bytes[proof['path']] = data
    lines = body.splitlines(keepends=True)
    in_live = False
    for i, line in enumerate(lines):
        if line.startswith('## '):
            in_live = line.strip() == '## Live Execution Checklist'
        match = re.match(r'^\s*- \[[xX]\]\s+(?:\*\*)?(LE[1-9][0-9]*):(?:\*\*)?', line)
        if in_live and match and match[1] in evidence:
            ending = '\n' if line.endswith('\n') else ''
            lines[i] = line.removesuffix('\n') + f" (evidence: {evidence[match[1]]['path']})" + ending
    pending = (f'---\n{target_fm}---' + ('\n' if end_nl else '') + ''.join(lines)).encode()
    spec_path = safe_path(relative)
    reports = reports_root_for_spec_path(spec_path).relative_to(root).as_posix()
    prefix = f'{reports}/{spec_id}/artifacts/'
    tree = subprocess.run(['git', 'ls-tree', '-r', '--name-only', recovery_base, '--', prefix],
                          cwd=root, capture_output=True, text=True, check=True)
    # The artifact history belongs to the separately pinned recovery snapshot;
    # the original spec/status-only hashes still come only from its old receipt.
    old_files = {}
    for name in tree.stdout.splitlines():
        safe_path(name)
        mode = subprocess.run(['git', 'ls-tree', recovery_base, '--', name],
                              cwd=root, capture_output=True, text=True, check=True).stdout
        if not mode.startswith(('100644 ', '100755 ')):
            raise ArtifactError('metadata recovery artifact base blob is not regular')
        old_files[name] = subprocess.run(['git', 'show', f'{recovery_base}:{name}'],
                                        cwd=root, capture_output=True, check=True).stdout
    for name, data in old_files.items():
        if not name.endswith('/index.json') and safe_path(name).read_bytes() != data:
            raise ArtifactError('metadata recovery existing artifact changed')
    with tempfile.TemporaryDirectory(prefix='nightshift-metadata-') as scratch:
        sandbox = Path(scratch)
        for name, data in {**old_files, **evidence_bytes, relative: pending}.items():
            target = sandbox / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        target_spec = sandbox / relative
        write_status_transition_artifact(
            sandbox / reports, spec_id, from_status=str(fm['status']), to_status='done',
            actor='coordinator', reason=reason, evidence=sorted(evidence_bytes),
            run_id=run_id, created=created, spec_path=target_spec,
            expected_status='done', state_rationale_evidence=[
                {'kind': 'file', 'path': Path(name).relative_to(Path(relative).parent.parent).as_posix()}
                for name in sorted(evidence_bytes)
                if Path(name).is_relative_to(Path(relative).parent.parent)],
        )
        # Run the ordinary validator against the derived complete metadata snapshot.
        corpus = [parse_spec_file(path).frontmatter for path in spec_path.parent.glob('*.md')]
        findings = validate_file(target_spec, config_path=spec_path.parent.parent / 'config.yaml',
                                 all_specs=corpus, check_adoption=False)
        errors = [finding for finding in findings if not finding.startswith('WARNING:')]
        if errors:
            raise ArtifactError('metadata recovery target validation failed: ' + '; '.join(errors))
        result = {relative: target_spec.read_bytes()}
        for target in (sandbox / prefix).glob('*.json'):
            name = target.relative_to(sandbox).as_posix()
            data = target.read_bytes()
            if old_files.get(name) != data:
                result[name] = data
        for name in result:
            safe_path(name)
        return result


def derive_terminal_unchecked_le_recovery(
    repo_root: Path, spec_id: str, run_id: str, decision: Mapping[str, Any],
    original_failure: Mapping[str, Any], relative: str, request: Mapping[str, Any],
) -> tuple[dict[str, bytes], list[str], dict[str, Any]]:
    """Derive a before-started target solely from original accepted completion.

    Pure derivation: no repository/index writes or application execution. The
    store independently selects the original decision/failure; caller requests
    carry no evidence map, checkbox, replacement target or acceptance override.
    """
    import hashlib
    import subprocess
    import stat
    from datetime import timezone
    from spec_frontmatter import _split_frontmatter
    from validate_specs import _live_execution_items

    root = Path(repo_root).resolve()
    if (not isinstance(request, Mapping)
        or set(request) - {'recovery_base_head'} != {'original_failure_event_id', 'reason'}
        or type(request.get('original_failure_event_id')) is not int
        or request['original_failure_event_id'] <= 0
        or not isinstance(request.get('reason'), str) or not request['reason'].strip()
        or request['reason'] != request['reason'].strip() or len(request['reason']) > 4096):
        raise ArtifactError('unchecked LE recovery requires a closed operator request')
    failure = original_failure.get('payload') if isinstance(original_failure, Mapping) else None
    if (not isinstance(failure, Mapping)
        or original_failure.get('event_id') != request['original_failure_event_id']
        or original_failure.get('spec_id') != spec_id or original_failure.get('run_id') != run_id
        or failure.get('event') != 'terminal_frontmatter_projection_failure'
        or failure.get('phase') != 'pending' or failure.get('original_event_id') is not None
        or failure.get('decision_id') != decision.get('decision_id')
        or failure.get('reason') != UNCHECKED_LE_PROJECTION_REFUSAL
        or type(decision.get('decision_id')) is not int
        or decision.get('spec_id') != spec_id or decision.get('run_id') != run_id
        or decision.get('decision') != 'done'):
        raise ArtifactError('unchecked LE recovery requires the original before-started refusal')
    completion = (decision.get('payload') or {}).get('completion_evidence')
    fresh = (decision.get('payload') or {}).get('fresh_main')
    if (not isinstance(completion, dict) or completion.get('ok') is not True
        or completion.get('outcome') != 'accepted'
        or not isinstance(fresh, dict) or fresh.get('ok') is not True
        or not isinstance(fresh.get('output'), str)
        or not re.fullmatch(r'[0-9a-f]{40}', str(fresh.get('revision')))
        or not re.fullmatch(r'[0-9a-f]{40}', str(completion.get('candidate_revision')))):
        raise ArtifactError('unchecked LE recovery lacks original accepted native completion')
    evidence = completion.get('le_evidence')
    if (not isinstance(evidence, dict) or not evidence or len(evidence) > 256
        or any(not isinstance(key, str) or not re.fullmatch(r'LE[1-9][0-9]*', key) for key in evidence)):
        raise ArtifactError('unchecked LE recovery original evidence IDs unavailable')
    if not lifecycle.is_safe_relative_posix_path(relative):
        raise ArtifactError('unchecked LE recovery spec path is unsafe')
    base = fresh['revision']
    recovery_base = request.get('recovery_base_head', base)
    if not isinstance(recovery_base, str) or not re.fullmatch(r'[0-9a-f]{40}', recovery_base):
        raise ArtifactError('unchecked LE recovery base must be an exact commit')
    def git(*args):
        return subprocess.run(['git', *args], cwd=root, capture_output=True, check=True)
    if subprocess.run(['git', 'merge-base', '--is-ancestor', base, recovery_base], cwd=root,
                      capture_output=True).returncode:
        raise ArtifactError('unchecked LE recovery base is not an original-fresh-main descendant')
    def blob(revision, name):
        if not lifecycle.is_safe_relative_posix_path(name):
            raise ArtifactError('unchecked LE recovery unsafe proof path')
        tree = git('ls-tree', '-z', revision, '--', name).stdout
        if not tree.startswith((b'100644 ', b'100755 ')) or tree.count(b'\0') != 1:
            raise ArtifactError('unchecked LE recovery requires a regular immutable blob')
        return git('show', revision + ':' + name).stdout
    original_spec = blob(base, relative)
    if blob(recovery_base, relative) != original_spec:
        raise ArtifactError('unchecked LE recovery source contract changed')
    fm_text, body, _ = _split_frontmatter(original_spec.decode())
    import yaml
    fm = yaml.safe_load(fm_text)
    if not isinstance(fm, dict) or fm.get('id') != spec_id:
        raise ArtifactError('unchecked LE recovery source identity mismatch')
    checked, unchecked, _ = _live_execution_items(body.splitlines())
    ids = frozenset(evidence)
    if not checked <= ids <= checked | unchecked or not ids.intersection(unchecked):
        raise ArtifactError('unchecked LE recovery missing/extra original stable IDs')
    proof_hashes = {}
    for le_id, descriptor in evidence.items():
        if (not isinstance(descriptor, dict) or set(descriptor) != {'path', 'sha256'}
            or not isinstance(descriptor['sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', descriptor['sha256'])):
            raise ArtifactError('unchecked LE recovery malformed original evidence descriptor')
        name = descriptor['path']; original = blob(base, name)
        if (len(original) > 8 * 1024 * 1024 or not original.strip()
            or hashlib.sha256(original).hexdigest() != descriptor['sha256']
            or blob(recovery_base, name) != original):
            raise ArtifactError('unchecked LE recovery original proof bytes changed')
        current = root
        for component in Path(name).parts:
            current = current / component
            if current.is_symlink():
                raise ArtifactError('unchecked LE recovery proof symlink refused')
        mode = current.lstat()
        if (not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1 or current.read_bytes() != original):
            raise ArtifactError('unchecked LE recovery current proof differs from original')
        indexed = subprocess.run(['git', 'show', ':' + name], cwd=root, capture_output=True)
        if indexed.returncode or indexed.stdout != original:
            raise ArtifactError('unchecked LE recovery proof index differs from original')
        proof_hashes[name] = descriptor['sha256']
    artifacts = completion.get('artifacts')
    if not isinstance(artifacts, dict) or not {'report', 'tests', 'ac_checklist', 'verifier'} <= set(artifacts):
        raise ArtifactError('unchecked LE recovery original acceptance artifacts unavailable')
    candidate = completion['candidate_revision']
    acceptance_hashes = {}
    for kind in ('report', 'tests', 'ac_checklist'):
        name = artifacts[kind]
        data = blob(candidate, name)
        if not data.strip():
            raise ArtifactError('unchecked LE recovery original acceptance artifact empty')
        acceptance_hashes[name] = hashlib.sha256(data).hexdigest()
        if kind == 'tests':
            native = json.loads(data)
            total, passed = native.get('tests_total'), native.get('tests_passed')
            commands = native.get('commands')
            if (native.get('status') != 'pass' or type(total) is not int or total <= 0
                or type(passed) is not int or passed != total or not isinstance(commands, list)
                or not commands or any(not isinstance(row, dict) or type(row.get('exit_code')) is not int
                    or row['exit_code'] != 0 or not isinstance(row.get('command'), str) or not row['command'].strip()
                    for row in commands)):
                raise ArtifactError('unchecked LE recovery original native acceptance is not passing')
    # The original accepted verdict is already hash-bound by the acceptance
    # owner. Do not invent a new verifier or reinterpret its classifications.
    verdict = completion.get('verifier')
    if not isinstance(verdict, dict) or not re.fullmatch(r'[0-9a-f]{64}', str(verdict.get('sha256'))):
        raise ArtifactError('unchecked LE recovery original verifier binding unavailable')
    verifier_name = artifacts['verifier']
    if not lifecycle.is_safe_relative_posix_path(verifier_name):
        raise ArtifactError('unchecked LE recovery original verifier path unsafe')
    verifier_path = root
    for component in Path(verifier_name).parts:
        verifier_path = verifier_path / component
        if verifier_path.is_symlink():
            raise ArtifactError('unchecked LE recovery original verifier symlink refused')
    verifier_info = verifier_path.lstat()
    if (not stat.S_ISREG(verifier_info.st_mode) or verifier_info.st_nlink != 1
        or hashlib.sha256(verifier_path.read_bytes()).hexdigest() != verdict['sha256']):
        raise ArtifactError('unchecked LE recovery original verifier bytes changed')
    common = git('rev-parse', '--git-common-dir').stdout.decode().strip()
    common = str((root / common).resolve())
    created = datetime.fromisoformat(str(decision.get('created_at')).replace('Z', '+00:00'))
    if created.tzinfo is None:
        raise ArtifactError('unchecked LE recovery original decision timestamp is ambiguous')
    inputs = {'schema_version': 1, 'spec_id': spec_id, 'run_id': run_id,
        'decision_id': decision['decision_id'], 'repo_common_dir': common, 'checkout_root': str(root),
        'base_head': base, 'candidate_revision': candidate, 'reason': request['reason'],
        'created': created.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'le_evidence': evidence, 'evidence_values': completion.get('evidence_values'),
        'verifier': verdict, 'parent_tool_calls': completion.get('parent_tool_calls', 'unavailable')}
    # Reproduce the actual strict failure, not just a caller-provided reason.
    try:
        derive_terminal_first_projection(root, spec_id, run_id, decision, relative, base, inputs)
    except ArtifactError as error:
        if str(error) != UNCHECKED_LE_PROJECTION_REFUSAL:
            raise ArtifactError('unchecked LE recovery original failure is not solely bookkeeping') from error
    else:
        raise ArtifactError('unchecked LE recovery does not repair this first projection')
    closure, trailers = _derive_terminal_projection_closure(root, spec_id, run_id, decision,
        relative, base, inputs, accepted_unchecked_ids=ids, metadata_base_head=recovery_base)
    binding = {'spec_id': spec_id, 'run_id': run_id, 'decision_id': decision['decision_id'],
        'original_failure_event_id': original_failure['event_id'], 'spec_path': relative,
        'repo_common_dir': common, 'checkout_root': str(root), 'base_head': base,
        'recovery_base_head': recovery_base, 'candidate_revision': candidate,
        'before_sha256': hashlib.sha256(original_spec).hexdigest(),
        'accepted_le_evidence': evidence, 'original_acceptance_sha256': acceptance_hashes,
        'original_proof_sha256': proof_hashes, 'original_verifier_sha256': verdict['sha256']}
    return closure, trailers, binding


def validate_unchecked_le_recovery_worktree(repo_root, binding, closure, *, sealed):
    """One closed-set prewrite/index guard, shared by store and projector."""
    import stat
    import subprocess
    root = Path(repo_root).resolve()
    def git(*args):
        return subprocess.run(['git', *args], cwd=root, capture_output=True, check=True).stdout
    staged = set(git('diff', '--cached', '--name-only', '-z').decode().strip('\0').split('\0')) - {''}
    if not staged <= set(closure):
        raise ArtifactError('unchecked LE recovery unowned staged changes refused')
    for name, target in closure.items():
        if not lifecycle.is_safe_relative_posix_path(name):
            raise ArtifactError('unchecked LE recovery unsafe closure path')
        current = root
        for component in Path(name).parts:
            current = current / component
            if current.is_symlink():
                raise ArtifactError('unchecked LE recovery closure symlink refused')
        tree = git('ls-tree', '-z', binding['recovery_base_head'], '--', name)
        base = git('show', binding['recovery_base_head'] + ':' + name) if tree else None
        expected_mode = tree.split(b' ', 1)[0].decode() if tree else '100644'
        allowed = [base, target] if sealed else [base]
        actual = None
        if current.exists():
            info = current.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArtifactError('unchecked LE recovery closure requires unlinked regular files')
            if ('100755' if info.st_mode & 0o111 else '100644') != expected_mode:
                raise ArtifactError('unchecked LE recovery closure mode changed')
            actual = current.read_bytes()
        index = subprocess.run(['git', 'show', ':' + name], cwd=root, capture_output=True)
        indexed = index.stdout if index.returncode == 0 else None
        entries = git('ls-files', '--stage', '-z', '--', name).decode().strip('\0')
        if entries and (entries.split()[0] != expected_mode or entries.split()[2] != '0'):
            raise ArtifactError('unchecked LE recovery index mode/stage changed')
        if actual not in allowed or indexed not in allowed:
            raise ArtifactError('unchecked LE recovery unrelated file/index bytes refused')
