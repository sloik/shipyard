#!/usr/bin/env python3
"""Immutable, private Dropbox observability artifacts for Nightshift.

This module deliberately has no implicit configuration.  It is a storage boundary,
not a lifecycle store: callers opt in with ``observability.sink: private-dropbox``
and pass only already-redacted, allowlisted payloads.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import stat
from contextlib import contextmanager
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from private_state import PrivateStateError, _merged_yaml

PRIVATE_DROPBOX = "private-dropbox"
SCHEMA_VERSION = 1
ARTIFACT_KINDS = frozenset({
    "origin",
    "location",
    "provenance",
    "event",
    "run_manifest",
    "experiment_event",
    "experiment_result",
})
_URL = re.compile(r"(?:https?://|ssh://|git@)", re.I)
_SECRET = re.compile(r"(?:api[_-]?key|secret|password|token|authorization|bearer)\\s*[:=]", re.I)


class ObservabilityStoreError(PrivateStateError):
    """Raised before private observability state can be exposed or corrupted."""


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def fingerprint(value: str | Path) -> str:
    """Return the only location representation permitted in stored artifacts."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def load_observability_sink(config_path: Path) -> str | None:
    """Read the explicit sink selector; absent means disabled, invalid fails closed."""
    config = _merged_yaml(Path(config_path))
    section = config.get("observability")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ObservabilityStoreError("observability must be a mapping")
    sink = section.get("sink")
    if sink is None:
        return None
    if sink != PRIVATE_DROPBOX:
        raise ObservabilityStoreError("observability.sink must be private-dropbox")
    return PRIVATE_DROPBOX


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise ObservabilityStoreError(result.stderr.strip() or "Git provenance query failed")
    return result.stdout.strip()


