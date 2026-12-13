"""Board read-model and command service, independent of HTTP and rendering.

Core modules retain lifecycle, persistence, artifact and approval authority.
Composition supplies installation roots and presentation/observation ports;
this module never imports the launcher, FastAPI or the viewer.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional, Protocol, TypeVar
from uuid import uuid4

import yaml
import board_search
import deployment_tiers
import lifecycle
import spec_artifacts
import status_store as status_store_module
import status_transition
from dependency_registry import DependencyRegistryResolver, DependencyResolution, parse_requires_specs


def _project_superseded_by(public: list[dict]) -> None:
    """SPEC-NS-KIT-352 R8: ``_superseded_by`` rows on a source, the derived ``_supersedes`` on each local target.

    Read-only display data from the shared parser; authored keys of the same name are dropped
    first so frontmatter cannot impersonate the projection. No reciprocal field is stored.
    """
    from spec_frontmatter import parse_superseded_by
    local_ids = {str(item.get('id')) for item in public if item.get('id')}
    inverse: dict[str, list[str]] = {}
    for item in public:
        for key in ('_superseded_by', '_superseded_by_error', '_supersedes'):
            item.pop(key, None)
    for item in public:
        pointer = parse_superseded_by(item)
        if not pointer.present or not item.get('id'):
            continue
        item['_superseded_by'] = [{'project': project, 'spec': spec, 'local': project is None and spec in local_ids}
                                  for project, spec in pointer.targets]
        if pointer.error is not None:
            item['_superseded_by_error'] = pointer.error
        for project, spec in pointer.targets:
            if project is None and spec in local_ids and spec != str(item['id']):
                inverse.setdefault(spec, []).append(str(item['id']))
    for item in public:
        if str(item.get('id')) in inverse:
            item['_supersedes'] = sorted(set(inverse[str(item['id'])]))
from spec_frontmatter import spec_metadata_policy_for_specs_dir
from status_transition import (
    TRANSFER_REFUSAL_FIELD,
    render_scalar_field_line as _render_scalar_field_line,
    sanitize_transfer_refusal_text as _sanitize_transfer_refusal_text,
    upsert_or_remove_field_line as _upsert_or_remove_field_line,
)

log = logging.getLogger("nightshift.board")
_Result = TypeVar("_Result")


class TimingRecorder(Protocol):
    """Observation only: measurements cannot decide or authorize mutations."""
    def measure(self, key: str, operation: Callable[[], _Result]) -> _Result: ...
    def measure_many(self, keys: tuple[str, ...], operation: Callable[[], _Result]) -> _Result: ...
    def record(self, key: str, duration_s: float, *, error: bool = False, cancelled: bool = False) -> None: ...


@dataclass(frozen=True)
class ServiceContext:
    """Explicit capabilities owned by one application composition.

    Providers preserve the launcher's supported late-bound observation hooks
    without sharing module globals between separately imported applications.
    Roots are installation authority supplied by the caller, never inferred
    from this package's nested filesystem location.
    """
    canonical_root: Callable[[], Path]
    release_handoffs: Callable[[], Path]
    metrics: Callable[[], TimingRecorder]
    now: Callable[[], datetime]
    parse_spec: Callable[[Path], tuple[dict, str]]
    registry_help: Callable[[], dict[str, str]]
    hierarchy: Callable[[list[dict]], dict[str, dict]]
    qualified_dependencies: Callable[[list[dict], dict, object], dict]
    project_code: Callable[[Path], str]


@dataclass
class CacheEntry:
    path: Path
    mtime: float
    frontmatter: dict
    body_md: Optional[str] = None  # None = not yet loaded (Tier 2)
    # SPEC-359 R4/R6: the parsed ``## State rationale`` section, captured while
    # the file is already being read so the corpus pass never re-reads bodies:
    # ("absent" | "present" | "malformed", section-or-error-text).
    rationale: tuple = ("absent", None)

@lru_cache(maxsize=32768)
def _search_path(value: str) -> Path:
    """Reuse immutable path values; file metadata and bodies stay live."""
    return Path(value)

class SpecCache:
    """mtime-keyed two-tier cache.

    Tier 1 — frontmatter dicts, always in memory.
    Tier 2 — body markdown, lazy (loaded on first access per spec).
    """

    def __init__(self, specs_dir: Path, status_store=None, *, services: ServiceContext, project_code=None, archive_observed_at=None) -> None:
        self._services = services
        self._specs_dir = specs_dir
        self._search_project_code = project_code
        self._search_archive_observed_at = board_search.archive_observation(archive_observed_at)
        self._status_store = status_store
        self._activity_inputs = {}
        self._last_heartbeat_text = {}
        self._dir_mtime: float = 0.0
        self._entries: dict[str, CacheEntry] = {}  # keyed by spec id
        # Generic Tier 1 identity lookup; aliases the same entries/bodies rather
        # than building a separate search index or scanning all ids per path.
        self._entries_by_path: dict[Path, CacheEntry] = {}
        self._dependency_resolver = DependencyRegistryResolver(specs_dir)
        self._dependency_resolution = DependencyResolution()
        # SPEC-303 R5: handlers run in Starlette's threadpool, so entry
        # mutation and status writes are genuinely concurrent. Reentrant
        # because the public methods call each other.
        self._lock = threading.RLock()
        # SPEC-303 R6: the last corpus projection, and the signature of every
        # input it was derived from. A single-spec fetch reads this instead of
        # recomputing the corpus; a changed input invalidates it.
        self._projection: dict[str, dict] = {}
        self._projection_signature: tuple | None = None
        # SPEC-359: full run-state explanations derived in the same pass as
        # `_projection` (so a detail request reuses them), plus the per-refresh
        # memos: one batched Git snapshot per signature, and each spec's
        # rationale resolution keyed by the stamps of the files it read.
        self._explanations: dict[str, dict] = {}
        # SPEC-366: what an in-progress spec's explanation is recomposed from when its detail is
        # requested, so the heartbeat age is read against the request's clock, not the projection's.
        self._recompose: dict[str, tuple[dict, dict]] = {}
        self._pass_memo: tuple | None = None  # (signature, snapshot, parallel, qualified)
        self._rationale_memo: dict[str, tuple] = {}
        # BUG-NS-KIT-001: the fleet-wide dependency scan (every registered project's specs, re-read
        # when its 5 s cache expires) used to run inside `_lock`, so every ~10 s poll parked all
        # single-spec reads behind it for 1.5-4 s. It now refreshes under this separate lock first.
        self._dependency_refresh_lock = threading.Lock()

    def _refresh_dependency_cache(self) -> None:
        """Refresh the dependency resolver's structural cache without holding `_lock`.

        `resolve()` inside the corpus pass then finds the cache fresh and does no filesystem work.
        """
        with self._dependency_refresh_lock:
            self._dependency_resolver._refresh_if_stale()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def warm(self) -> None:
        """Load all Tier 1 frontmatter at startup."""
        def _warm() -> None:
            with self._lock:
                self._dir_mtime = os.stat(self._specs_dir).st_mtime
                self._invalidate_projection()
                with os.scandir(self._specs_dir) as entries:
                    for entry in entries:
                        if entry.name.endswith(".md"):
                            self._load_entry(Path(entry.path), entry.stat().st_mtime)
        self._services.metrics().measure("startup.cache_warm", _warm)

    def get_projected(self, spec_id: str) -> Optional[dict]:
        """Return one spec's public frontmatter without a corpus pass (SPEC-303).

        The board polls `/api/specs` every 10 seconds, so a click almost always
        lands on an unchanged corpus whose projection is already derived. Only a
        genuinely changed input — a spec file, the durable status store, the
        release-handoff or authorization artifacts — falls through to the full
        pass. That keeps the cheap path from ever serving a stale value: it is a
        memo keyed on its own inputs, not a time-based cache.
        """
        with self._lock:
            if self._projection_signature is not None:
                if self._corpus_signature() == self._projection_signature:
                    projected = self._projection.get(spec_id)
                    return self._with_activity(dict(projected)) if projected is not None else None
        # Signature changed (or never derived): do the slow fleet scan outside the lock, then the pass.
        for item in self.get_all_frontmatter():
            if item.get("id") == spec_id:
                return dict(item)
        return None

    def _with_activity(self, item: dict) -> dict:
        from loop_observability import project_activity
        source = self._activity_inputs.get(str(item.get('id')), {})
        result = dict(item)
        result['activity'] = project_activity(str(item.get('id')), source.get('checkpoints', []),
                                               source.get('events', []), now=self._services.now())
        return result

    def _invalidate_projection(self) -> None:
        self._projection = {}
        self._explanations = {}
        self._recompose = {}
        self._projection_signature = None

    def get_explanation(self, spec_id: str) -> Optional[dict]:
        """The full SPEC-359 run-state explanation for the last projection (no new derivation)."""
        with self._lock:
            if spec_id not in self._explanations and spec_id in self._entries:
                # An entry reload between the projection fetch and this call reset the memo.
                self._get_all_frontmatter_locked()
            explanation = self._explanations.get(spec_id)
            if explanation is None:
                return None
            pending = self._recompose.get(spec_id)
            return dict(self._with_heartbeat(spec_id, pending, explanation) if pending else explanation)

    def _with_heartbeat(self, spec_id: str, pending: tuple[dict, dict], explanation: dict) -> dict:
        """SPEC-366: an in-progress spec's detail explanation, with its heartbeat's liveness result.

        One bounded heartbeat read per request for that spec alone; the memoized projection and the
        list `run_state_summary` derived from it are untouched, and a failure keeps the memoized one.
        """
        item, kwargs = pending
        now = self._services.now()
        try:
            evidence = spec_artifacts.read_heartbeat_evidence(kwargs["reports_root"], spec_id, now=now)
            self._last_heartbeat_text[spec_id] = evidence["text"]
            return spec_artifacts.compose_run_state_explanation(
                item, **{**kwargs, "now": now, "heartbeat_evidence": evidence})
        except Exception:
            log.exception("heartbeat evidence unavailable for %s; the explanation omits it", spec_id)
            return explanation

    def _corpus_signature(self) -> tuple:
        """Every input the corpus projection is derived from, cheaply.

        Spec files are the obvious input; the durable status store is the one
        that is easy to miss, because a kickoff writes a status there without
        touching any file. Artifact directories read during projection
        (`release-handoffs/`, `reports/_wip/`) are included for the same reason.
        """
        try:
            with os.scandir(self._specs_dir) as iterator:
                files = tuple(sorted(
                    (entry.name, entry.stat().st_mtime)
                    for entry in iterator
                    if entry.name.endswith(".md")
                ))
        except OSError:
            return ()
        parent = Path(self._specs_dir).parent
        # Directory mtime is NOT enough for these two: rewriting an existing
        # file inside a directory does not change the directory's mtime, and
        # both an authorization artifact and a release-handoff record can be
        # updated in place. Stamp their members instead.
        artifact_dirs = [
            self._services.release_handoffs(),
            parent / "reports" / "_wip",
        ]
        artifacts = []
        for directory in artifact_dirs:
            try:
                with os.scandir(directory) as iterator:
                    artifacts.append(tuple(sorted(
                        (entry.name, entry.stat().st_mtime) for entry in iterator
                    )))
            except OSError:
                artifacts.append(())
        # The durable status store is the input with no file of its own in the
        # corpus: a kickoff writes a status here without touching any spec file.
        # In WAL mode the write lands in `-wal`, so both are stamped, with size
        # alongside mtime because a same-tick append must still invalidate.
        stamps = []
        db_path = getattr(self._status_store, "db_path", None)
        if db_path is not None:
            for path in (Path(db_path), Path(str(db_path) + "-wal")):
                try:
                    stat = os.stat(path)
                    stamps.append((stat.st_mtime, stat.st_size))
                except OSError:
                    stamps.append(None)
        # SPEC-419: the project's spec_metadata policy is an input of every readiness/admission result.
        try:
            config_stat = os.stat(parent / "config.yaml")
            config_stamp = (config_stat.st_mtime_ns, config_stat.st_size)
        except OSError:
            config_stamp = None
        return (files, tuple(artifacts), tuple(stamps), self._explanation_stamp(parent), config_stamp,
                getattr(self._dependency_resolver, '_loaded_at', 0.0))

    def _explanation_stamp(self, project_root: Path) -> tuple:
        """SPEC-359 R6: stat-only stamps of every extra input an explanation reads.

        Each spec's selected rationale record and artifact index, the Git
        index/HEAD/branch-ref and state-policy config the persistence snapshot
        reads, and the spec file of each resolved cross-project prerequisite.
        Stat calls only: this runs on every signature check and must never spawn
        a process, scan recursively or read a network path.
        """
        reports_root = project_root / "reports"
        rationale = []
        for spec_id, entry in self._entries.items():
            kind, data = entry.rationale
            record = data.get("record") if kind == "present" and isinstance(data, dict) else None
            rationale.append((spec_id, spec_artifacts.rationale_stamp(reports_root, spec_id, record)))
        external = []
        specs_dir = Path(self._specs_dir).resolve()
        for record in self._dependency_resolution.resolved.values():
            if record.spec_path.parent != specs_dir:
                try:
                    info = record.spec_path.stat()
                    external.append((str(record.spec_path), info.st_mtime_ns, info.st_size))
                except OSError:
                    external.append((str(record.spec_path), None, None))
        return (
            tuple(sorted(rationale)),
            spec_artifacts.persistence_stamp(Path(self._specs_dir)),
            tuple(sorted(external)),
        )

    def get_all_frontmatter(self) -> list[dict]:
        """Return all frontmatter dicts, checking mtime for staleness."""
        self._refresh_dependency_cache()
        with self._lock:
            return self._get_all_frontmatter_locked()

    def _get_all_frontmatter_locked(self) -> list[dict]:
        start = time.monotonic()
        signature = self._corpus_signature()
        dir_m = self._services.metrics().measure(
            "cache.directory_stat", lambda: os.stat(self._specs_dir).st_mtime
        )
        if dir_m != self._dir_mtime:
            self._services.metrics().measure("cache.reconcile", lambda: self._reconcile(dir_m))

        def _scan_entries() -> list[os.DirEntry]:
            with os.scandir(self._specs_dir) as iterator:
                return list(iterator)

        entries = self._services.metrics().measure("cache.directory_scandir", _scan_entries)
        for de in entries:
            if not de.name.endswith(".md"):
                continue
            path = Path(de.path)
            mtime = de.stat().st_mtime
            # Find existing entry by path
            entry = self._entry_by_path(path)
            if entry is None:
                # New file appeared between reconcile and scandir
                self._load_entry(path, mtime)
            elif entry.mtime != mtime:
                # File changed — re-parse
                self._reload_entry(entry, mtime)

        # Return copies with internal keys stripped, plus observable readiness
        # and admission evidence. Stored lifecycle status remains untouched.
        # SPEC-303 R7: read every spec's durable status in one query rather than
        # one connection per spec, which was 88% of this method's cost.
        states = self._durable_states(
            [str(e.frontmatter.get("id")) for e in self._entries.values() if e.frontmatter.get("id")]
        )
        self._activity_inputs = getattr(states, "activity_inputs", {})
        public = self._services.metrics().measure(
            "cache.frontmatter_public_assembly",
            lambda: [
                self._public_fm(e.frontmatter, e.mtime, states=states)
                for e in self._entries.values()
            ],
        )
        by_id = {str(item.get("id")): item for item in public if item.get("id")}
        dependency_ids = {
            str(dep)
            for item in public
            for dep in (item.get("after") or [])
            if dep
        }
        self._dependency_resolution = self._services.metrics().measure(
            "cache.dependency_resolution",
            lambda: self._dependency_resolver.resolve(
                dependency_ids,
                local_specs=by_id,
            ),
        )
        # Resolving may discover external files included by _explanation_stamp.
        # Bind this pass to those resolved inputs, not its pre-resolution stamp.
        signature = self._corpus_signature()
        admission_specs = self._dependency_resolution.combined_specs(by_id)
        help_text = self._services.registry_help()
        metadata_policy = spec_metadata_policy_for_specs_dir(Path(self._specs_dir))
        self._metadata_policy = metadata_policy
        try:
            from lifecycle import derive_admission
        except ImportError:
            derive_admission = None
        if derive_admission is not None:
            _reports_wip_dir = spec_artifacts.reports_root_for_spec_path(
                Path(self._specs_dir) / "placeholder.md"
            ) / "_wip"

            admissions: dict[str, tuple] = {}  # SPEC-359: id -> (displayed AdmissionResult, hold detail)

            def _derive_admission() -> None:
                for item in public:
                    if item.get("status") in {"done", "superseded", "closed", "active", "retired"}:
                        continue
                    body = self.get_body(str(item.get("id")), purpose="corpus") or ""
                    admission = derive_admission(
                        item,
                        body,
                        admission_specs,
                        self._dependency_resolution.errors,
                        spec_metadata_policy=metadata_policy,
                    )
                    hold_detail = None
                    item["readiness"] = admission.readiness.level.value
                    item["readiness_evidence"] = list(admission.readiness.findings)
                    item["readiness_dimensions"] = [
                        {
                            "name": dimension.name,
                            "result": dimension.level.value,
                            "evidence": list(dimension.evidence),
                        }
                        for dimension in admission.readiness.dimensions
                    ]
                    item["run_state"] = admission.state
                    item["run_state_reason"] = admission.reason
                    if item.get("status") == "in_progress":
                        # SPEC-294 R3: a completed, verified candidate held
                        # pre-merge for deployment authorization is a
                        # distinct derived run state -- never blocked, never
                        # done. Read-only projection of the integration
                        # queue's own durable evidence; never the merge gate
                        # itself (that is check_candidate_authorization at
                        # merge time).
                        hold_detail = deployment_tiers.pending_authorization_hold_detail(
                            _reports_wip_dir, str(item.get("id"))
                        )
                        held = hold_detail["held"]
                        reason, candidate_sha = hold_detail["reason"], hold_detail["candidate_sha"]
                        if held:
                            item["run_state"] = "awaiting_authorization"
                            item["run_state_reason"] = reason
                            admission = lifecycle.apply_authorization_overlay(admission, hold_detail)
                            # SPEC-294-001-001 R2: read-only surface of the
                            # persisted candidate SHA (R1) for the approve
                            # control's prefill (R3). Never authoritative --
                            # the merge gate re-checks the live ref itself.
                            item["run_state_candidate_sha"] = candidate_sha
                    admissions[str(item.get("id"))] = (admission, hold_detail)
                    item["_help"] = dict(help_text)

            def _derive_and_explain() -> None:
                _derive_admission()
                # SPEC-359: describe the results just derived, in the same pass and
                # under the same span, so it never adds a request-time derivation.
                self._project_explanations(public, states, admissions, admission_specs, signature)

            self._services.metrics().measure("cache.admission_derivation", _derive_and_explain)
        # SPEC-303 R6: memoize the finished projection against the signature of
        # the inputs it came from, so a single-spec fetch can reuse it.
        progress = getattr(states, 'terminal_projections', {})
        for item in public:
            if str(item.get('id')) in progress:
                item['terminal_projection'] = progress[str(item['id'])]
        # SPEC252: the classifier consumes the exact shared pass result. Only
        # live presentation exposes peer data; static export intentionally omits it.
        self._qualified_graph = {'nodes': [], 'edges': [], 'chips': {}}
        if getattr(self, '_include_qualified_presentation', True):
            _, _, qualified = self._pass_context(signature, public)
            self._qualified_graph = self._services.qualified_dependencies(public, getattr(self, '_qualified_display', qualified), self._dependency_resolver)
        for item in public:
            item.pop('_qualified_dependencies', None)
            if item.get('id') in self._qualified_graph['chips']:
                item['_qualified_dependencies'] = self._qualified_graph['chips'][item['id']]
        # SPEC264: decorate this already-derived full corpus once. Never feed
        # child tallies back into lifecycle/admission or persist them as truth.
        hierarchy = self._services.hierarchy(public)
        for item in public:
            item.pop('_hierarchy', None)  # authored data cannot impersonate this projection
            if isinstance(item.get('id'), str) and item['id'] in hierarchy:
                item['_hierarchy'] = hierarchy[item['id']]
        _project_superseded_by(public)
        self._projection = {
            str(item.get("id")): item for item in public if item.get("id")
        }
        self._projection_signature = signature
        self._services.metrics().record("cache.frontmatter", time.monotonic() - start)
        return [self._with_activity(item) for item in public]

    @staticmethod
    def _admission_settings(specs_dir: Path) -> tuple[int, str]:
        """`parallel_admission` defaults from the project's config, as the `admission` command reads them."""
        config = specs_dir.parent / "config.yaml"
        configured: dict = {}
        try:
            for document in yaml.safe_load_all(config.read_text(encoding="utf-8")):
                if isinstance(document, dict):
                    configured.update(document.get("parallel_admission") or {})
        except (OSError, yaml.YAMLError, AttributeError, TypeError):
            configured = {}
        limit = configured.get("worker_limit", 1)
        policy = configured.get("missing_touches_policy", "exclusive")
        return (limit if isinstance(limit, int) and limit >= 0 else 1,
                policy if policy in ("exclusive", "allow") else "exclusive")

    def _pass_context(self, signature: tuple, public: list[dict]) -> tuple:
        """SPEC-359 R6: one batched Git snapshot and one parallel-admission pass per refresh signature.

        Reused by every later request under the same signature (so a detail
        fetch spawns nothing); recomputed when any stamped input changes.
        """
        memo = self._pass_memo
        if memo is not None and memo[0] == signature:
            return memo[1], memo[2], memo[3]
        specs_dir = Path(self._specs_dir)
        snapshot = spec_artifacts.collect_persistence_snapshot(specs_dir)
        parallel: dict = {}
        qualified: dict = {}
        try:
            from parallel_executor import parallel_admission_decisions
            worker_limit, policy = self._admission_settings(specs_dir)
            parallel, qualified = parallel_admission_decisions(
                {str(item["id"]): item for item in public if item.get("id")},
                self._dependency_resolver, worker_limit=worker_limit, missing_touches_policy=policy,
                spec_metadata_policy=getattr(self, "_metadata_policy", None),
            )
        except Exception:
            log.exception("parallel admission evidence unavailable; explanations omit it")
        # Grouping records are deliberately excluded from the planner. Their
        # declared prerequisites still have a read-only presentation; resolve
        # only absent consumer results, once inside this same memoized pass.
        self._qualified_display = dict(qualified)
        for item in (public if getattr(self, '_include_qualified_presentation', True) else ()):
            sid = str(item.get('id') or '')
            requirements, parse_error = parse_requires_specs(item)
            if sid and sid not in self._qualified_display and (requirements or parse_error):
                resolution = self._dependency_resolver.resolve_qualified(sid, requirements, parse_error=parse_error)
                self._qualified_display[sid] = {'statuses': dict(resolution.statuses),
                                  'errors': dict(resolution.errors), 'details': dict(resolution.details)}
        self._pass_memo = (signature, snapshot, parallel, qualified)
        return snapshot, parallel, qualified

    def _rationale_for(self, spec_id: str, entry: CacheEntry, reports_root: Path) -> Optional[dict]:
        """Resolve one spec's rationale record, memoized by the stamps of the files it read."""
        kind, data = entry.rationale
        record = data.get("record") if kind == "present" and isinstance(data, dict) else None
        key = (entry.mtime, spec_artifacts.rationale_stamp(reports_root, spec_id, record))
        cached = self._rationale_memo.get(spec_id)
        if cached is not None and cached[0] == key:
            return cached[1]
        result = spec_artifacts.resolve_state_rationale(entry.frontmatter, entry.rationale, reports_root)
        self._rationale_memo[spec_id] = (key, result)
        return result

    def _project_explanations(
        self, public: list[dict], states: Optional[dict], admissions: dict,
        admission_specs: dict, signature: tuple,
    ) -> None:
        """SPEC-359: derive every spec's run-state explanation from this pass's own results.

        Read-only: no artifact write, status transition or merge decision. A
        failure while explaining one spec yields that spec's unavailable
        explanation and never disturbs the rest of the board.
        """
        specs_dir = Path(self._specs_dir)
        reports_root, specs_prefix = spec_artifacts.explanation_layout(specs_dir)
        snapshot, parallel, qualified = self._pass_context(signature, public)
        now = self._services.now()
        explanations: dict[str, dict] = {}
        recompose: dict[str, tuple[dict, dict]] = {}
        for item in public:
            spec_id = str(item.get("id") or "")
            entry = self._entries.get(spec_id)
            if not spec_id or entry is None:
                continue
            try:
                admission, hold = admissions.get(spec_id, (None, None))
                # The one shared composer (spec_artifacts): the CLI calls the same function.
                kwargs = dict(
                    file_frontmatter=entry.frontmatter, rationale_parsed=entry.rationale,
                    mtime=entry.mtime, path=entry.path,
                    durable_state=states.get(spec_id) if states else None,
                    admission=admission, hold=hold, admission_specs=admission_specs,
                    dependency_errors=self._dependency_resolution.errors,
                    parallel_decision=parallel.get(spec_id), qualified=qualified.get(spec_id),
                    snapshot=snapshot, reports_root=reports_root, specs_prefix=specs_prefix,
                    rationale=self._rationale_for(spec_id, entry, reports_root), now=now,
                )
                explanation = spec_artifacts.compose_run_state_explanation(item, **kwargs)
                if item.get("status") == "in_progress":
                    recompose[spec_id] = (dict(item), kwargs)
            except Exception as exc:
                log.exception("run-state explanation failed for %s", spec_id)
                explanation = lifecycle.unavailable_run_state_explanation(
                    spec_id, str(item.get("status", "")), f"explanation derivation failed: {type(exc).__name__}",
                )
            explanations[spec_id] = explanation
            item["run_state_summary"] = lifecycle.run_state_summary(explanation)
        self._explanations = explanations
        self._recompose = recompose

    def _durable_states(self, spec_ids: list[str]) -> Optional[dict]:
        """Batch-read durable status, or None when there is no store."""
        if self._status_store is None or not spec_ids:
            return None
        batch = getattr(self._status_store, "get_board_states", None) or getattr(self._status_store, "get_states", None)
        if batch is None:  # a store predating SPEC-303 still works, just slower
            return None
        return batch(spec_ids)

    def get_body(self, spec_id: str, *, purpose: str = "selected") -> Optional[str]:
        """Return body markdown for a spec, loading lazily."""
        with self._lock:
            return self._get_body_locked(spec_id, purpose=purpose)

    def _get_body_locked(self, spec_id: str, *, purpose: str = "selected") -> Optional[str]:
        entry = self._entries.get(spec_id)
        if entry is None:
            return None
        mtime = os.stat(entry.path).st_mtime
        if entry.mtime != mtime:
            self._reload_entry(entry, mtime)
        scope = "corpus" if purpose == "corpus" else "selected"
        if entry.body_md is None:
            entry.body_md = self._services.metrics().measure_many(
                ("cache.body_load", f"cache.{scope}_body_read"),
                lambda: self._read_body(entry.path),
            )
        else:
            self._services.metrics().measure(f"cache.{scope}_body_hit", lambda: entry.body_md)
        return entry.body_md

    def get_path(self, spec_id: str) -> Optional[Path]:
        """Return the source file path for a spec."""
        with self._lock:
            self.get_all_frontmatter()
            entry = self._entries.get(spec_id)
            return entry.path if entry else None

    def search(self, q: str) -> list[dict]:
        """Compatibility list response; omitted facets mean All."""
        return self.search_metadata(q)["results"]

    def search_metadata(self, q: str, filters=None, *, offset=0, limit=None) -> dict:
        with self._lock:
            return self._search_locked(q, filters, offset=offset, limit=limit)

    def _search_locked(self, q: str, filters=None, *, offset=0, limit=None) -> dict:
        # Search needs fresh source fields and effective status, not the board's
        # unrelated readiness/explanation projections. Keep that work out of
        # every search while applying the same read-only status authority rule.
        dir_m = os.stat(self._specs_dir).st_mtime
        if dir_m != self._dir_mtime:
            self._reconcile(dir_m)
        with os.scandir(self._specs_dir) as entries:
            for de in entries:
                if not de.name.endswith(".md"):
                    continue
                path = _search_path(de.path)
                mtime = de.stat().st_mtime
                entry = self._entry_by_path(path)
                if entry is None:
                    self._load_entry(path, mtime, retain_body=True)
                elif entry.mtime != mtime:
                    self._reload_entry(entry, mtime, retain_body=True)
                elif entry.body_md is None:
                    entry.body_md = self._read_body(path)

        db_path = getattr(self._status_store, "db_path", None)
        states = (
            status_store_module.read_durable_states_readonly(db_path, self._entries)
            if db_path is not None else self._durable_states(list(self._entries))
        ) or {}

        project = self._search_project_code
        if project is None:
            project = self._services.project_code(self._specs_dir)
        now = self._search_archive_observed_at if self._search_archive_observed_at is not None else time.time()
        effective_filters = {**(filters or {}), "project": project, "archive_observed_at": now}
        records = []
        for entry in self._entries.values():
            fm = entry.frontmatter
            status = status_store_module.effective_status_view(
                str(fm.get("status", "draft")), states.get(fm.get("id")),
                entry.mtime, entry.path,
            )["effective"]
            records.append({"id": fm.get("id", ""), "title": fm.get("_title", ""),
                            "body": entry.body_md or "", "status": status,
                            "type": fm.get("type", "feature"), "tags": fm.get("tags") or [],
                            "version": fm.get("version"),
                            "archived": status == "done" and bool(entry.mtime) and now - entry.mtime > 14 * 86400})
        return board_search.search_records(records, q, effective_filters, offset=offset, limit=limit)

    def update_status(
        self, spec_id: str, status: str, *, reason: str | None = None,
        reconsider_when: str | None = None,
        state_evidence: list[dict] | None = None,
        status_only_authority: dict | None = None,
        closure: dict | None = None, lift_evidence: str | None = None,
        superseded_by=None,
    ) -> list[str]:
        """Write new status to spec frontmatter and the durable checkpoint store.

        SPEC-291 R3: this is a board-manual move, so a judgment transition
        (``lifecycle.is_judgment_transition``) requires a non-empty ``reason``;
        the refusal happens before any write, mirroring every other refusal
        gate in this method. A ``status-transition`` artifact is written for
        every successful transition, whether or not a durable store is
        configured, so no deployment mode is left without R3's durable trace.

        SPEC-357: the same transition upserts the spec's ``## State
        rationale`` section when ``reconsider_when`` is supplied for a
        ``draft``/``planned``/``blocked`` target. When it is omitted (this
        UI does not send it yet), the durable status-transition artifact is
        still written but the section is left untouched; a reader querying
        it afterwards sees ``lifecycle.evidence_quality_label`` return
        ``stale`` (never a false ``current``) until SPEC-358 teaches this
        endpoint to supply the field.
        """
        with self._lock:
            return self._update_status_locked(
                spec_id, status, reason=reason, reconsider_when=reconsider_when,
                state_evidence=state_evidence, status_only_authority=status_only_authority,
                closure=closure, lift_evidence=lift_evidence, superseded_by=superseded_by,
            )

    def _update_status_locked(
        self, spec_id: str, status: str, *, reason: str | None = None,
        reconsider_when: str | None = None,
        state_evidence: list[dict] | None = None,
        status_only_authority: dict | None = None,
        closure: dict | None = None, lift_evidence: str | None = None,
        superseded_by=None,
    ) -> list[str]:
        entry = self._entries.get(spec_id)
        if entry is None:
            raise KeyError(f"spec not found: {spec_id}")
        # SPEC-NS-KIT-352 R7: shape and status are checked before any write (400 on refusal);
        # target resolution stays with the validator.
        pointer = None
        if superseded_by is not None:
            from spec_frontmatter import (parse_superseded_by_value, superseded_by_allowed,
                                          superseded_by_frontmatter_value, superseded_by_payload)
            pointer = parse_superseded_by_value(superseded_by)
            if not superseded_by_allowed(entry.frontmatter, status):
                raise ValueError(f"superseded_by is recorded only on a transition to superseded, not {status!r}")
            if pointer.error is not None:
                raise ValueError(pointer.error)
            pointer_value = superseded_by_frontmatter_value(pointer.targets)
        current_status = self._effective_status(entry.frontmatter, entry.mtime)
        latest_closure = (self._status_store.latest_closure(spec_id) if self._status_store is not None
                          else spec_artifacts.latest_closure_record(spec_artifacts.reports_root_for_spec_path(entry.path), spec_id))
        lifecycle.validate_closure_transition(current_status, status, closure=closure,
            latest_closure=latest_closure, lift_evidence=lift_evidence, reason=reason)
        warnings: list[str] = []
        delivery = {}
        reason_text = status_transition.gate_status_write(
            entry.frontmatter, status, reason=reason, specs_dir=self._specs_dir,
            canonical_dir=self._services.canonical_root(), warnings=warnings,
            store=self._status_store, status_only_authority=status_only_authority, delivery_metadata=delivery,
            record_refusal=lambda message: self._record_transfer_refusal(entry, message),
        )

        if self._status_store is not None:
            self._status_store.transition_commit_backed(
                entry.path, status, run_id=delivery.get("delivery_run_id") or f"board-{spec_id}-{uuid4().hex[:8]}",
                source="board", reason=reason_text,
                reconsider_when=reconsider_when, closure=closure, lift_evidence=lift_evidence,
                state_rationale_evidence=state_evidence or (),
                extra_payload={"delivery": delivery, **({"status_only_authority": status_only_authority} if status_only_authority else {}),
                               **({"terminal_decision_id": delivery["terminal_decision_id"]} if "terminal_decision_id" in delivery else {})},
                superseded_by=pointer,
            )
            # The store atomically persists delivery/authority and rationale too.
            # Reload them before advancing the cache stamp or memoized API reads
            # would retain stale frontmatter at the new file mtime indefinitely.
            self._reload_entry(entry, os.stat(entry.path).st_mtime, retain_body=True)
            self._clear_transfer_refusal(entry)
            return warnings

        delivery = lifecycle.retain_status_only_authority(entry.path, delivery, actor="board")
        spec_artifacts.write_status_transition_artifact(
            spec_artifacts.reports_root_for_spec_path(entry.path), spec_id,
            from_status=current_status, to_status=status,
            actor="board", reason=reason_text, run_id=None,
            spec_path=entry.path, expected_status=current_status,
            reconsider_when=reconsider_when, closure=closure, lift_evidence=lift_evidence,
            state_rationale_evidence=state_evidence or (),
            superseded_by=superseded_by_payload(pointer.targets) if pointer is not None else None,
        )
        if pointer is not None:
            # SPEC-NS-KIT-352 R7: superseded (or retired) never carries delivery or closure, so the
            # pointer and the status share this one frontmatter write.
            from spec_frontmatter import write_spec_frontmatter
            write_spec_frontmatter(entry.path, lambda fm: {**fm, "status": status, "superseded_by": pointer_value})
            entry.frontmatter.update(status=status, superseded_by=pointer_value)
            entry.mtime = os.stat(entry.path).st_mtime
        elif delivery or closure:
            from spec_frontmatter import write_spec_frontmatter
            write_spec_frontmatter(entry.path, lambda fm: {**fm, "status": status, "delivery": delivery,
                **({"closure": closure} if status == "closed" else {})})
            entry.frontmatter.update(status=status, delivery=delivery, **({"closure": closure} if status == "closed" else {}))
            entry.mtime = os.stat(entry.path).st_mtime
        else:
            self._update_status_file(entry, status)
        self._clear_transfer_refusal(entry)
        return warnings

    def get_artifacts(self, spec_id: str) -> list[dict]:
        """Return the SPEC-291 artifact index entries for one spec (R5)."""
        with self._lock:
            entry = self._entries.get(spec_id)
            if entry is None:
                raise KeyError(f"spec not found: {spec_id}")
            path = entry.path
        return spec_artifacts.read_index(
            spec_artifacts.reports_root_for_spec_path(path), spec_id
        )

    def _artifact_reports_root(self, spec_id: str) -> Path:
        with self._lock:
            entry = self._entries.get(spec_id)
            if entry is None:
                raise KeyError(f"spec not found: {spec_id}")
            path = entry.path
        return spec_artifacts.reports_root_for_spec_path(path)

    def get_artifact_index(self, spec_id: str) -> tuple[str, list[dict], str]:
        """SPEC-360 R2: ``(state, entries, detail)`` for one spec's artifact index.

        ``state`` distinguishes missing, invalid, unavailable, empty and available
        rather than collapsing them to a silent empty list; no artifact content is read.
        """
        return spec_artifacts.read_index_state(self._artifact_reports_root(spec_id), spec_id)

    def read_artifact(self, spec_id: str, key: object) -> dict:
        """SPEC-360 R4: one bounded preview of an exact key in *this spec's* index."""
        return spec_artifacts.read_indexed_artifact(self._artifact_reports_root(spec_id), spec_id, key)

    def record_deployment_authorization(
        self, spec_id: str, *, actor: str, sha: str, environment: str,
    ) -> dict:
        """SPEC-294 R1/R4 (Q1/Q2): the board UI approve entrypoint.

        The board process is the same single durable-writer boundary already
        used by ``update_status``/``get_artifacts`` above -- this adds no new
        writer, dispatch path, or lifecycle owner (R6, NFR-001 I2). It calls
        the exact same ``spec_artifacts.write_artifact`` path every other
        SPEC-291 artifact uses (via ``deployment_tiers.record_authorization``),
        with ``actor`` carried as data identifying the human who approved --
        never a git identity. An agent-identified actor or a malformed SHA is
        refused before anything is written (``AuthorizationRefused``).
        """
        entry = self._entries.get(spec_id)
        if entry is None:
            raise KeyError(f"spec not found: {spec_id}")
        return deployment_tiers.record_authorization(
            spec_artifacts.reports_root_for_spec_path(entry.path), spec_id,
            actor=actor, sha=sha, environment=environment,
        )

    def _update_status_file(self, entry: CacheEntry, status: str) -> None:
        """Legacy file-backed status write used when no durable store is configured."""
        text = entry.path.read_text(encoding="utf-8")

        # Split on --- delimiters
        parts = text.split("---", 2)
        if len(parts) < 3:
            raise ValueError(f"malformed frontmatter in {entry.path}")

        # parts[0] = "" (before first ---), parts[1] = fm text, parts[2] = body
        fm_block = parts[1]
        body_block = parts[2]

        new_fm = re.sub(
            r"^status:.*$",
            f"status: {status}",
            fm_block,
            flags=re.MULTILINE,
        )
        new_content = "---" + new_fm + "---" + body_block

        tmp = entry.path.with_suffix(".md.tmp")
        tmp.write_text(new_content, encoding="utf-8")
        os.replace(tmp, entry.path)

        # Sync mtime into cache — no re-read needed
        entry.mtime = os.stat(entry.path).st_mtime
        entry.frontmatter["status"] = status
        # Invalidate body so next get_body re-reads (body unchanged but mtime changed)
        # Actually body is unchanged; we just keep it to avoid unnecessary disk I/O.
        # But our mtime comparison would re-read on next call — preserve body.
        # We already updated mtime above, so body is still valid.

    def _write_scalar_field(self, entry: CacheEntry, key: str, value: str | None) -> None:
        """Upsert (``value`` given) or remove (``value`` is ``None``) one
        top-level scalar frontmatter field, leaving every other line
        byte-for-byte unchanged. No-ops if the requested state already holds.
        """
        text = entry.path.read_text(encoding="utf-8")
        parts = text.split("---", 2)
        if len(parts) < 3:
            raise ValueError(f"malformed frontmatter in {entry.path}")
        fm_block, body_block = parts[1], parts[2]

        rendered = None if value is None else _render_scalar_field_line(key, value)
        new_fm = _upsert_or_remove_field_line(fm_block, key, rendered)
        if new_fm == fm_block:
            return

        new_content = "---" + new_fm + "---" + body_block
        tmp = entry.path.with_suffix(".md.tmp")
        tmp.write_text(new_content, encoding="utf-8")
        os.replace(tmp, entry.path)

        entry.mtime = os.stat(entry.path).st_mtime
        if value is None:
            entry.frontmatter.pop(key, None)
        else:
            entry.frontmatter[key] = value

    def _record_transfer_refusal(self, entry: CacheEntry, reason: str) -> None:
        """Persist a status-transfer refusal reason (SPEC-290 R1/R6).

        Best-effort: a failure to persist this advisory record must never
        turn a legitimate refusal response into a 500.
        """
        text = _sanitize_transfer_refusal_text(reason)
        if not text:
            return
        try:
            self._write_scalar_field(entry, TRANSFER_REFUSAL_FIELD, text)
        except (OSError, ValueError):
            pass

    def _clear_transfer_refusal(self, entry: CacheEntry) -> None:
        """Clear a persisted refusal after a successful status write (R2)."""
        if not entry.frontmatter.get(TRANSFER_REFUSAL_FIELD):
            return
        try:
            self._write_scalar_field(entry, TRANSFER_REFUSAL_FIELD, None)
        except (OSError, ValueError):
            pass

    def set_transfer_refusal(self, spec_id: str, reason: str) -> None:
        """Public entry point for client-pre-check / network-failure refusals
        that never reach ``update_status`` (R1 client-side path, R6)."""
        with self._lock:
            entry = self._entries.get(spec_id)
            if entry is None:
                raise KeyError(f"spec not found: {spec_id}")
            self._record_transfer_refusal(entry, reason)

    def clear_transfer_refusal(self, spec_id: str) -> None:
        """Public entry point for the panel's manual dismiss control (R3)."""
        with self._lock:
            entry = self._entries.get(spec_id)
            if entry is None:
                raise KeyError(f"spec not found: {spec_id}")
            self._clear_transfer_refusal(entry)

    def force_refresh(self) -> None:
        """Wipe cache and re-warm all frontmatter from disk."""
        with self._lock:
            self._entries.clear()
            self._entries_by_path.clear()
            self._dir_mtime = 0.0
            self._invalidate_projection()
            self._dependency_resolver.invalidate()
            self.warm()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _reconcile(self, dir_m: float) -> None:
        """Add new files and remove deleted ones when dir mtime changed."""
        self._dir_mtime = dir_m
        on_disk: set[Path] = set()
        with os.scandir(self._specs_dir) as entries:
            for de in entries:
                if de.name.endswith(".md"):
                    on_disk.add(Path(de.path))

        # Remove entries whose files were deleted
        to_remove = [sid for sid, e in self._entries.items() if e.path not in on_disk]
        for sid in to_remove:
            self._entries_by_path.pop(self._entries[sid].path, None)
            del self._entries[sid]

        # New files will be picked up by the scandir loop in get_all_frontmatter

    def _entry_by_path(self, path: Path) -> Optional[CacheEntry]:
        return self._entries_by_path.get(path)

    def _load_entry(self, path: Path, mtime: float, *, retain_body: bool = False) -> None:
        """Parse a spec file and store it in cache."""
        fm, body = self._services.parse_spec(path)
        spec_id = fm.get("id")
        if not spec_id:
            return  # Skip files without an id field
        entry = CacheEntry(
            path=path, mtime=mtime, frontmatter=fm, body_md=body if retain_body else None,
            rationale=spec_artifacts.parse_rationale_section(body),
        )
        # Search can reuse the body it just parsed; ordinary Tier 1 warm stays lazy.
        previous = self._entries.get(spec_id)
        if previous is not None:
            self._entries_by_path.pop(previous.path, None)
        self._entries[spec_id] = entry
        self._entries_by_path[path] = entry
        self._invalidate_projection()

    def _reload_entry(self, entry: CacheEntry, mtime: float, *, retain_body: bool = False) -> None:
        """Re-parse a changed file in-place."""
        fm, body = self._services.parse_spec(entry.path)
        new_id = fm.get("id")
        old_id = entry.frontmatter.get("id")
        entry.mtime = mtime
        entry.frontmatter = fm
        entry.rationale = spec_artifacts.parse_rationale_section(body)
        entry.body_md = body if retain_body else None
        self._invalidate_projection()
        if new_id and new_id != old_id:
            # ID changed — re-key
            if old_id in self._entries:
                del self._entries[old_id]
            if new_id:
                previous = self._entries.get(new_id)
                if previous is not None and previous is not entry:
                    self._entries_by_path.pop(previous.path, None)
                self._entries[new_id] = entry

    def _read_body(self, path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        parts = text.split("---", 2)
        if len(parts) < 3:
            return ""
        return parts[2].lstrip("\n")

    def _public_fm(self, fm: dict, mtime: float = 0.0, *, states: Optional[dict] = None) -> dict:
        """Return frontmatter dict without internal _body key, plus _mtime."""
        out = {k: v for k, v in fm.items() if k != "_body"}
        out["status"] = self._effective_status(fm, mtime, states=states)
        if out["status"] == "closed":
            state = (states.get(fm.get("id")) if states is not None else
                     self._status_store.get_state(fm["id"]) if self._status_store is not None else None)
            closure = ((state.get("payload") or {}).get("closure") if state else
                       spec_artifacts.latest_closure_record(spec_artifacts.reports_root_for_spec_path(self._entries[fm["id"]].path), fm["id"]))
            out["closure"] = closure
        declaration = fm.get("release_handoff")
        if isinstance(declaration, dict) and declaration.get("impact") == "required":
            artifact = self._services.release_handoffs() / f"{fm.get('id', '')}.json"
            try:
                out["release_handoff_state"] = json.loads(artifact.read_text()).get("status", "missing")
            except (OSError, json.JSONDecodeError):
                out["release_handoff_state"] = "missing"
        if mtime:
            out["_mtime"] = mtime
        return out

    def status_sync(self) -> dict:
        """SPEC-332 R2: every spec's effective-vs-file status, one batch read.

        Runs through the same reconcile path as /api/specs, so a stale
        non-terminal row is repaired here too; what remains afterwards is a
        genuine divergence and is reported with its reason. Read-only beyond
        that repair; never writes a terminal status.
        """
        self.get_all_frontmatter()
        entries = list(self._entries.values())
        states = self._durable_states(
            [str(e.frontmatter.get("id")) for e in entries if e.frontmatter.get("id")]
        )
        projections = getattr(states, 'terminal_projections', {})
        mismatches = []
        for entry in entries:
            spec_id = entry.frontmatter.get("id")
            if not spec_id:
                continue
            file_status = str(entry.frontmatter.get("status", "draft"))
            effective = self._effective_status(entry.frontmatter, entry.mtime, states=states)
            state = states.get(str(spec_id)) if states else None
            found = status_store_module.classify_status_sync(
                file_status, state, entry.mtime, entry.path
            )
            if effective != file_status or found is not None:
                mismatches.append({
                    "id": str(spec_id),
                    "frontmatter": file_status,
                    "durable": (found or {}).get("durable", (state or {}).get("status")),
                    "effective": effective,
                    "reason": (found or {}).get("reason", status_store_module.SYNC_DURABLE_STALE_BEHIND),
                    **({"recovery_action": found["recovery_action"]} if (found or {}).get("recovery_action") else {}),
                    "spec_path": str(entry.path),
                })
        return {"checked": len(entries), "mismatches": mismatches,
                **({'terminal_projections': projections} if projections else {})}

    def _effective_status(
        self, fm: dict, file_mtime: float = 0.0, *, states: Optional[dict] = None
    ) -> str:
        spec_id = fm.get("id")
        file_status = str(fm.get("status", "draft"))
        if self._status_store is not None and spec_id:
            # SPEC-303 R7: `states` is one batch read for the whole corpus;
            # without it this falls back to the per-spec query.
            state = (
                states.get(spec_id) if states is not None
                else self._status_store.get_state(spec_id)
            )
            if state and state.get("status"):
                if status_store_module.should_reconcile_frontmatter_status(file_status, state, file_mtime, self._entries[spec_id].path):
                    self._status_store.update_state(
                        spec_id,
                        file_status,
                        source="frontmatter-reconcile",
                        note="newer frontmatter status repaired stale durable status",
                        payload={
                            **(state.get("payload") or {}),
                            "file_mtime": file_mtime,
                            "spec_path": str(self._entries[spec_id].path.resolve()),
                            "canonical_spec_path": str(self._entries[spec_id].path.resolve()),
                            **({"previous_spec_path": state["payload"]["spec_path"]}
                               if (state.get("payload") or {}).get("spec_path")
                               and state["payload"]["spec_path"] != str(self._entries[spec_id].path.resolve())
                               else {}),
                        },
                    )
                    return file_status
                return str(state["status"])
        return file_status

class ExportSpecCache(SpecCache):
    """One-shot static snapshot using the existing read-only status authority.

    Never instantiate/migrate a StatusStore or reconcile its checkpoints while
    exporting. The canonical status-view function makes the same display choice
    as the live cache; all hierarchy data is then derived by the same pass.
    """
    _include_qualified_presentation = False

    def __init__(self, specs_dir: Path, *, services: ServiceContext, archive_observed_at=None) -> None:
        super().__init__(specs_dir, services=services, archive_observed_at=archive_observed_at)
        self._export_status_path = status_store_module.default_db_path_for_specs_dir(specs_dir)

    def _durable_states(self, spec_ids: list[str]) -> dict:
        return status_store_module.read_durable_states_readonly(self._export_status_path, spec_ids)

    def _effective_status(self, fm: dict, file_mtime: float = 0.0, *, states: Optional[dict] = None) -> str:
        spec_id = fm.get('id')
        snapshot = states if states is not None else self._durable_states([spec_id])
        entry = self._entries.get(spec_id)
        return status_store_module.effective_status_view(
            str(fm.get('status', 'draft')), snapshot.get(spec_id), file_mtime,
            entry.path if entry else None,
        )['effective']

def _parse_spec_file(path: Path) -> tuple[dict, str]:
    """Parse YAML frontmatter and body from a spec file.

    Returns (frontmatter_dict, body_str). frontmatter_dict contains _title
    extracted from the first H1 in body. Does NOT store _body in the dict.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, ""

    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text

    fm_text = parts[1]
    body = parts[2].lstrip("\n")

    try:
        _loaded = yaml.safe_load(fm_text)
        fm = _loaded if isinstance(_loaded, dict) else {}
    except yaml.YAMLError:
        fm = {}

    # Extract title from first H1 in body
    for line in body.splitlines():
        if line.startswith("# "):
            fm["_title"] = line[2:].strip()
            break

    # Extract first H2 section matching common "what is this about" headings.
    # Used by the board's hover tooltip to give context without opening the spec.
    section_re = re.compile(
        r"^##\s+(Problem|Issue|Why|Background|Context|Description|Summary|Overview)\b",
        re.IGNORECASE,
    )
    in_section = False
    section_lines: list[str] = []
    for line in body.splitlines():
        if section_re.match(line):
            in_section = True
            continue
        if in_section:
            if line.startswith("## "):
                break
            section_lines.append(line)
    snippet = "\n".join(section_lines).strip()
    if snippet:
        # Strip leading bullet/quote/heading markup for cleaner tooltip text
        # Only a fence marker (3+ backticks) is stripped: removing one backtick of a
        # line-leading inline code span unpairs the rest of the snippet's spans.
        snippet = re.sub(r"(?m)^\s*(?:[#*\->]+|`{3,})\s*", "", snippet)
        snippet = re.sub(r"\s+", " ", snippet).strip()
        if snippet:
            snippet = snippet[:280]
            if snippet.count("`") % 2:
                # The cut fell inside an inline code span; drop the unclosed tail so a
                # path that was exempt inside the span is not left bare in the snippet.
                snippet = snippet[:snippet.rindex("`")].rstrip()
            if snippet:
                fm["_problem"] = snippet

    return fm, body