def _is_relative_to(path: Path, ancestor: Path) -> bool:
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def _validated_root(repo: Path, root: Path) -> Path:
    repo = repo.resolve()
    if not root.is_absolute():
        raise ObservabilityStoreError("NIGHTSHIFT_DROPBOX_ROOT must be absolute")
    root = root.resolve(strict=False)
    if not root.exists() or root.is_symlink() or not root.is_dir():
        raise ObservabilityStoreError("private Dropbox root must be an existing non-symlink directory")
    common = Path(_git(repo, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = repo / common
    protected = [repo, common.resolve()]
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            protected.append(Path(line.split(" ", 1)[1]).resolve())
    if any(_is_relative_to(root, path) or _is_relative_to(path, root) for path in protected):
        raise ObservabilityStoreError("private Dropbox root overlaps repository, common Git directory, or worktree")
    if (root / ".git").exists():
        raise ObservabilityStoreError("private Dropbox root may not be a public clone")
    return root


def _safe_component(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or len(path.parts) != 1 or path.parts[0] in {"", ".", ".."}:
        raise ObservabilityStoreError("unsafe artifact path component")
    return path.parts[0]


def _sanitize(value: Any) -> Any:
    """Reject raw sensitive content instead of attempting lossy redaction."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if value.startswith("/") or re.match(r"^[A-Za-z]:[\\\\/]", value) or _URL.search(value) or _SECRET.search(value):
            raise ObservabilityStoreError("forbidden raw path, URL, or secret-shaped value")
        return value
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {str(_safe_component(str(key))): _sanitize(item) for key, item in value.items()}
    raise ObservabilityStoreError("observability payload contains unsupported value type")


@dataclass(frozen=True)
class StoreContext:
    root: Path
    repo: Path
    project_id: str
    common_fingerprint: str
    checkout_fingerprint: str


def _capture_outbox(repo: Path) -> tuple[Path, str]:
    """Owned existing outbox boundary shared by capture checkpoints and seals."""
    raw = os.environ.get("NIGHTSHIFT_OUTBOX_ROOT")
    if not raw or not Path(raw).is_absolute():
        raise ObservabilityStoreError("capture outbox is unconfigured")
    path = Path(raw)
    if path.is_symlink() or not path.is_dir():
        raise ObservabilityStoreError("capture outbox is unavailable")
    mode = path.stat()
    if mode.st_uid != os.getuid() or mode.st_mode & 0o022:
        raise ObservabilityStoreError("capture outbox ownership is unsafe")
    repo = Path(repo).resolve()
    common = Path(_git(repo, "rev-parse", "--git-common-dir"))
    common = (common if common.is_absolute() else repo/common).resolve()
    path = path.resolve()
    if any(_is_relative_to(path, protected) or _is_relative_to(protected, path) for protected in (repo, common)):
        raise ObservabilityStoreError("capture outbox overlaps Git source")
    root = os.environ.get("NIGHTSHIFT_DROPBOX_ROOT")
    if not root or not Path(root).is_absolute() or _is_relative_to(path, Path(root).resolve()) or _is_relative_to(Path(root).resolve(), path):
        raise ObservabilityStoreError("capture outbox and private root must be independent")
    return path/"nightshift-observability-outbox", fingerprint(common)


def _capture_dirs(paths, *, create=False):
    for path in paths:
        if create and not path.exists() and not path.is_symlink():
            path.mkdir(mode=0o700)
        mode = path.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o022:
            raise ObservabilityStoreError("capture directory ownership or type is unsafe")


def _capture_file(path: Path) -> dict:
    if path.is_symlink():
        raise ObservabilityStoreError("capture checkpoint is not regular")
    mode = path.stat()
    if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o022 or mode.st_size > 2 * 1024 * 1024:
        raise ObservabilityStoreError("capture checkpoint ownership or size is unsafe")
    try:
        value = json.loads(path.read_text())
        if set(value) != {"body", "sha256"}:
            raise ValueError("closed checkpoint")
        body = value["body"]
        if value["sha256"] != hashlib.sha256(_canonical(body)).hexdigest():
            raise ValueError("digest")
        return body
    except (ValueError, KeyError, TypeError) as exc:
        raise ObservabilityStoreError("capture checkpoint is corrupt") from exc


def _replace_capture_file(path: Path, body: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or (path.exists() and path.is_symlink()):
        raise ObservabilityStoreError("capture checkpoint path is unsafe")
    data = _canonical({"body": body, "sha256": hashlib.sha256(_canonical(body)).hexdigest()})
    fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def capture_lock(repo: Path, stream: str):
    """Serialize online/offline domain capture without creating a Dropbox root."""
    import fcntl
    outbox, common = _capture_outbox(repo)
    folder = outbox/"checkpoints"/common
    _capture_dirs((outbox, outbox/"checkpoints", folder), create=True)
    path = folder/(_safe_component(stream)+".lock")
    fd = os.open(path, os.O_RDWR|os.O_CREAT|getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+b") as handle:
        mode = os.fstat(handle.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o022:
            raise ObservabilityStoreError("capture lock ownership is unsafe")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def capture_context(config: Path, repo: Path, *, coverage_key: str | None = None) -> tuple[StoreContext, bool, bool]:
    """Enroll online or recover a previously enrolled, exact private binding.

    Call under capture_lock. Cached enrollment is a recovery checkpoint, never
    retrospective evidence or permission to invent a new project during outage.
    """
    if coverage_key is not None and (not isinstance(coverage_key, str) or not re.fullmatch(r"[0-9a-f]{64}", coverage_key)):
        raise ObservabilityStoreError("capture coverage key must be an immutable digest")
    if load_observability_sink(config) != PRIVATE_DROPBOX:
        raise ObservabilityStoreError("capture disabled")
    outbox, common = _capture_outbox(repo)
    raw_root = Path(os.environ["NIGHTSHIFT_DROPBOX_ROOT"])
    if raw_root.is_symlink():
        raise ObservabilityStoreError("capture root is symlinked")
    binding = {"schema_version": 1, "common_fingerprint": common,
               "root_fingerprint": fingerprint(raw_root.resolve()),
               "config_sha256": hashlib.sha256(Path(config).read_bytes()).hexdigest()}
    path = outbox/"checkpoints"/common/"enrollment.json"
    created = not path.exists()
    if raw_root.is_dir():
        if not created:
            old = _capture_file(path)
            if any(old.get(k) != v for k,v in binding.items()):
                raise ObservabilityStoreError("capture enrollment binding changed")
        context = enroll(config, repo)
        if path.exists():
            old = _capture_file(path)
            if old != {**binding, "project_id": context.project_id}:
                raise ObservabilityStoreError("capture enrollment binding changed")
        else:
            _replace_capture_file(path, {**binding, "project_id": context.project_id})
        return context, True, created
    if not path.exists():
        # No project UUID or historical outcome is knowable during first-use
        # outage. Retain that absence before any later enrollment can start an
        # apparently clean first-attempt population. This is coverage metadata,
        # not a fabricated workflow event or permission to qualify a source.
        folder = path.parent/"coverage-gaps"
        _capture_dirs((folder,), create=True)
        gap_id = str(uuid.uuid4())
        gap = {**binding, "gap_id": gap_id, "reason": "enrollment_unavailable",
               "observed_at": datetime.now(UTC).isoformat(), "coverage_key": coverage_key}
        _atomic_create(folder/(gap_id+".json"), _canonical({"body": gap, "sha256": hashlib.sha256(_canonical(gap)).hexdigest()}))
    try:
        cached = _capture_file(path)
        if {k: cached[k] for k in binding} != binding or set(cached) != {*binding, "project_id"}:
            raise ValueError("binding")
        uuid.UUID(cached["project_id"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ObservabilityStoreError("offline capture enrollment unavailable") from exc
    return StoreContext(raw_root.resolve(), Path(repo).resolve(), cached["project_id"], common, fingerprint(Path(repo).resolve())), False, False


def read_capture_gaps(context: StoreContext) -> list[dict]:
    """Read append-only, pre-enrollment coverage gaps without inventing events."""
    outbox, common = _capture_outbox(context.repo)
    folder = outbox/"checkpoints"/common/"coverage-gaps"
    if not folder.exists() and not folder.is_symlink():
        return []
    _capture_dirs((outbox, outbox/"checkpoints", folder.parent, folder))
    paths = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if len(paths) >= 4096:
                raise ObservabilityStoreError("coverage gap inventory is oversized")
            paths.append(Path(entry.path))
    result = []
    for path in sorted(paths):
        body = _capture_file(path)
        try:
            uuid.UUID(body["gap_id"])
            datetime.fromisoformat(body["observed_at"])
            if (body["schema_version"] != 1 or path.name != body["gap_id"]+".json" or body["common_fingerprint"] != common
                    or body["reason"] != "enrollment_unavailable"
                    or set(body) != {"schema_version", "common_fingerprint", "root_fingerprint", "config_sha256", "gap_id", "reason", "observed_at", "coverage_key"}
                    or any(not re.fullmatch(r"[0-9a-f]{64}", body[key]) for key in ("root_fingerprint", "config_sha256"))
                    or (body["coverage_key"] is not None and not re.fullmatch(r"[0-9a-f]{64}", body["coverage_key"]))):
                raise ValueError("binding")
        except (ValueError, KeyError, TypeError) as exc:
            raise ObservabilityStoreError("coverage gap marker is invalid") from exc
        result.append(body)
    return result


def _validate_capture_checkpoint(value) -> None:
    """Reject malformed/unsafe derived metadata before either read or write."""
    if not isinstance(value, dict):
        raise ObservabilityStoreError("capture checkpoint must be a closed mapping")
    if (set(value) != {"sequence", "event_hash", "attempts", "seal_digest", "operations"}
            or type(value["sequence"]) is not int or value["sequence"] < 0
            or (value["event_hash"] is not None and (not isinstance(value["event_hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["event_hash"])))
            or (value["sequence"] == 0) != (value["event_hash"] is None)
            or not isinstance(value["operations"], list) or len(value["operations"]) > 4096
            or any(not isinstance(op, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", op) for op in value["operations"])
            or len(set(value["operations"])) != len(value["operations"])
            or not isinstance(value["attempts"], dict) or len(value["attempts"]) > 4096
            or any(not isinstance(k, str) or not re.fullmatch(r"(?:passive|controlled):[0-9a-f]{64}", k) or type(v) is not int or v < 1 for k,v in value["attempts"].items())
            or (value["seal_digest"] is not None and (not isinstance(value["seal_digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["seal_digest"])))):
        raise ObservabilityStoreError("capture stream checkpoint shape is invalid")


def capture_checkpoint(context: StoreContext, stream: str, value: Mapping[str, Any] | None = None) -> dict:
    """Read/replace a derived stream tail; original events remain in store/seals."""
    outbox, common = _capture_outbox(context.repo)
    _capture_dirs((outbox, outbox/"checkpoints", outbox/"checkpoints"/common))
    path = outbox/"checkpoints"/common/(_safe_component(stream)+".json")
    identity = {"project_id": context.project_id, "root_fingerprint": fingerprint(context.root)}
    if value is None:
        try:
            body = _capture_file(path)
        except FileNotFoundError as exc:
            if (path.parent/"enrollment.json").exists():
                raise ObservabilityStoreError("known capture stream checkpoint is missing") from exc
            raise
        if any(body.get(k) != v for k,v in identity.items()):
            raise ObservabilityStoreError("capture stream checkpoint binding changed")
        value = body["checkpoint"]
        _validate_capture_checkpoint(value)
        return value
    _validate_capture_checkpoint(value)
    _replace_capture_file(path, {**identity, "checkpoint": dict(value)})
    return dict(value)


def read_capture_seals(context: StoreContext) -> list[dict]:
    """Verify immutable sealed records read-only; imported seals are retained."""
    outbox, _ = _capture_outbox(context.repo)
    folder = outbox/context.project_id
    if not folder.exists() and not folder.is_symlink():
        return []
    _capture_dirs((outbox, folder))
    records = []
    total = 0
    paths = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if len(paths) >= 4096 or not re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                raise ObservabilityStoreError("sealed outbox inventory is unsafe or oversized")
            paths.append(Path(entry.path))
    for path in sorted(paths):
        mode = path.lstat()
        total += mode.st_size
        if len(records) >= 4096 or total > 64 * 1024 * 1024 or not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o022:
            raise ObservabilityStoreError("sealed outbox inventory is unsafe or oversized")
        with path.open('rb') as handle:
            raw = handle.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise ObservabilityStoreError("sealed outbox record is oversized")
        if hashlib.sha256(raw).hexdigest()+".json" != path.name:
            raise ObservabilityStoreError("sealed outbox digest mismatch")
        try:
            value = json.loads(raw)
            if value["payload"]["project_id"] != context.project_id or value["kind"] not in ARTIFACT_KINDS:
                raise ValueError("identity")
            uuid.UUID(value["artifact_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ObservabilityStoreError("sealed outbox record is invalid") from exc
        records.append({**value, "_seal_digest": path.stem})
    return records


def enroll(config_path: Path, repo: Path, *, now: datetime | None = None) -> StoreContext:
    """Enroll one stable private project identity, preserving an immutable origin record."""
    if load_observability_sink(config_path) != PRIVATE_DROPBOX:
        raise ObservabilityStoreError("private Dropbox observability is not explicitly enabled")
    if not os.environ.get("NIGHTSHIFT_DROPBOX_ROOT"):
        raise ObservabilityStoreError("NIGHTSHIFT_DROPBOX_ROOT is required")
    repo = Path(repo).resolve()
    root = _validated_root(repo, Path(os.environ["NIGHTSHIFT_DROPBOX_ROOT"]))
    common = _git(repo, "rev-parse", "--git-common-dir")
    common_path = Path(common) if Path(common).is_absolute() else repo / common
    common_fp = fingerprint(common_path.resolve())
    checkout_fp = fingerprint(repo)
    registry = root / "nightshift-observability" / "registry" / f"{common_fp}.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    if registry.exists():
        if registry.is_symlink() or not registry.is_file():
            raise ObservabilityStoreError("private registry entry is not a regular file")
        try:
            project_id = str(json.loads(registry.read_text(encoding="utf-8"))["project_id"])
            uuid.UUID(project_id)
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            raise ObservabilityStoreError("private registry entry is invalid") from exc
    else:
        project_id = str(uuid.uuid4())
        _atomic_create(registry, _canonical({"schema_version": SCHEMA_VERSION, "project_id": project_id, "common_fingerprint": common_fp}))
    context = StoreContext(root, repo, project_id, common_fp, checkout_fp)
    existing_origins = read_artifacts(context, kind="origin")
    existing_origin = next(
        (record for record in existing_origins if record.get("artifact_id") == checkout_fp),
        None,
    )
    if existing_origin is None:
        origin = _origin_payload(context, repo, now=now)
        # A project can legitimately be observed from several linked or moved
        # checkouts. Keep each checkout's first provenance observation immutable.
        _put(context, "origin", checkout_fp, origin)
    else:
        origin = existing_origin.get("payload")
        expected_identity = {
            "project_id": project_id,
            "common_fingerprint": common_fp,
            "checkout_fingerprint": checkout_fp,
            "source_locator": f"git-common:{common_fp}",
        }
        if not isinstance(origin, dict) or any(
            origin.get(key) != expected for key, expected in expected_identity.items()
        ):
            raise ObservabilityStoreError("private origin identity does not match enrollment")
    _put(context, "location", checkout_fp, {"checkout_fingerprint": checkout_fp, "observed_at": origin["created_at"]})
    return context


def _origin_payload(context: StoreContext, repo: Path, *, now: datetime | None) -> dict[str, Any]:
    stamp = (now or datetime.now(UTC)).isoformat()
    return {
        "project_id": context.project_id, "common_fingerprint": context.common_fingerprint,
        "checkout_fingerprint": context.checkout_fingerprint, "base_revision_fingerprint": fingerprint(_git(repo, "rev-parse", "HEAD")),
        "head_revision_fingerprint": fingerprint(_git(repo, "rev-parse", "HEAD")),
        "source_locator": f"git-common:{context.common_fingerprint}",
        "kit_version": "unknown", "created_at": stamp,
    }


def _atomic_create(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(name, path)
        except FileExistsError:
            return
    finally:
        Path(name).unlink(missing_ok=True)


def _put(context: StoreContext, kind: str, object_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    _validated_root(context.repo, context.root)
    kind, object_id = _safe_component(kind), _safe_component(object_id)
    if kind not in ARTIFACT_KINDS:
        raise ObservabilityStoreError("artifact kind is not allowlisted")
    safe = _sanitize(dict(payload))
    record = {"schema_version": SCHEMA_VERSION, "artifact_id": object_id, "kind": kind, "payload": safe}
    # Timestamps prove observation time but are intentionally excluded from the
    # content address: the same controlled observation retried later is identical.
    hashable = {
        **record,
        "payload": {
            key: value for key, value in safe.items()
            if key not in {"created_at", "observed_at"}
        },
    }
    record["content_hash"] = hashlib.sha256(_canonical(hashable)).hexdigest()
    target = context.root / "nightshift-observability" / "projects" / context.project_id / "objects" / kind / f"{object_id}.json"
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if existing.get("content_hash") == record["content_hash"]:
            return {"status": "idempotent", "content_hash": record["content_hash"]}
        quarantine = target.parent.parent.parent / "quarantine" / f"{object_id}-{record['content_hash']}.json"
        _atomic_create(quarantine, _canonical(record))
        raise ObservabilityStoreError("duplicate artifact ID has divergent content; quarantined")
    if kind in {"event", "experiment_event"}:
        for existing_path in target.parent.glob("*.json") if target.parent.exists() else []:
            if existing_path.is_symlink() or not existing_path.is_file():
                raise ObservabilityStoreError("event store contains invalid partial artifact")
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
            existing_payload = existing.get("payload", {})
            existing_sequence = existing_payload.get("run_sequence")
            candidate_sequence = safe.get("run_sequence")
            if existing_sequence == candidate_sequence:
                if kind == "experiment_event":
                    existing_event = existing_payload.get("experiment_event")
                    candidate_event = safe.get("experiment_event")
                    existing_experiment = (
                        existing_event.get("experiment_id")
                        if isinstance(existing_event, dict) else None
                    )
                    candidate_experiment = (
                        candidate_event.get("experiment_id")
                        if isinstance(candidate_event, dict) else None
                    )
                    if (
                        isinstance(existing_experiment, str)
                        and isinstance(candidate_experiment, str)
                        and existing_experiment != candidate_experiment
                    ):
                        continue
                quarantine = target.parent.parent.parent / "quarantine" / f"{object_id}-{record['content_hash']}.json"
                _atomic_create(quarantine, _canonical(record))
                raise ObservabilityStoreError("stream sequence conflicts with immutable event; quarantined")
    _atomic_create(target, _canonical(record))
    return {"status": "stored", "content_hash": record["content_hash"], "path_fingerprint": fingerprint(target)}


def write_artifact(context: StoreContext, *, kind: str, artifact_id: str, run_sequence: int, producer: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Store one immutable record; repeated UUIDs are idempotent only byte-for-byte."""
    try:
        uuid.UUID(artifact_id)
    except ValueError as exc:
        raise ObservabilityStoreError("artifact_id must be a UUID") from exc
    if not isinstance(run_sequence, int) or run_sequence < 0 or not producer:
        raise ObservabilityStoreError("run_sequence and producer are required controlled metadata")
    body = {"project_id": context.project_id, "run_sequence": run_sequence, "producer": _safe_component(producer), "created_at": datetime.now(UTC).isoformat(), **dict(payload)}
    return _put(context, kind, artifact_id, body)


def seal_to_outbox(context: StoreContext, record: Mapping[str, Any]) -> dict[str, str]:
    """Write an immutable fallback object outside the repository when Dropbox is unavailable."""
    raw = os.environ.get("NIGHTSHIFT_OUTBOX_ROOT")
    if not raw:
        raise ObservabilityStoreError("NIGHTSHIFT_OUTBOX_ROOT is required for sealed outbox")
    outbox = Path(raw).resolve(strict=False)
    if _is_relative_to(outbox, context.root):
        raise ObservabilityStoreError("outbox must be independent of Dropbox root")
    data = _canonical(_sanitize(dict(record)))
    digest = hashlib.sha256(data).hexdigest()
    _atomic_create(outbox / "nightshift-observability-outbox" / context.project_id / f"{digest}.json", data)
    return {"status": "awaiting_sync", "content_hash": digest}


def write_or_outbox(
    context: StoreContext, *, kind: str, artifact_id: str, run_sequence: int,
    producer: str, payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Best-effort transport wrapper which never changes a caller's run outcome.

    Only transport/root failures are deferred.  Payload or provenance violations
    remain hard failures so unsafe material is never quietly retained in an outbox.
    """
    try:
        return write_artifact(
            context, kind=kind, artifact_id=artifact_id, run_sequence=run_sequence,
            producer=producer, payload=payload,
        )
    except ObservabilityStoreError as exc:
        if not any(word in str(exc) for word in ("root", "Git provenance", "No such file", "Dropbox")):
            raise
        return seal_to_outbox(context, {
            "artifact_id": artifact_id,
            "kind": kind,
            "payload": {
                "project_id": context.project_id,
                "run_sequence": run_sequence,
                "producer": _safe_component(producer),
                **dict(payload),
            },
        })


def read_artifacts(context: StoreContext, *, kind: str) -> list[dict[str, Any]]:
    """Read one allowlisted immutable-object collection in stable order.

    Callers still validate their domain payloads. This boundary verifies the
    private root, regular-file shape, object kind, and content address before
    returning any record.
    """
    _validated_root(context.repo, context.root)
    kind = _safe_component(kind)
    if kind not in ARTIFACT_KINDS:
        raise ObservabilityStoreError("artifact kind is not allowlisted")
    folder = (
        context.root
        / "nightshift-observability"
        / "projects"
        / context.project_id
        / "objects"
        / kind
    )
    records: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        if path.is_symlink() or not path.is_file():
            raise ObservabilityStoreError("private object collection contains invalid entry")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ObservabilityStoreError("private object is unreadable or corrupt") from exc
        if not isinstance(record, dict) or record.get("kind") != kind:
            raise ObservabilityStoreError("private object kind is invalid")
        hashable = {
            key: value for key, value in record.items() if key != "content_hash"
        }
        payload = hashable.get("payload")
        if isinstance(payload, dict):
            hashable["payload"] = {
                key: value
                for key, value in payload.items()
                if key not in {"created_at", "observed_at"}
            }
        expected = hashlib.sha256(_canonical(hashable)).hexdigest()
        if record.get("content_hash") != expected:
            raise ObservabilityStoreError("private object content hash mismatch")
        records.append(record)
    return records


def _relative_evidence_ref(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ObservabilityStoreError("evidence reference must be a safe relative path")
    return path.as_posix()


def project_run(
    context: StoreContext,
    *,
    run_id: str,
    spec_id: str,
    run_sequence: int,
    evidence: Mapping[str, Path],
    events: list[Mapping[str, Any]],
    kit_version: str = "unknown",
    schema_version: int = SCHEMA_VERSION,
    install_dir: Path | None = None,
) -> dict[str, Any]:
    """Project a complete, hash-only run contract into the private store.

    The manifest deliberately contains references and content hashes, never file
    bodies or checkout paths.  This gives fleet analytics immutable provenance
    while preserving the public repository boundary.
    """
    if not run_id or not spec_id or run_sequence < 0:
        raise ObservabilityStoreError("run identity and sequence are required")
    approved = {"report", "metrics", "validation", "attempt", "events"}
    if set(evidence) - approved:
        raise ObservabilityStoreError("unapproved run evidence kind")
    entries: list[dict[str, str]] = []
    for kind, path in sorted(evidence.items()):
        evidence_ref = _relative_evidence_ref(Path(path).as_posix())
        source = context.repo / evidence_ref
        # Keep logical repo-relative references in the privacy-safe manifest,
        # but hash the real shared telemetry bytes when state-dir is selected.
        from telemetry_state import telemetry_path, is_run_telemetry
        pieces = Path(evidence_ref).parts
        for index, component in enumerate(pieces):
            if component in {"metrics", "runs"}:
                inferred_install = context.repo.joinpath(*pieces[:index])
                if install_dir is not None and inferred_install.resolve() != Path(install_dir).resolve():
                    raise ObservabilityStoreError("telemetry evidence belongs to a different install")
                relative = Path(*pieces[index:])
                if is_run_telemetry(relative):
                    source = telemetry_path(inferred_install, relative)
                break
        if source.is_symlink() or not source.is_file():
            raise ObservabilityStoreError("run evidence must be a regular file")
        entries.append({
            "kind": kind,
            "evidence_ref": evidence_ref,
            "content_hash": hashlib.sha256(source.read_bytes()).hexdigest(),
        })
        original_source = context.repo / evidence_ref
        if (original_source != source and original_source.is_file()
                and not original_source.is_symlink()
                and original_source.read_bytes() != source.read_bytes()):
            # A tracked preterminal stream plus ignored postcommit observations
            # is one logical run. Retain both hashes without exposing host paths.
            entries.append({"kind": kind, "evidence_ref": evidence_ref,
                            "storage": "tracked", "content_hash": hashlib.sha256(original_source.read_bytes()).hexdigest()})
    approved_events = []
    from loop_events import RECOVERY_EVENT_TYPES, validate_recovery_event
    for event in events:
        event_type = str(event.get("event", ""))
        if event_type in RECOVERY_EVENT_TYPES:
            payload = {key: value for key, value in event.items() if key not in {"event", "run_id"}}
            validate_recovery_event(event_type, payload)
            approved_events.append({
                "event": event_type,
                "content_hash": hashlib.sha256(_canonical(payload)).hexdigest(),
            })
    artifact_id = str(uuid.uuid5(uuid.UUID(context.project_id), f"{run_id}:{spec_id}"))
    payload = {
        "project_id": context.project_id,
        "spec_id": _safe_component(spec_id),
        "run_id": _safe_component(run_id),
        "primary_origin": context.common_fingerprint,
        "execution_worktree": context.checkout_fingerprint,
        "kit_version": _safe_component(kit_version),
        "projection_schema": schema_version,
        "evidence": entries,
        "approved_events": approved_events,
    }
    return write_or_outbox(
        context, kind="run_manifest", artifact_id=artifact_id,
        run_sequence=run_sequence, producer="run_projection", payload=payload,
    )


def reconcile_outbox(context: StoreContext) -> dict[str, int]:
    raw = os.environ.get("NIGHTSHIFT_OUTBOX_ROOT")
    if not raw:
        raise ObservabilityStoreError("NIGHTSHIFT_OUTBOX_ROOT is required for reconciliation")
    folder = Path(raw).resolve() / "nightshift-observability-outbox" / context.project_id
    imported = 0
    for item in sorted(folder.glob("*.json")) if folder.exists() else []:
        if item.is_symlink() or not item.is_file():
            raise ObservabilityStoreError("outbox contains invalid partial artifact")
        raw_record = item.read_bytes()
        if hashlib.sha256(raw_record).hexdigest() + ".json" != item.name:
            raise ObservabilityStoreError("sealed outbox digest mismatch")
        payload = json.loads(raw_record)
        artifact_id = str(payload.get("artifact_id", ""))
        kind = str(payload.get("kind", "event"))
        if not artifact_id:
            raise ObservabilityStoreError("outbox artifact lacks artifact_id")
        _put(context, kind, artifact_id, payload.get("payload", {}))
        imported += 1
    return {"imported": imported}
