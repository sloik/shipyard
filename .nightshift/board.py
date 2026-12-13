#!/usr/bin/env python3
"""
SPEC-050 — Local Web Kanban Board for Nightshift specs.

FastAPI composition and compatibility launcher. Services and presentation have explicit module boundaries.
Launch: python .nightshift/board.py [--port 7842] [--open] [--specs <path>]

Requirements: fastapi uvicorn[standard] pyyaml
"""

from __future__ import annotations

# Dependency check before anything else
try:
    import fastapi
    import uvicorn
    import yaml
except ImportError as e:
    import sys
    print(f"✗ Missing dependency: {e}")
    print("  Install: pip install fastapi uvicorn[standard] pyyaml")
    sys.exit(1)

import errno
import ipaddress
import json
import logging
import math
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional
from uuid import uuid4
from collections import defaultdict, deque

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from dependency_registry import (DependencyRegistryResolver, DependencyResolution,
    parse_requires_specs, qualified_dependency_key)
from spec_frontmatter import promotion_transition_error, spec_metadata_policy_for_specs_dir
import deployment_tiers
import lifecycle
import skill_tutorial
import spec_artifacts
import spec_id as spec_id_grammar
import board_search
from nightshift_viewer import HTML_TEMPLATE, render_static_shim
import prompt_snippets
import prompt_snippets_ui

# SPEC-332: the status-sync rule is shared with validate_specs.py; the module
# is stdlib-only managed payload, so it is always importable.
import status_store as status_store_module

try:
    from status_store import StatusStore
except Exception:
    StatusStore = None  # type: ignore[assignment]

try:
    from loop_observability import compute_from_db as compute_loop_observability
except Exception:
    compute_loop_observability = None  # type: ignore[assignment]


@lru_cache(maxsize=1)
def _registry_field_help() -> dict[str, str]:
    """Return board help directly from the canonical vocabulary registry."""
    try:
        from vocabulary import load_registry
        concepts = load_registry().get("concepts", [])
    except (ImportError, KeyError, OSError, TypeError, ValueError):
        return {}
    wanted = {
        "status", "layer", "priority", "readiness", "run_state",
        "blocker_class", "blocker_scope", "block_reason", "unblock_condition",
        "transfer_refusal",
    }
    return {
        str(concept["key"]): str(concept.get("short_help") or concept.get("definition") or "")
        for concept in concepts
        if isinstance(concept, dict) and concept.get("key") in wanted
    }


# ---------------------------------------------------------------------------
# Cache layer
# ---------------------------------------------------------------------------

# SPEC-303: resolved once at import. `Path(__file__).resolve()` walks and stats
# every path component, which is not free on a synced filesystem, and this was
# being recomputed per corpus-signature call and per spec with a release handoff.
_RELEASE_HANDOFFS_DIR = Path(__file__).resolve().parent / "release-handoffs"


class PerformanceRegistry:
    """Small process-local timing registry for the board diagnostic endpoint.

    It retains only bounded duration samples and controlled metric keys; no
    request identity, paths, payloads, or exception content enters this store.
    """

    _MAX_SAMPLES = 128
    _MIN_SAMPLES = 5

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._samples: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=self._MAX_SAMPLES)
        )
        self._errors: dict[str, int] = defaultdict(int)
        self._cancelled: dict[str, int] = defaultdict(int)
        self._updated_at: float | None = None

    def measure(self, key: str, operation) -> object:
        start = self._clock()
        try:
            result = operation()
        except Exception:
            self.record(key, self._clock() - start, error=True)
            raise
        else:
            self.record(key, self._clock() - start)
            return result

    def measure_many(self, keys: tuple[str, ...], operation) -> object:
        """Record one bounded duration under related fixed aggregate keys."""
        start = self._clock()
        try:
            result = operation()
        except Exception:
            for key in keys:
                self.record(key, self._clock() - start, error=True)
            raise
        else:
            for key in keys:
                self.record(key, self._clock() - start)
            return result

    def record(
        self, key: str, duration_s: float, *, error: bool = False, cancelled: bool = False
    ) -> None:
        # Callers select keys from the fixed allowlist below.
        if (key not in _PERFORMANCE_KEYS or type(duration_s) not in (int, float)
                or not math.isfinite(duration_s) or duration_s < 0):
            return
        if cancelled:
            self._cancelled[key] += 1
            self._updated_at = self._clock()
            return
        if error:
            self._errors[key] += 1
        else:
            self._samples[key].append(round(duration_s * 1000, 3))
        self._updated_at = self._clock()

    def summary(self) -> dict:
        metrics = {}
        for key in sorted(_PERFORMANCE_KEYS):
            values = sorted(self._samples[key])
            count = len(values)
            if not count:
                metrics[key] = {
                    "state": "cancelled" if self._cancelled[key] else "unavailable",
                    "count": 0,
                    "error_count": self._errors[key],
                    "cancelled_count": self._cancelled[key],
                }
                continue
            percentile = lambda p: values[min(count - 1, max(0, int((count - 1) * p)))]
            metrics[key] = {
                "state": "ok" if count >= self._MIN_SAMPLES else "insufficient_samples",
                "count": count, "error_count": self._errors[key],
                "cancelled_count": self._cancelled[key],
                "min_ms": values[0], "mean_ms": round(sum(values) / count, 3),
                "p50_ms": percentile(.50), "p95_ms": percentile(.95), "max_ms": values[-1],
            }
        return {"scope": "process_local", "last_updated_monotonic": self._updated_at, "metrics": metrics}


_PERFORMANCE_KEYS = frozenset({
    "startup.bootstrap", "startup.status_store", "startup.cache_warm", "startup.http_ready",
    "cache.frontmatter", "cache.reconcile", "cache.body_load",
    "cache.directory_stat", "cache.directory_scandir", "cache.frontmatter_public_assembly",
    "cache.dependency_resolution", "cache.admission_derivation",
    "cache.corpus_body_read", "cache.corpus_body_hit",
    "cache.selected_body_read", "cache.selected_body_hit",
    "server.selected_response_serialization",
    "route.health.2xx", "route.specs.2xx", "route.graph.2xx", "route.refresh.2xx",
    "route.spec.2xx", "route.allowed.error",
    "browser.initial_board_ready", "browser.poll_unchanged", "browser.poll_diff",
    "browser.poll_full", "browser.spec_panel_ready", "browser.graph_ready",
    "browser.graph_fetch", "browser.graph_json_decode", "browser.graph_prepare",
    "browser.graph_first_paint",
    "browser.panel_fetch", "browser.panel_json_decode", "browser.panel_markdown_parse",
    "browser.panel_dom_mutation", "browser.panel_title_controls_paint",
    "browser.panel_body_paint", "browser.panel_cancelled",
})
performance_registry = PerformanceRegistry()


# SPEC-290 / SPEC-417-003: the transfer-refusal helpers and the status-write gates live in the
# FastAPI-free status_transition.py so `board_ctl.py transition` runs the identical code.
import status_transition
from status_transition import (
    TRANSFER_REFUSAL_FIELD,
    render_scalar_field_line as _render_scalar_field_line,
    sanitize_transfer_refusal_text as _sanitize_transfer_refusal_text,
    upsert_or_remove_field_line as _upsert_or_remove_field_line,
)






def parent_contract_hierarchy(public: list[dict]) -> dict[str, dict]:
    """Presentation only, over the existing full effective-status projection.

    `type: main` is the existing non-executable product/container contract
    classification. A feature with children is still a feature. Only each
    child's declared `parent` supplies a direct edge; IDs, titles, dependency
    edges and a parent's informal children list never invent membership.
    One identity map and one edge pass serve every card/detail/export.
    """
    by_id = {item['id']: item for item in public
             if isinstance(item.get('id'), str) and item['id']}
    children: dict[str, dict[str, dict]] = defaultdict(dict)
    for spec_id, item in by_id.items():
        parent = item.get('parent')
        if isinstance(parent, str) and parent in by_id and parent != spec_id:
            children[parent][spec_id] = item
    result = {}
    for spec_id, item in by_id.items():
        parent_id = item.get('parent')
        direct = children.get(spec_id, {})
        is_contract = item.get('type') == 'main'
        if not (is_contract or direct or parent_id):
            continue
        counts = {status: 0 for status in STATUS_COLUMNS_ORDER}
        refs = []
        for child_id, child in sorted(direct.items()):
            status = child.get('status')
            status = status if isinstance(status, str) and status else 'unknown'
            counts[status] = counts.get(status, 0) + 1
            refs.append({'id': child_id, 'title': child.get('_title') or child.get('title') or child_id,
                         'status': status})
        parent = None
        if parent_id:
            known = by_id.get(parent_id) if isinstance(parent_id, str) and parent_id != spec_id else None
            parent = {'id': parent_id if isinstance(parent_id, str) else '(invalid parent metadata)',
                      'available': known is not None,
                      'title': (known.get('_title') or known.get('title') or parent_id) if known else None}
        result[spec_id] = {'is_parent_contract': is_contract, 'parent': parent,
                           'child_ids': [ref['id'] for ref in refs], 'children': refs,
                           'total': len(refs), 'done': counts.get('done', 0), 'by_status': counts}
    return result


# A finished spec is never admitted again, and the validator reports its
# malformed ``requires_specs`` only as a history audit (BUG-NS-KIT-118). The
# graph therefore draws no node or edge for it; the spec's own panel keeps the
# chip with the exact parse error.
_HISTORY_ONLY_STATUSES = frozenset({"done", "superseded", "closed", "retired"})


def qualified_dependency_presentation(specs: list[dict], qualified: dict, resolver) -> dict:
    """Display the shared pass result; no admission decision or new fleet scan.

    Parsing/key semantics belong to dependency_registry. Statuses and errors
    come from the memoized pass, including its exact error messages. Metadata
    lookup uses that same resolver's structural cache, never an ID-prefix guess.
    """
    nodes, edges, chips = {}, [], {}
    for consumer in specs:
        sid = consumer.get('id')
        if not isinstance(sid, str) or not sid:
            continue
        requirements, parse_error = parse_requires_specs(consumer)
        if not requirements and not parse_error:
            continue
        shared = qualified.get(sid, {})
        chips[sid] = []
        declarations = [(None, None)] if parse_error else requirements
        for project, spec_id in declarations:
            key = qualified_dependency_key(sid, 'MALFORMED', 'requires_specs') if parse_error else qualified_dependency_key(sid, project, spec_id)
            status = shared.get('statuses', {}).get(key)
            error = shared.get('errors', {}).get(key)
            state = 'malformed' if parse_error else 'invalid' if error is not None or status is None else 'satisfied' if status == 'done' else 'waiting'
            detail = parse_error if parse_error else error if error is not None else shared.get('details', {}).get(key, '')
            if state == 'invalid' and not detail:
                detail = 'qualified prerequisite resolution unavailable'
            node_id = f'MALFORMED::{sid}' if parse_error else f'{project}::{spec_id}'
            if parse_error and consumer.get('status') in _HISTORY_ONLY_STATUSES:
                chips[sid].append({'from': node_id, 'to': sid, 'kind': 'requires_specs', 'state': state,
                                   'status': status, 'detail': detail, 'project': project, 'spec': spec_id, 'port': None})
                continue
            record = None
            if not parse_error and status is not None and error is None:
                # Resolution already selected the pair. Read ONLY metadata
                # from that loaded structural snapshot; a display cannot start
                # another refresh halfway through a large corpus pass.
                metadata = [item for item in getattr(resolver, '_records', {}).get(spec_id, ())
                            if item.project.name.upper() == project]
                if len(metadata) == 1:
                    record = metadata[0]
            # An invalid known-project pair can still name its declared board;
            # ambiguous or missing registry entries never invent a port.
            projects = [item for item in getattr(resolver, '_projects', ())
                        if project is not None and item.name.upper() == project]
            port = record.project.port if record else projects[0].port if len(projects) == 1 else None
            node = {'id': node_id, 'label': 'malformed requires_specs' if parse_error else f'{project}:{spec_id}',
                    'external': True, 'qualified': True, 'project': project, 'spec': spec_id,
                    'status': status, 'group': status or 'unknown', 'port': port,
                    'spec_path': str(record.spec_path) if record else None,
                    'provides': [], 'requires': [], 'touches': [], 'parent': None,
                    'type': record.frontmatter.get('type') if record else None, 'unlocks': []}
            if record:
                try: node['_mtime'] = record.spec_path.stat().st_mtime
                except OSError: pass
            nodes[node_id] = node
            edge = {'from': node_id, 'to': sid, 'kind': 'requires_specs',
                    'state': state, 'status': status, 'detail': detail}
            edges.append(edge)
            chips[sid].append({**edge, 'project': project, 'spec': spec_id, 'port': port})
    return {'nodes': list(nodes.values()), 'edges': edges, 'chips': chips}


from nightshift_board.spec_service import (
    CacheEntry, ServiceContext, SpecCache as _SpecService,
    ExportSpecCache as _ExportSpecService, _parse_spec_file,
)


def _spec_services() -> ServiceContext:
    """Bind this launcher instance's explicit service capabilities."""
    return ServiceContext(
        canonical_root=lambda: Path(__file__).resolve().parent,
        release_handoffs=lambda: _RELEASE_HANDOFFS_DIR,
        metrics=lambda: performance_registry,
        now=lambda: datetime.now(timezone.utc),
        parse_spec=lambda path: _parse_spec_file(path),
        registry_help=lambda: _registry_field_help(),
        hierarchy=lambda rows: parent_contract_hierarchy(rows),
        qualified_dependencies=lambda rows, resolved, resolver: qualified_dependency_presentation(rows, resolved, resolver),
        project_code=lambda specs: _search_project_code(specs),
    )


class SpecCache(_SpecService):
    """Compatibility constructor for the HTTP-independent board service."""
    def __init__(self, specs_dir: Path, status_store=None, *, project_code=None, archive_observed_at=None) -> None:
        super().__init__(specs_dir, status_store, services=_spec_services(),
                         project_code=project_code, archive_observed_at=archive_observed_at)


class _ExportSpecCache(_ExportSpecService):
    """Compatibility constructor retaining read-only export authority."""
    def __init__(self, specs_dir: Path, *, archive_observed_at=None) -> None:
        super().__init__(specs_dir, services=_spec_services(), archive_observed_at=archive_observed_at)







def _graph_display_title(spec_id: str, title: str) -> str:
    """Title for graph labels.

    Bug specs often use H1s like `BUG-001 — Short title`. Graph labels already
    render the spec ID on the first line, so strip that leading duplicate.
    """
    cleaned = (title or spec_id).strip()
    if not spec_id:
        return cleaned
    pattern = rf"^{re.escape(spec_id)}\s*(?:[-–—:]\s*)?"
    cleaned = re.sub(pattern, "", cleaned, count=1).strip()
    return cleaned or spec_id


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="Nightshift Board")


def _performance_route_key(path: str, status_code: int) -> str | None:
    """Map only supported board paths to fixed, non-identifying labels."""
    if path == "/api/health":
        route = "health"
    elif path == "/api/specs":
        route = "specs"
    elif path == "/api/graph":
        route = "graph"
    elif path == "/api/experiments":
        route = "experiments"
    elif path == "/api/refresh":
        route = "refresh"
    elif re.fullmatch(r"/api/spec/[^/]+", path):
        route = "spec"
    else:
        return None
    return f"route.{route}.2xx" if 200 <= status_code < 300 else "route.allowed.error"


@app.middleware("http")
async def _measure_board_request(request: Request, call_next):
    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        key = _performance_route_key(request.url.path, 500)
        if key:
            performance_registry.record(key, time.monotonic() - start, error=True)
        raise
    key = _performance_route_key(request.url.path, response.status_code)
    if key:
        performance_registry.record(key, time.monotonic() - start, error=response.status_code >= 400)
    return response

# --- Observability (SPEC-122) -------------------------------------------------
# Dedicated logger with its own stderr handler + propagate=False. This emits
# regardless of uvicorn's log_level="warning" and without touching the uvicorn
# config. stderr is already captured by board.restart.log; no new file/rotation
# (right altitude for a local single-user board).
log = logging.getLogger("nightshift.board")
if not log.handlers:  # idempotent: module may be re-imported (export path, tests)
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


@app.exception_handler(Exception)
async def _log_unhandled(request: Request, exc: Exception) -> PlainTextResponse:
    """Log any unhandled endpoint exception with traceback + path + a stable code.

    Returns a PLAIN-TEXT 500 (not JSON) on purpose: the frontend pollSpecs loop
    has no response.ok check and relies on response.json() THROWING on this body
    to keep the board on its previous state. A JSON 500 body would parse and blank
    the board — the exact SPEC-121 failure. Do not change this to JSONResponse.
    """
    error_code = uuid4().hex[:8]
    log.error(
        "unhandled error_code=%s method=%s path=%s",
        error_code, request.method, request.url.path,
        exc_info=True,
    )
    return PlainTextResponse("Internal Server Error", status_code=500)


cache: SpecCache  # initialized in __main__
project_name: str = "PROJECT"  # set in __main__
board_port: int = 0  # SPEC-371-003 R4: set in __main__ alongside the startup banner's port
reports_dir: Optional[Path] = None  # set in __main__
history_db_dir: Optional[Path] = None  # set in __main__
reads_file: Optional[Path] = None   # set in __main__
status_store = None

# Canonical spec lifecycle statuses come from spec_frontmatter.
try:
    from spec_frontmatter import (
        VALID_SPEC_STATUSES as _VALID_SPEC_STATUSES,
        NFR_FAMILY_STATUSES as _NFR_FAMILY_STATUSES,
        STATUS_SEMANTICS as _STATUS_SEMANTICS,
        VALID_COLUMN_STATES as _VALID_COLUMN_STATES,
        allowed_statuses_for_spec as _allowed_statuses_for_spec,
        status_error_for_spec as _status_error_for_spec,
        check_column_override as _check_column_override,
    )
except Exception:
    _VALID_SPEC_STATUSES = frozenset({
        "planned", "draft", "ready", "in_progress", "blocked",
        "active", "done", "superseded", "retired", "closed",
    })
    _NFR_FAMILY_STATUSES = frozenset({"active", "retired"})
    _STATUS_SEMANTICS = {
        "planned": "Validated future work, intentionally outside the current queue.",
        "draft": "Spec exists but acceptance criteria or approach are still being refined.",
        "ready": "Spec is implementation-ready with clear ACs and no unresolved blockers.",
        "in_progress": "Work is actively being implemented against this spec.",
        "blocked": "Execution cannot proceed until an external dependency or decision is resolved.",
        "done": "Acceptance criteria are satisfied and the spec outcome is complete.",
        "closed": "Settled without delivery by a recorded constraint or decision.",
        "superseded": "Spec is replaced by a newer spec and should no longer be executed.",
        "active": "NFR spec is currently enforced as an active project constraint.",
        "retired": "NFR spec no longer applies and is kept for historical traceability.",
    }

    def _is_nfr_family(frontmatter: dict | None) -> bool:
        if not isinstance(frontmatter, dict):
            return False
        spec_id = frontmatter.get("id")
        spec_type = frontmatter.get("type")
        return (isinstance(spec_id, str) and spec_id.startswith("NFR-")) or spec_type == "nfr"

    def _allowed_statuses_for_spec(frontmatter: dict | None) -> frozenset:
        return _NFR_FAMILY_STATUSES if _is_nfr_family(frontmatter) else _VALID_SPEC_STATUSES

    def _status_error_for_spec(frontmatter: dict | None, status: str) -> str | None:
        if _is_nfr_family(frontmatter) and status not in _NFR_FAMILY_STATUSES:
            return (
                "NFR-family specs (id starts with NFR- or type is nfr) must use "
                f"status active or retired; got {status}"
            )
        if status not in _VALID_SPEC_STATUSES:
            return f"invalid status: {status}"
        return None

    _VALID_COLUMN_STATES = frozenset({"expanded", "collapsed", "hidden"})

    def _check_column_override(override: object) -> list:  # type: ignore[misc]
        """Fallback when spec_frontmatter is unavailable."""
        problems: list = []
        if not isinstance(override, dict):
            problems.append("board_column_defaults must be a mapping")
            return problems
        raw_states = override.get("default_state")
        if raw_states is not None:
            if not isinstance(raw_states, dict):
                problems.append("board_column_defaults.default_state must be a mapping")
            else:
                for col_id, state in raw_states.items():
                    if col_id not in _VALID_SPEC_STATUSES:
                        problems.append(
                            f"board_column_defaults.default_state has unknown status {col_id!r}"
                        )
                    elif state not in _VALID_COLUMN_STATES:
                        problems.append(
                            f"board_column_defaults.default_state[{col_id!r}] has invalid value"
                            f" {state!r} — must be one of: expanded, collapsed, hidden"
                        )
        raw_order = override.get("order")
        if raw_order is not None:
            if not isinstance(raw_order, list):
                problems.append("board_column_defaults.order must be a list")
            elif set(raw_order) != set(_VALID_SPEC_STATUSES) or len(raw_order) != len(_VALID_SPEC_STATUSES):
                missing = sorted(set(_VALID_SPEC_STATUSES) - set(raw_order))
                extra = sorted(set(raw_order) - set(_VALID_SPEC_STATUSES))
                problems.append(
                    f"board_column_defaults.order must be a full permutation"
                    f" (missing={missing}, extra={extra})"
                )
        return problems

STATUS_COLUMNS_ORDER = [
    "active", "planned", "draft", "blocked",
    "ready", "in_progress", "done", "superseded", "closed", "retired",
]

# Per-column default display state for a fresh board.
# "expanded" = full column, "collapsed" = narrow strip, "hidden" = not rendered.
_STATUS_DEFAULT_STATE = {
    "active":      "collapsed",
    "planned":     "collapsed",
    "draft":       "expanded",
    "blocked":     "collapsed",
    "ready":       "expanded",
    "in_progress": "expanded",
    "done":        "expanded",
    "superseded":  "hidden",
    "closed":      "hidden",
    "retired":     "hidden",
}

# Guard against drift: board columns must stay aligned with canonical statuses.
if set(STATUS_COLUMNS_ORDER) != set(_VALID_SPEC_STATUSES):
    missing = sorted(set(_VALID_SPEC_STATUSES) - set(STATUS_COLUMNS_ORDER))
    extra = sorted(set(STATUS_COLUMNS_ORDER) - set(_VALID_SPEC_STATUSES))
    raise RuntimeError(
        "STATUS_COLUMNS_ORDER out of sync with canonical statuses. "
        f"missing={missing} extra={extra}"
    )
if set(_STATUS_SEMANTICS.keys()) != set(_VALID_SPEC_STATUSES):
    missing = sorted(set(_VALID_SPEC_STATUSES) - set(_STATUS_SEMANTICS.keys()))
    extra = sorted(set(_STATUS_SEMANTICS.keys()) - set(_VALID_SPEC_STATUSES))
    raise RuntimeError(
        "STATUS_SEMANTICS out of sync with canonical statuses. "
        f"missing={missing} extra={extra}"
    )

def _build_status_columns(order: list, default_state_map: dict) -> list:
    """Build the STATUS_COLUMNS list from an order + default_state mapping."""
    return [
        {
            "id": s,
            "label": s.upper(),
            "meaning": _STATUS_SEMANTICS.get(s, ""),
            "default_state": default_state_map[s],
        }
        for s in order
    ]


STATUS_COLUMNS = _build_status_columns(STATUS_COLUMNS_ORDER, _STATUS_DEFAULT_STATE)
status_columns_json = json.dumps(STATUS_COLUMNS, ensure_ascii=False)


BOARD_BRANCH_FALLBACKS = ("main", "develop", "master")


class BoardBranchError(RuntimeError):
    """Raised when a board is launched from the wrong git branch."""


def _project_root_for_specs_dir(specs_dir: Path) -> Path:
    """Return the project root for a Nightshift specs directory (SPEC-417-002: one shared formula)."""
    from board_ctl import project_root_for_specs_dir
    return project_root_for_specs_dir(specs_dir)


def _read_config_documents(config_path: Path) -> list[dict]:
    """Read dict documents from config.yaml, tolerating multi-document configs."""
    if not config_path.exists():
        return []
    try:
        docs = yaml.safe_load_all(config_path.read_text(encoding="utf-8"))
        return [doc for doc in docs if isinstance(doc, dict)]
    except Exception as exc:
        print(f"[board] WARNING: could not read {config_path}: {exc}", file=sys.stderr)
        return []


def _read_configured_main_branch(config_path: Path) -> "str | None":
    """Read git.main_branch from config.yaml, returning None when absent."""
    for cfg in _read_config_documents(config_path):
        git_cfg = cfg.get("git")
        if not isinstance(git_cfg, dict):
            continue
        branch = git_cfg.get("main_branch")
        if isinstance(branch, str) and branch.strip():
            return branch.strip()
    return None


def _git_branch_exists(project_root: Path, branch: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=2,
    )
    return result.returncode == 0


def _git_current_branch(project_root: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(project_root), "branch", "--show-current"],
        capture_output=True,
        text=True,
        timeout=2,
    )
    if result.returncode != 0:
        raise BoardBranchError(
            f"could not determine current git branch for {project_root}: {result.stderr.strip() or 'git failed'}"
        )
    branch = result.stdout.strip()
    if not branch:
        raise BoardBranchError(f"board must run from a named branch, but {project_root} is detached")
    return branch


def _expected_board_branch(project_root: Path, config_path: Path) -> str:
    configured = _read_configured_main_branch(config_path)
    if configured:
        if not _git_branch_exists(project_root, configured):
            raise BoardBranchError(
                f"configured git.main_branch '{configured}' does not exist in {project_root}"
            )
        return configured

    for branch in BOARD_BRANCH_FALLBACKS:
        if _git_branch_exists(project_root, branch):
            return branch

    choices = ", ".join(BOARD_BRANCH_FALLBACKS)
    raise BoardBranchError(
        f"unknown default branch for {project_root}: config.yaml has no git.main_branch "
        f"and none of the fallback branches exist ({choices})"
    )


def _validate_board_branch(project_root: Path, config_path: Path) -> str:
    """Ensure the board is serving the configured default branch checkout."""
    expected = _expected_board_branch(project_root, config_path)
    current = _git_current_branch(project_root)
    if current != expected:
        raise BoardBranchError(
            f"board must run from default branch '{expected}', but current branch is '{current}'"
        )
    return expected


def _apply_column_override(config_path: Path) -> "str | None":
    """Read per-project column override from config.yaml and reassign globals.

    If the override section is absent, malformed, or invalid, the canonical
    defaults (SPEC-074) are preserved unchanged.  Never raises — all errors
    are logged as warnings so a bad config.yaml never prevents board startup.

    Returns a one-line startup note (SPEC-079) when a valid, non-trivial
    override is applied, or None when the canonical defaults are in effect.

    Called from __main__ after specs_dir is resolved.  Also available to
    tests, which must save/restore the affected globals around each call.
    """
    global STATUS_COLUMNS, status_columns_json  # noqa: PLW0603

    if not config_path.exists():
        return None  # no project config — canonical defaults apply

    override = None
    for cfg in _read_config_documents(config_path):
        override = cfg.get("board_column_defaults")
        if override is not None:
            break
    if override is None:
        return None  # absent section — no change, SPEC-074 behaviour

    # --- Validate override via shared checker (SPEC-080 single source of truth) ---
    problems = _check_column_override(override)
    if problems:
        print(
            f"[board] WARNING: board_column_defaults in {config_path} is invalid"
            f" — {problems[0]} — override ignored",
            file=sys.stderr,
        )
        return None

    # Override is valid; merge state and order.
    raw_states = override.get("default_state") or {}
    merged_state = dict(_STATUS_DEFAULT_STATE)  # start from canonical
    for col_id, state in raw_states.items():
        merged_state[col_id] = state

    raw_order = override.get("order")
    if raw_order is not None:
        merged_order = raw_order
    else:
        merged_order = STATUS_COLUMNS_ORDER  # canonical order unchanged

    STATUS_COLUMNS = _build_status_columns(merged_order, merged_state)
    status_columns_json = json.dumps(STATUS_COLUMNS, ensure_ascii=False)

    # SPEC-079: build a startup note summarising what actually changed vs canonical.
    # Iterate in canonical column order for deterministic output.
    state_changes = [
        f"{col}={merged_state[col]}"
        for col in STATUS_COLUMNS_ORDER
        if merged_state[col] != _STATUS_DEFAULT_STATE[col]
    ]
    order_changed = merged_order != STATUS_COLUMNS_ORDER

    if not state_changes and not order_changed:
        return None  # override present but identical to canonical — no noise

    parts = state_changes[:]
    if order_changed:
        parts.append("order customized")
    return "▸ Column override loaded: " + ", ".join(parts)


def _load_read_set() -> set[str]:
    if reads_file is None or not reads_file.exists():
        return set()
    try:
        data = json.loads(reads_file.read_text(encoding="utf-8"))
        return set(data.get("read", []))
    except Exception:
        return set()


def _save_read_set(read_set: set[str]) -> None:
    if reads_file is None:
        return
    tmp = reads_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"read": sorted(read_set)}, indent=2), encoding="utf-8")
    os.replace(tmp, reads_file)


# --- SPEC-371-001: prompt snippet storage — schema, three scopes --------------
# Shared storage layer for the Prompt Snippet Library (SPEC-371). Plain
# functions only; no HTTP surface here (that is SPEC-371-002). See the R1
# schema in the spec: id/title/scope/body are required, tags/harness_overrides/
# variables have declared defaults, created_at/updated_at default to "" (never
# fabricated on read — a read-time now() would make load_snippets
# non-deterministic and mutate data that was never written).

SNIPPET_SCOPES = ("prebuilt", "repo", "project")

_SNIPPET_REQUIRED_KEYS = frozenset({"id", "title", "scope", "body"})
_SNIPPET_DEFAULTS = {
    "tags": [],
    "harness_overrides": {},
    "variables": [],
    "created_at": "",
    "updated_at": "",
}


def prebuilt_prompts_path() -> Path:
    """Kit-shipped prebuilt snippets, resolved relative to board.py itself."""
    return Path(__file__).resolve().parent / "Skills" / "nightshift" / "prompts" / "prebuilt.json"


def repo_prompts_path(project_root: Path) -> "Path | None":
    """Shared repo-level snippets file at the git repo root, or None outside a repo."""
    try:
        result = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None  # R3: no git binary, or it hung — never raise
    if result.returncode != 0:
        return None
    toplevel = result.stdout.strip()
    if not toplevel:
        return None
    return Path(toplevel) / ".nightshift-prompts.json"


def project_prompts_path(specs_dir: Path) -> Path:
    """Project-local snippets file, sibling of the specs/ directory."""
    return specs_dir.parent / "prompts.json"


def _is_valid_snippet_entry(entry: object) -> bool:
    return isinstance(entry, dict) and _SNIPPET_REQUIRED_KEYS.issubset(entry.keys())


def _normalize_snippet(entry: dict) -> dict:
    normalized = dict(_SNIPPET_DEFAULTS)
    normalized.update(entry)
    return normalized


def load_snippets(scope: str, path: "Path | None") -> list[dict]:
    """Read a scope's snippets file. Never raises, never creates the file (R4/R7)."""
    if path is None or not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("could not read snippets file %s (scope=%s): %s", path, scope, exc)
        return []
    if not isinstance(data, list) or not all(_is_valid_snippet_entry(e) for e in data):
        log.warning(
            "malformed snippets file %s (scope=%s): expected a list of dicts with %s",
            path, scope, sorted(_SNIPPET_REQUIRED_KEYS),
        )
        return []
    return [_normalize_snippet(e) for e in data]


def save_snippets(path: Path, snippets: list[dict]) -> None:
    """Atomically write a scope's snippets file (R5). Never creates parent dirs
    for the prebuilt scope, which always ships inside the kit."""
    if path != prebuilt_prompts_path():
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(snippets, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def find_snippet(id: str, snippets: list[dict]) -> "dict | None":
    """Linear lookup by id (R6)."""
    for snippet in snippets:
        if snippet.get("id") == id:
            return snippet
    return None


# --- SPEC-371-002: prompt snippet CRUD API ------------------------------------
# HTTP surface on top of the SPEC-371-001 storage primitives above. All error
# bodies use the flat `{"error": "<code>"}` shape given verbatim in the spec
# (a third shape alongside the two already in this file); this spec's
# requirements fix that shape, so it is followed exactly rather than reused
# from `_artifact_error` or the plain `HTTPException(detail=...)` routes.

def _current_project_snippet_paths() -> dict:
    """R7: resolve the three scope paths for the board's *current* project.

    Reuses the same specs_dir -> project_root resolution as the existing
    `_project_root_for_specs_dir` helper (already used by /api/worktree-status)
    — no second resolution mechanism.
    """
    specs_dir = cache._specs_dir
    project_root = _project_root_for_specs_dir(specs_dir)
    return {
        "prebuilt": prebuilt_prompts_path(),
        "repo": repo_prompts_path(project_root),
        "project": project_prompts_path(specs_dir),
    }


def _slugify_prompt_title(text: str) -> str:
    """Same slug style already used for spec/file slugs in this repo
    (see spec_artifacts._slugify): lowercase, non-[a-z0-9] runs -> '-'."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "snippet"


def _prompt_error(status: int, **content) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


def _snippet_utc_now() -> str:
    """Microsecond-precision UTC timestamp for created_at/updated_at.

    Unlike the second-truncated `_utc_now()` helpers in spec_artifacts.py and
    status_store.py, this keeps microseconds: AC5 requires `updated_at` to
    compare strictly later than `created_at`, and a request round-trip
    through TestClient/curl routinely completes inside one second.
    """
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _prompt_library() -> prompt_snippets.PromptLibrary:
    return prompt_snippets.PromptLibrary(
        _current_project_snippet_paths(), board_url=_board_url(),
        known_actions=_known_nightshift_actions(),
    )


def _library_response(operation, *, created=False):
    try:
        result = operation()
        return JSONResponse(status_code=201 if created else 200, content=result)
    except prompt_snippets.LibraryError as exc:
        content = {"error": exc.code, **exc.details}
        if exc.code in {"conflict", "precondition_required", "store_unavailable", "write_failed", "malformed_store"}:
            content["message"] = exc.message
        return JSONResponse(status_code=exc.status, content=content)


@app.get("/api/prompts")
def list_prompts() -> JSONResponse:
    # Retain the legacy list response shape; all transports share one authority.
    return _library_response(lambda: _prompt_library().snapshot()["items"])


@app.get("/api/prompts/{scope}/{id}")
def get_prompt(scope: str, id: str) -> JSONResponse:
    return _library_response(lambda: _prompt_library()._find(scope, id))


@app.post("/api/prompts/{scope}")
def create_prompt(scope: str, payload: dict, request: Request) -> JSONResponse:
    return _library_response(lambda: _prompt_library().mutate(
        scope, "create", payload, request.headers.get("if-match") or payload.get("revision")
    )["item"], created=True)


@app.put("/api/prompts/{scope}/{id}")
def update_prompt(scope: str, id: str, payload: dict, request: Request) -> JSONResponse:
    return _library_response(lambda: _prompt_library().mutate(
        scope, "update", {**payload, "id": id}, request.headers.get("if-match") or payload.get("revision")
    )["item"])


@app.delete("/api/prompts/{scope}/{id}")
def delete_prompt(scope: str, id: str, request: Request) -> JSONResponse:
    def remove():
        _prompt_library().mutate(scope, "delete", {"id": id}, request.headers.get("if-match"))
        return {"ok": True}
    return _library_response(remove)


@app.middleware("http")
async def _guard_prompt_library(request: Request, call_next):
    if request.url.path.startswith(("/api/prompt-library", "/api/prompts")):
        host = request.url.hostname
        try:
            local_host = host == "localhost" or ipaddress.ip_address(host or "").is_loopback
        except ValueError:
            local_host = host == "testserver"
        peer = request.client.host if request.client else ""
        try:
            local_peer = ipaddress.ip_address(peer).is_loopback
        except ValueError:
            local_peer = peer == "testclient"
        origin = request.headers.get("origin")
        same_origin = not origin or origin.rstrip("/") == str(request.base_url).rstrip("/")
        if not local_host or not local_peer or not same_origin or request.headers.get("sec-fetch-site") == "cross-site":
            return _prompt_error(403, error="local_api_only")
    return await call_next(request)


prompt_snippets.register_library_routes(app, lambda request: _prompt_library())


# --- SPEC-371-003: prompt snippet render endpoint -----------------------------
# Turns a stored snippet into copy-ready text: harness_overrides[harness]
# falling back to body (R2), {{variable}} substitution (R3), server-side
# board_url auto-fill that a caller can never override (R4), and an advisory
# stale-command scan against skill_tutorial.py's own registry (R5).

_PROMPT_VARIABLE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

# R5 (SPEC-372): `/nightshift <action>` and `$nightshift <action>` are the
# only forms this check covers. Both are unambiguous — the next token is
# always the intended action — because the tool itself emits them; bare
# "nightshift <word>" prose is not under this tool's control and was removed
# (SPEC-372) after false-positiving on ordinary English such as "...per the
# nightshift worker brief".
_NIGHTSHIFT_ACTION_RE = re.compile(r"([/$])\bnightshift\s+([a-z][a-z-]*)", re.IGNORECASE)


def _skill_md_path() -> Path:
    """Same directory-relative resolution as prebuilt_prompts_path (R5 context)."""
    return Path(__file__).resolve().parent / "Skills" / "nightshift" / "SKILL.md"


def _board_url() -> str:
    """R4: the board's own bind address, same form as the startup banner."""
    return f"http://localhost:{board_port}"


def _known_nightshift_actions() -> set:
    """R5: reuse skill_tutorial.load_registry directly; never duplicate the
    registry. Advisory-only, so a missing/drifted SKILL.md degrades to an
    empty set (no stale-command warnings) rather than failing the render."""
    try:
        registry = skill_tutorial.load_registry(_skill_md_path())
    except (OSError, ValueError):
        return set()
    return {entry["name"] for entry in registry}


def _stale_command_warnings(text: str, known_actions: set) -> list:
    """R5 (SPEC-372): scan `text` for /nightshift and $nightshift action
    references; warn once per action name not present in the registry."""
    warnings: list = []
    seen: set = set()
    for match in _NIGHTSHIFT_ACTION_RE.finditer(text):
        action = match.group(2).lower()
        if action in known_actions or action in seen:
            continue
        seen.add(action)
        warnings.append(f"stale_command:{action}")
    return warnings


@app.post("/api/prompts/{scope}/{id}/render")
def render_prompt(scope: str, id: str, payload: "dict | None" = None) -> JSONResponse:
    """Explicit legacy rendering keeps overrides, variables and warning shape."""
    return _library_response(lambda: _prompt_library().render(scope, id, payload))


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = HTML_TEMPLATE
    html = html.replace("\"__SPEC_ID_STRICT_RE__\"", json.dumps(spec_id_grammar.STRICT_ID_JS_PATTERN))
    html = html.replace("__PROJECT__", project_name)
    html = html.replace("__STATUS_COLUMNS_JSON__", status_columns_json)
    html = html.replace("__PROJECT_KEY__", project_name)
    html = html.replace('"__ARCHIVE_OBSERVED_AT_JSON__"', json.dumps(getattr(cache, '_search_archive_observed_at', None)))
    html = html.replace("</body>", prompt_snippets_ui.html() + "<script>" + prompt_snippets_ui.javascript() + "</script></body>")
    return HTMLResponse(html)


def _count_open_fds() -> Optional[int]:
    """Open FD count for THIS process. None if the platform exposes neither dir.

    /proc/self/fd on Linux, /dev/fd on macOS/BSD. listdir transiently uses one fd
    that is closed before return, so the count may read +1 high — fine for an
    "is it near the ceiling" signal. May raise OSError(EMFILE) when FDs are
    already exhausted; that failure is itself the definitive 'unhealthy' verdict
    and is handled by the caller.
    """
    for d in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(d):
            return len(os.listdir(d))
    return None


def _db_reachable(db_path: Optional[Path]) -> bool:
    """Best-effort durable-store liveness. The exists() guard prevents a plain
    connect() from recreating a deleted DB as empty and reporting healthy.
    closing() guarantees the probe itself never leaks an FD (the SPEC-121 class).
    """
    if db_path is None or not db_path.exists():
        return False
    try:
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


@app.get("/api/status-sync")
def get_status_sync() -> dict:
    """SPEC-332 R2: board effective status vs spec-file status, whole corpus."""
    return cache.status_sync()


@app.get("/api/health")
def health() -> dict:
    """Operational health — never returns 5xx itself; verdict is in the body.

    Surfaces the FD-exhaustion bug-class (SPEC-121) BEFORE it causes a 500:
    reports the board's own open-FD count vs its own RLIMIT_NOFILE soft limit.
    """
    try:
        return _health_payload()
    except Exception as exc:  # a health check that 500s when sick is useless
        log.error("health endpoint failure", exc_info=True)
        return {"status": "error", "detail": str(exc)}


def _health_payload() -> dict:
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]

    # FD probe first — before the db probe opens anything.
    open_fds: Optional[int] = None
    fd_exhausted = False
    try:
        open_fds = _count_open_fds()
    except OSError as exc:
        if exc.errno == errno.EMFILE:  # 24: the definitive exhaustion signal
            fd_exhausted = True

    if open_fds is not None and soft > 0:
        fd_pct: Optional[float] = round(open_fds / soft, 4)
        fd_headroom: Optional[int] = soft - open_fds
    else:
        fd_pct = None
        fd_headroom = None

    db_path = getattr(status_store, "db_path", None)
    db_ok = _db_reachable(db_path)

    try:
        spec_count: Optional[int] = len(cache._entries)  # cheap: no rescan, no db
    except Exception:
        spec_count = None

    # Overall = worst-of(fd, db). Unknown FD headroom is treated as unhealthy.
    if fd_exhausted or fd_pct is None or fd_pct >= 0.90:
        status = "unhealthy"
    elif fd_pct >= 0.70:
        status = "degraded"
    else:
        status = "ok"
    if not db_ok and status == "ok":
        status = "degraded"

    # SPEC-332 R2: a board whose columns disagree with the spec files is not
    # healthy; count it here so the number is one curl away.
    try:
        status_sync_mismatches: Optional[int] = len(cache.status_sync()["mismatches"])
    except Exception:  # noqa: BLE001 - health must never 500
        status_sync_mismatches = None
    return {
        "status_sync_mismatches": status_sync_mismatches,
        "status": status,
        "open_fds": open_fds,
        "fd_limit_soft": soft,
        "fd_pct": fd_pct,
        "fd_headroom": fd_headroom,
        "db_reachable": db_ok,
        "spec_count": spec_count,
    }


@app.get("/api/performance")
def get_performance() -> dict:
    """On-demand, aggregate-only performance diagnosis for this process."""
    return performance_registry.summary()


_CLIENT_PERFORMANCE_OPERATIONS = frozenset({
    "initial_board_ready", "poll_unchanged", "poll_diff", "poll_full",
    "spec_panel_ready", "graph_ready", "panel_fetch", "panel_json_decode",
    "graph_fetch", "graph_json_decode", "graph_prepare", "graph_first_paint",
    "panel_markdown_parse", "panel_dom_mutation", "panel_title_controls_paint",
    "panel_body_paint", "panel_cancelled",
})


@app.post("/api/performance/client")
def record_client_performance(payload: dict) -> dict:
    """Accept a best-effort browser duration without making UI paths depend on it."""
    operation = payload.get("operation")
    duration_ms = payload.get("duration_ms")
    failed = payload.get("failed", False)
    cancelled = payload.get("cancelled", False)
    if (
        not isinstance(operation, str) or operation not in _CLIENT_PERFORMANCE_OPERATIONS
        or set(payload) - {"operation", "duration_ms", "failed", "cancelled"}
        or type(duration_ms) not in (int, float)
        or not math.isfinite(duration_ms) or duration_ms < 0
        or not isinstance(failed, bool)
        or not isinstance(cancelled, bool) or (failed and cancelled)
    ):
        raise HTTPException(status_code=400, detail="invalid performance sample")
    performance_registry.record(
        f"browser.{operation}",
        float(duration_ms) / 1000,
        error=failed,
        cancelled=cancelled or operation == "panel_cancelled",
    )
    return {"ok": True}


@app.get("/api/specs")
def get_specs() -> list[dict]:
    items = cache.get_all_frontmatter()
    for item in items:
        if item.get('status') == 'in_progress' and item.get('activity', {}).get('status_history_available'):
            try:
                reports = spec_artifacts.reports_root_for_spec_path(Path(cache._specs_dir) / 'placeholder.md')
                item['activity']['last_heartbeat'] = spec_artifacts.read_heartbeat_evidence(reports, str(item['id']))['text']
            except Exception:
                pass  # Unknown heartbeat stays unknown; timing never establishes liveness.
    return items


def _spec_metadata_payload(specs_path: Path) -> dict:
    """One live/export representation of the project's read-only facet policy."""
    policy = spec_metadata_policy_for_specs_dir(specs_path)
    return {
        "fields": {
            name: {"required": item.required,
                   "allowed_values": list(item.allowed_values) if item.allowed_values is not None else None}
            for name, item in policy.fields.items()
        },
        "errors": list(policy.errors),
    }

@app.get("/api/spec-metadata")
def get_spec_metadata_policy() -> dict:
    """SPEC-419: the project's spec_metadata policy (read-only; the board filter's choices and diagnostics)."""
    return _spec_metadata_payload(Path(cache._specs_dir))


@app.get("/api/statuses")
def get_statuses() -> list[dict]:
    """Canonical board status columns sourced from Nightshift definitions."""
    return STATUS_COLUMNS


@app.get("/api/vocabulary")
def get_vocabulary() -> dict:
    """Versioned registry export for board/CLI/documentation consumers."""
    try:
        from vocabulary import load_registry
        registry = load_registry()
        return {"registry_version": registry["version"], "concepts": registry["concepts"]}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"vocabulary unavailable: {exc}")


@app.get("/api/telemetry/closes")
def get_telemetry_closes() -> dict:
    """Shared tracked/state-dir close observations; no proof or status authority."""
    from analyze_metrics import export_close_rows, CLOSE_EXPORT_COLUMNS
    return {"columns": list(CLOSE_EXPORT_COLUMNS), "rows": export_close_rows(Path(cache._specs_dir).parent)}


@app.get("/api/loop-observability")
def get_loop_observability() -> dict:
    """Operational loop-health metrics from recorded run history."""
    if compute_loop_observability is None:
        raise HTTPException(status_code=503, detail="loop observability unavailable")
    return compute_loop_observability(history_db_dir)


@app.get("/api/experiments")
def get_experiments() -> dict:
    """Return only the sanitized, rebuildable experiment projection."""
    if reports_dir is None:
        return {"schema_version": 1, "experiments": []}
    path = reports_dir / "_wip" / "experiment-status.json"
    if not path.is_file() or path.is_symlink():
        return {"schema_version": 1, "experiments": []}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=503, detail="experiment projection unavailable")
    rows = value.get("experiments") if isinstance(value, dict) else None
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(rows, list):
        raise HTTPException(status_code=503, detail="experiment projection invalid")
    try:
        from fleet_metrics import experiment_projection_rows
        projected = experiment_projection_rows(value)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="experiment projection invalid") from exc
    return {"schema_version": 1, "experiments": projected}


@app.get("/api/spec/{spec_id}")
def get_spec(spec_id: str) -> JSONResponse:
    # SPEC-303 R6: one spec, not a corpus pass. `get_projected` reuses the
    # projection the last /api/specs poll already derived when no input has
    # changed, and falls through to the full pass when one has.
    fm = cache.get_projected(spec_id)
    if not fm:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    body = cache.get_body(spec_id)
    # SPEC-360 R2: the state separates a missing/invalid/unavailable index from an empty one;
    # `artifacts` stays the existing entry list ([] unless the index is valid). No content.
    index_state, index_entries, index_detail = cache.get_artifact_index(spec_id)
    payload = {
        "frontmatter": fm,
        "body_md": body,
        "title": fm.get("_title", spec_id),
        "artifacts": index_entries,
        "artifact_index_state": index_state,
        "artifact_index_detail": index_detail,
        "artifact_preview_available": True,
        # SPEC-359: the full explanation derived in the same pass as `frontmatter`
        # (list responses carry only its bounded `run_state_summary`).
        "run_state_explanation": cache.get_explanation(spec_id),
    }
    from known_flaky import visible_for_spec
    known = visible_for_spec(cache._specs_dir.parent, spec_id)
    if known is not None:
        payload['known_flaky'] = known
    try:  # SPEC-NS-KIT-271: accepted limitations, distinct from passes and new failures
        from known_limitations import visible_for_spec as limitations_for_spec
        limitations = limitations_for_spec(cache._specs_dir.parent, spec_id)
    except (ImportError, OSError):
        limitations = None
    if limitations is not None:
        payload['known_limitations'] = limitations
    if 'activity' in fm:
        fm['activity']['last_heartbeat'] = getattr(cache, '_last_heartbeat_text', {}).get(spec_id, 'unknown')
    return performance_registry.measure(
        "server.selected_response_serialization", lambda: JSONResponse(jsonable_encoder(payload))
    )


def _artifact_error(status: int, code: str, message: str) -> JSONResponse:
    """SPEC-360 R4: every rejected artifact read is `{error: {code, message}}` with no content or host path."""
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


@app.get("/api/spec/{spec_id}/artifact")
def get_spec_artifact(spec_id: str, path: Optional[str] = None) -> JSONResponse:
    """SPEC-360 R4/R5: read-only preview of one artifact indexed by *this* spec.

    Not `async def`: it does file I/O, so it must run in the threadpool (SPEC-303). It is
    deliberately not built on the broad report-file resolver: `path` must be an exact key of
    this spec's own artifact index and is contained by realpath under its artifact directory.
    """
    try:
        payload = cache.read_artifact(spec_id, path)
    except KeyError:
        return _artifact_error(404, "spec_not_found", f"spec not found: {spec_id}")
    except spec_artifacts.ArtifactReadError as exc:
        return _artifact_error(exc.status, exc.code, exc.message)
    except Exception:
        log.exception("artifact read failed for %s", spec_id)
        return _artifact_error(503, "artifact_unavailable", "the artifact could not be read")
    return JSONResponse(payload)


@app.put("/api/spec/{spec_id}/status")
def update_status(spec_id: str, payload: dict) -> dict:
    status = payload.get("status")
    if not status:
        raise HTTPException(status_code=400, detail="status required")
    reason = payload.get("reason")
    reconsider_when = payload.get("reconsider_when")
    state_evidence = payload.get("state_evidence")
    try:
        warnings = cache.update_status(
            spec_id, status, reason=reason, reconsider_when=reconsider_when,
            state_evidence=state_evidence, status_only_authority=payload.get("status_only_authority"),
            closure=payload.get("closure"), lift_evidence=payload.get("lift_evidence"),
            superseded_by=payload.get("superseded_by"),  # SPEC-NS-KIT-352 R7
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    except status_transition.CompletionValidationError as e:
        return JSONResponse(status_code=400, content={"detail": str(e), "errors": e.errors, "warnings": e.warnings})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "warnings": warnings} if warnings else {"ok": True}


@app.post("/api/spec/{spec_id}/transfer-refusal")
def record_transfer_refusal(spec_id: str, payload: dict) -> dict:
    """Persist a status-transfer refusal that never reached ``update_status``:
    a client-side pre-check (SPEC-290 R1) or a thrown network failure with no
    ``Response`` to read a server detail from (R6). The generic toast fallback
    text is an acceptable ``reason`` here."""
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise HTTPException(status_code=400, detail="reason required")
    try:
        cache.set_transfer_refusal(spec_id, reason)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    return {"ok": True}


@app.delete("/api/spec/{spec_id}/transfer-refusal")
def dismiss_transfer_refusal(spec_id: str) -> dict:
    """Manual dismiss (SPEC-290 R3): clear a persisted refusal without
    requiring a subsequent successful status write."""
    try:
        cache.clear_transfer_refusal(spec_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    return {"ok": True}


@app.post("/api/spec/{spec_id}/deployment-authorization")
def record_deployment_authorization(spec_id: str, payload: dict) -> dict:
    """SPEC-294 R1 (Q1): the board UI approve/reject entrypoint for a
    candidate held ``awaiting_authorization`` in an ``authorize`` deployment
    environment. ``action: "approve"`` durably records a SPEC-291 ``decision``
    artifact binding ``actor`` to the exact ``sha``; the integration queue's
    authorization gate picks it up on its next check. ``action: "reject"``
    is acknowledged but writes nothing -- the hold simply stands, exactly as
    it did before the reject action, since there is nothing durable to
    invalidate (R5: absence is never treated as authorized).
    """
    action = payload.get("action")
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'")
    if action == "reject":
        return {"ok": True, "action": "reject"}
    actor = payload.get("actor")
    sha = payload.get("sha")
    environment = payload.get("environment")
    if not isinstance(actor, str) or not actor.strip():
        raise HTTPException(status_code=400, detail="actor required")
    if not isinstance(sha, str) or not sha.strip():
        raise HTTPException(status_code=400, detail="sha required")
    if not isinstance(environment, str) or not environment.strip():
        raise HTTPException(status_code=400, detail="environment required")
    try:
        entry = cache.record_deployment_authorization(
            spec_id, actor=actor, sha=sha, environment=environment,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    except deployment_tiers.AuthorizationRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "action": "approve", "artifact": entry}


@app.get("/api/spec/{spec_id}/status/history")
def get_status_history(spec_id: str) -> dict:
    if not any(f.get("id") == spec_id for f in cache.get_all_frontmatter()):
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    store = getattr(cache, "_status_store", None)
    if store is None:
        return {"spec_id": spec_id, "history": []}
    return {"spec_id": spec_id, "history": store.get_state_history(spec_id)}


def _search_project_code(specs_path: Path) -> str:
    """Use the selected registered root/code; never infer ownership from matches."""
    from board_ctl import Ctx, project_name_for_root, project_root_for_specs_dir
    import argparse
    ctx = Ctx(argparse.Namespace(project=None, specs_dir=str(specs_path)))
    entry = ctx._own_registry_entry()
    if entry and spec_id_grammar.code_status(entry.get("code")) == "ok":
        return str(entry["code"])
    root = project_root_for_specs_dir(specs_path)
    name = "NIGHTSHIFT-CANONICAL" if specs_path.parent.name == "canonical" else project_name_for_root(root)
    return spec_id_grammar.PROJECT_CODES.get(name, "")


@app.get("/api/search")
def search(q: str = "", filters: str = "", metadata: bool = False,
           offset: int = 0, limit: Optional[int] = None):
    if not q.strip() and not metadata:
        return []  # Preserve the existing empty-query compatibility path.
    try:
        facets = json.loads(filters) if filters else {}
        if not isinstance(facets, dict):
            raise ValueError("filters must be an object")
        if 'archive_observed_at' in facets:
            raise ValueError('archive observation is fixture-owned, not a live query override')
        result = cache.search_metadata(q, facets, offset=offset, limit=limit)
        return result if metadata else result["results"]
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/graph")
def graph() -> dict:
    specs = cache.get_all_frontmatter()
    return _build_graph_data(specs, cache._dependency_resolution, qualified_data=getattr(cache, '_qualified_graph', None))


@app.post("/api/refresh")
def refresh() -> dict:
    cache.force_refresh()
    reset_worktree_status_cache()
    return {"count": len(cache.get_all_frontmatter())}


# ──────────────────────────────────────────────────────────────────────
# SPEC-064: Cross-project dependency registry + external-spec proxy
# ──────────────────────────────────────────────────────────────────────


@app.get("/api/projects-registry")
def projects_registry() -> dict:
    """Return the cross-project registry written by nightshift-sync.py.

    If the file is missing (older project, never synced), return an empty
    shape so the client can degrade gracefully.
    """
    # `specs_dir` is assigned only in the __main__ block, so it is NOT a module
    # global under import-based launch (tests, `uvicorn board:app`). Use the
    # cache's specs dir — the same source the worktree endpoint relies on.
    f = cache._specs_dir.parent / "projects-registry.json"
    if not f.is_file():
        return {"generated_at": None, "projects": []}
    try:
        return json.loads(f.read_text())
    except Exception:
        return {"generated_at": None, "projects": [], "_error": "registry parse failed"}


@app.get("/api/external-spec/{port}/{spec_id}")
def external_spec(port: int, spec_id: str) -> dict:
    """Server-side proxy to another local board's /api/spec endpoint.

    Avoids cross-origin restrictions in the browser. Port is whitelisted to
    the board hash range (7800-7999) for SSRF protection. Timeout: 500ms.
    Returns {status: None, _unreachable: True} when the target isn't running.
    """
    if not (7800 <= port <= 7999):
        raise HTTPException(status_code=400, detail="port out of allowed board range (7800-7999)")
    # spec_id is path-restricted by FastAPI but we validate anyway to keep the
    # proxy from being a free URL passthrough.
    if not re.match(r"^[A-Z0-9_\-.]+$", spec_id):
        raise HTTPException(status_code=400, detail="invalid spec_id")
    import urllib.request
    import urllib.error
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/spec/{spec_id}", timeout=0.5
        ) as r:
            data = json.loads(r.read())
            # Surface just the status to keep the proxy payload tight.
            fm = (data or {}).get("frontmatter") or {}
            return {"status": fm.get("status"), "id": spec_id}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return {"status": None, "_unreachable": True, "id": spec_id}


_REPORTS_EXCLUDE_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__",
    "build", "dist", "DerivedData", ".claude", ".cortex",
    ".cache", ".next", "target", "Pods",
}


def _project_root_for_reports() -> Optional[Path]:
    """Project root used as the base for recursive `reports/` discovery."""
    if reports_dir is None:
        return None
    # reports_dir is `<project>/.nightshift/reports`; its grandparent is the project root.
    root = reports_dir.parent.parent if reports_dir.parent.name == ".nightshift" else reports_dir.parent
    return root if root and root.exists() else None


def _iter_report_files(root: Path):
    """Yield every *.md file inside any directory named 'reports' under root."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _REPORTS_EXCLUDE_DIRS]
        if Path(dirpath).name != "reports":
            continue
        for fname in filenames:
            if fname.endswith(".md"):
                yield Path(dirpath) / fname


def _parse_report_identity(filename: str) -> dict:
    """Best-effort spec/run attribution parsed from a report's basename.

    SPEC-343: the collision-safe naming convention is
    `YYYY-MM-DD-nightshift-report-<SPEC-ID>[-runN].md`. Legacy date-only
    reports (no spec suffix) parse to `spec_id=None` — the documented
    backward-compatible case; they remain listed and readable, just without
    spec/run attribution.
    """
    m = _REPORT_DATE_PREFIX_RE.match(filename)
    if not m:
        return {"report_date": None, "spec_id": None, "run_suffix": None}
    date, suffix = m.group(1), m.group(3)
    if not suffix:
        return {"report_date": date, "spec_id": None, "run_suffix": None}
    run_m = _REPORT_RUN_SUFFIX_RE.match(suffix)
    if run_m:
        return {
            "report_date": date,
            "spec_id": run_m.group("spec"),
            "run_suffix": f"run{run_m.group('run')}",
        }
    return {"report_date": date, "spec_id": suffix, "run_suffix": None}


_REPORT_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-nightshift-report(-(.+))?\.md$")
_REPORT_RUN_SUFFIX_RE = re.compile(r"^(?P<spec>.+)-run(?P<run>\d+)$")


def finalize_report(
    root: Path, date: str, spec_id: str, content: str, *, legacy_date_only: bool = False,
) -> Path:
    """Write a run report, embedding spec identity in the filename so distinct
    runs can never collide on one shared destructive path (SPEC-343 R1).

    Convention: `reports/YYYY-MM-DD-nightshift-report-<SPEC-ID>.md`. A write
    whose target already holds byte-identical content is idempotent (returns
    the existing path, nothing changes). A write whose target already holds
    *different* content (e.g. a same-spec same-day rerun) is deterministically
    disambiguated with a `-runN` suffix rather than silently truncating the
    prior file.

    `legacy_date_only=True` reproduces the pre-SPEC-343 shared date-only path
    (`reports/YYYY-MM-DD-nightshift-report.md`) and DOES silently overwrite —
    it exists only so regression tests can prove the historical incident
    through the same production function, not a hand-rolled tautology. Do not
    pass it for real runs.
    """
    reports_root = root / "reports"
    reports_root.mkdir(parents=True, exist_ok=True)
    if legacy_date_only:
        candidate = reports_root / f"{date}-nightshift-report.md"
        candidate.write_text(content, encoding="utf-8")
        return candidate
    encoded = content.encode("utf-8")
    base = f"{date}-nightshift-report-{spec_id}"
    candidate = reports_root / f"{base}.md"
    if candidate.exists():
        if candidate.read_bytes() == encoded:
            return candidate
        n = 2
        while True:
            candidate = reports_root / f"{base}-run{n}.md"
            if not candidate.exists():
                break
            n += 1
    candidate.write_text(content, encoding="utf-8")
    return candidate


def _resolve_report_path(filename: str) -> tuple[Path, Path]:
    root = _project_root_for_reports()
    if root is None:
        raise HTTPException(status_code=503, detail="reports not configured")
    if ".." in Path(filename).parts or filename.startswith("/") or filename.startswith("\\"):
        raise HTTPException(status_code=400, detail="invalid path")
    # SPEC-071 R7: realpath-normalize BOTH sides before the containment check so
    # a firmlink/symlink (e.g. macOS Dropbox) on one side can't defeat it.
    root = Path(os.path.realpath(str(root)))
    candidate = Path(os.path.realpath(str(root / filename)))
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="path escapes project root")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="report not found")
    return root, candidate


# BUG-340: the board is often started by a supervisor (launchd) whose PATH is
# `/usr/bin:/bin:/usr/sbin:/sbin`, so `shutil.which("code")` finds nothing even
# though VS Code is installed. These are the places its `code` launcher lives;
# the first is what `/usr/local/bin/code` symlinks to, so it survives a missing
# PATH entry and a missing symlink alike.
_VSCODE_CLI_CANDIDATES: tuple[str, ...] = (
    "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "~/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "/usr/local/bin/code",
    "/opt/homebrew/bin/code",
)
_VSCODE_LAUNCH_WAIT_S = 3.0


def _find_vscode_cli() -> Optional[str]:
    """Resolve the `code` launcher: PATH first, then the known install locations."""
    found = shutil.which("code")
    if found:
        return found
    for candidate in _VSCODE_CLI_CANDIDATES:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    return None


def _open_in_vscode(path: Path) -> dict:
    target = str(path.resolve())
    # SPEC-071 R8: a path that still carries an unresolved path token must never
    # reach the shell — refuse rather than open a garbage path. Path tokens are
    # resolved at egress; a residual '{{' here means a resolution bug upstream.
    if "{{" in target:
        raise HTTPException(
            status_code=400,
            detail="unresolved path token in target — refusing to open",
        )
    code_bin = _find_vscode_cli()
    if code_bin:
        cmd = [code_bin, "-n", target]
    elif sys.platform == "darwin":
        # No `-n` here (BUG-340): `open -n -a` starts a second app instance that
        # hands off to the running one and drops the file argument, leaving VS
        # Code up without the file. Plain `-a` delivers the file to the app.
        cmd = ["open", "-a", "Visual Studio Code", target]
    else:
        raise HTTPException(status_code=503, detail="VS Code CLI not found")
    with tempfile.TemporaryFile() as launcher_stderr:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=launcher_stderr,
                stdin=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"failed to open VS Code: {e}")
        # The launchers hand the file to the app and exit within a moment. A
        # non-zero exit in that window is a failed launch, not a success; a
        # launcher still running after the window is left to finish detached.
        try:
            returncode = proc.wait(timeout=_VSCODE_LAUNCH_WAIT_S)
        except subprocess.TimeoutExpired:
            returncode = 0
        if returncode != 0:
            launcher_stderr.seek(0)
            tail = launcher_stderr.read()[-300:].decode("utf-8", "replace").strip()
            raise HTTPException(
                status_code=500,
                detail=(
                    f"failed to open VS Code: {Path(cmd[0]).name} exited with "
                    f"status {returncode}" + (f": {tail}" if tail else "")
                ),
            )
    return {"ok": True, "path": target, "launcher": cmd[0]}


def _reveal_in_finder(path: Path) -> dict:
    """SPEC-345 R1: reveal a spec's file in Finder via `open -R <path>`.

    Mirrors `_open_in_vscode`'s spec-ID-to-path resolution and unresolved-
    path-token refusal; darwin-only (no non-`code`-CLI fallback exists for
    Finder the way `_open_in_vscode` falls back to `open -a`).
    """
    target = str(path.resolve())
    if "{{" in target:
        raise HTTPException(
            status_code=400,
            detail="unresolved path token in target — refusing to open",
        )
    if sys.platform != "darwin":
        raise HTTPException(status_code=503, detail="Finder reveal only supported on macOS")
    cmd = ["open", "-R", target]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"failed to reveal in Finder: {e}")
    return {"ok": True, "path": target}


def _open_in_terminal(path: Path) -> dict:
    """SPEC-345 R2: open a new Terminal.app window rooted at a spec file's
    *parent* directory.

    The directory is never concatenated into a shell string by this process:
    it is handed to `osascript` as a trailing argv element (`--` separated),
    and the AppleScript itself applies `quoted form of` to produce a
    POSIX-shell-safe token before building the `cd '<dir>' && ...` command
    that Terminal's own shell will run. `subprocess.Popen` is called with an
    argv list and `shell=False` (the default) throughout — no unsanitized
    string concatenation into a shell command ever occurs in this process.
    """
    target = str(path.resolve())
    if "{{" in target:
        raise HTTPException(
            status_code=400,
            detail="unresolved path token in target — refusing to open",
        )
    if sys.platform != "darwin":
        raise HTTPException(status_code=503, detail="Terminal open only supported on macOS")
    directory = str(Path(target).parent)
    script = (
        "on run argv\n"
        '  tell application "Terminal"\n'
        '    do script ("cd " & quoted form of (item 1 of argv))\n'
        "    activate\n"
        "  end tell\n"
        "end run"
    )
    cmd = ["osascript", "-e", script, "--", directory]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"failed to open Terminal: {e}")
    return {"ok": True, "path": target}


@app.get("/api/reports")
def get_reports() -> list[dict]:
    """List every Markdown file inside any `reports/` directory in the project,
    not just `.nightshift/reports/`. Agents tend to drop reports next to the
    artifact they reviewed (e.g. `App/<Package>/reports/...`)."""
    root = _project_root_for_reports()
    if root is None:
        return []
    read_set = _load_read_set()
    result = []
    for path in _iter_report_files(root):
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        rel_str = str(rel)
        try:
            stat = path.stat()
        except OSError:
            continue
        identity = _parse_report_identity(path.name)
        result.append({
            "filename": rel_str,        # unique identifier (path under project root)
            "name": path.name,           # short display name
            "mtime": stat.st_mtime,
            "is_read": rel_str in read_set,
            # SPEC-343 R2: parsed spec/run attribution for the new naming
            # convention; None/None for legacy date-only reports (unaffected).
            "spec_id": identity["spec_id"],
            "run_suffix": identity["run_suffix"],
        })
    # Newest first by mtime
    result.sort(key=lambda r: r["mtime"], reverse=True)
    return result


@app.get("/api/report/{filename:path}")
def get_report(filename: str) -> dict:
    """Read a single report by its project-relative path (slashes allowed)."""
    _, candidate = _resolve_report_path(filename)
    return {"filename": filename, "content": candidate.read_text(encoding="utf-8")}


@app.post("/api/open/spec/{spec_id}")
def open_spec_in_vscode(spec_id: str) -> dict:
    path = cache.get_path(spec_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    return _open_in_vscode(path)


@app.post("/api/open/spec/{spec_id}/finder")
def open_spec_in_finder(spec_id: str) -> dict:
    path = cache.get_path(spec_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    return _reveal_in_finder(path)


@app.post("/api/open/spec/{spec_id}/terminal")
def open_spec_in_terminal(spec_id: str) -> dict:
    path = cache.get_path(spec_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    return _open_in_terminal(path)


@app.post("/api/open/report/{filename:path}")
def open_report_in_vscode(filename: str) -> dict:
    _, candidate = _resolve_report_path(filename)
    return _open_in_vscode(candidate)


# SPEC-303 R8: `/api/worktree-status` is polled every 10 seconds and ran up to
# three `git` subprocesses per registered worktree — 3.7-8.1 s measured against
# 70 registered worktrees. The answer only changes when the worktree listing,
# one of their spec files, or main's own statuses change, so it is memoized
# against exactly those inputs. A repeat poll on an unchanged repository costs
# one subprocess (the listing) regardless of how many worktrees exist.
_worktree_status_cache: dict = {"signature": None, "value": None}
_worktree_status_lock = threading.Lock()


def reset_worktree_status_cache() -> None:
    """Drop the memo. Exposed for tests and for `/api/refresh`."""
    with _worktree_status_lock:
        _worktree_status_cache["signature"] = None
        _worktree_status_cache["value"] = None


def _worktree_specs_signature(worktrees: list[dict], rel_specs: Path) -> tuple:
    """Spec-file mtimes across every worktree — no subprocess, no file read."""
    stamps = []
    for wt in worktrees:
        wt_path = wt.get("worktree", "")
        if not wt_path:
            continue
        specs_dir = Path(wt_path) / rel_specs
        try:
            with os.scandir(specs_dir) as iterator:
                files = tuple(sorted(
                    (entry.name, entry.stat().st_mtime)
                    for entry in iterator
                    if entry.name.endswith(".md")
                ))
        except OSError:
            files = ()
        stamps.append((wt_path, files))
    return tuple(stamps)


@app.get("/api/worktree-status")
def get_worktree_status() -> dict:
    """For each spec, report any worktree (other than the board's working tree)
    where the spec has a different `status:` than what the board sees on main.

    Returns: { spec_id: [{ "branch": str, "status": str, "path": str }, ...] }
    Only specs with at least one differing worktree are included.
    """
    # Use the cache's current specs directory. In tests/imported usage there is
    # no module-level `specs_dir` global from __main__.
    cur_specs_dir = cache._specs_dir
    project_root = (cur_specs_dir.parent.parent if cur_specs_dir.name == "specs" else cur_specs_dir.parent)
    try:
        result = subprocess.run(
            ["git", "-C", str(project_root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=2,
        )
    except Exception:
        return {}
    if result.returncode != 0:
        return {}

    # Parse `git worktree list --porcelain` output. Records separated by blank lines.
    worktrees: list[dict] = []
    current: dict = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            if current.get("worktree"):
                worktrees.append(current)
            current = {}
            continue
        key, _, val = line.partition(" ")
        if key in ("worktree", "branch", "HEAD"):
            current[key] = val
    if current.get("worktree"):
        worktrees.append(current)

    # Build {spec_id: status} for the board's main view (uses cache)
    main_statuses = {f.get("id"): f.get("status") for f in cache.get_all_frontmatter() if f.get("id")}
    main_path = str(project_root.resolve())

    out: dict[str, list[dict]] = {}
    rel_specs = cur_specs_dir.relative_to(project_root)  # e.g. ".nightshift/specs"
    rel_specs_str = str(rel_specs) + "/"

    # SPEC-303 R8: everything the answer depends on, gathered without spawning
    # a single further subprocess. Unchanged inputs return the memo.
    signature = (
        result.stdout,
        _worktree_specs_signature(worktrees, rel_specs),
        tuple(sorted(main_statuses.items())),
    )
    with _worktree_status_lock:
        if _worktree_status_cache["signature"] == signature:
            return dict(_worktree_status_cache["value"] or {})
    for wt in worktrees:
        wt_path = wt.get("worktree", "")
        if not wt_path or os.path.realpath(wt_path) == os.path.realpath(main_path):
            continue
        wt_specs_dir = Path(wt_path) / rel_specs
        if not wt_specs_dir.exists():
            continue
        branch = (wt.get("branch") or "").replace("refs/heads/", "") or "(detached)"
        wt_head = wt.get("HEAD", "")

        # Only surface specs actually modified in this worktree branch — not all
        # specs whose status merely differs because main moved forward since the
        # worktree was created.  Compute the set of spec filenames changed between
        # the merge-base and the worktree HEAD, plus any uncommitted working-tree
        # changes. If the git calls succeed we use this as a filter; on failure we
        # fall back to the original behaviour (scan all specs).
        use_git_filter = False
        modified_spec_names: set[str] = set()
        try:
            mb = subprocess.run(
                ["git", "-C", str(project_root), "merge-base", "HEAD", wt_head],
                capture_output=True, text=True, timeout=2,
            )
            if mb.returncode == 0 and mb.stdout.strip():
                dd = subprocess.run(
                    ["git", "-C", str(project_root), "diff", "--name-only",
                     mb.stdout.strip(), wt_head, "--", rel_specs_str],
                    capture_output=True, text=True, timeout=2,
                )
                for f in dd.stdout.splitlines():
                    if f.endswith(".md"):
                        modified_spec_names.add(Path(f).name)
            # Include uncommitted working-directory changes inside the worktree
            ud = subprocess.run(
                ["git", "-C", wt_path, "diff", "--name-only", "HEAD", "--", rel_specs_str],
                capture_output=True, text=True, timeout=2,
            )
            for f in ud.stdout.splitlines():
                if f.endswith(".md"):
                    modified_spec_names.add(Path(f).name)
            use_git_filter = True
        except Exception:
            pass

        with os.scandir(wt_specs_dir) as entries:
            for entry in entries:
                if not entry.name.endswith(".md"):
                    continue
                if use_git_filter and entry.name not in modified_spec_names:
                    continue
                try:
                    fm, _ = _parse_spec_file(Path(entry.path))
                except Exception:
                    continue
                spec_id = fm.get("id")
                wt_status = fm.get("status")
                if not spec_id or not wt_status:
                    continue
                if main_statuses.get(spec_id) == wt_status:
                    continue  # same as main, don't surface
                out.setdefault(spec_id, []).append({
                    "branch": branch,
                    "status": wt_status,
                    "path": wt_path,
                })
    with _worktree_status_lock:
        _worktree_status_cache["signature"] = signature
        _worktree_status_cache["value"] = out
    return dict(out)


@app.post("/api/reports/read")
def mark_report_read(payload: dict) -> dict:
    filename = payload.get("filename", "")
    if not filename:
        raise HTTPException(status_code=400, detail="filename required")
    read_set = _load_read_set()
    read_set.add(filename)
    _save_read_set(read_set)
    return {"ok": True}


@app.post("/api/reports/read-all")
def mark_all_reports_read() -> dict:
    root = _project_root_for_reports()
    if root is None:
        raise HTTPException(status_code=503, detail="reports not configured")
    read_set = _load_read_set()
    count = 0
    for path in _iter_report_files(root):
        rel = str(path.relative_to(root))
        if rel not in read_set:
            read_set.add(rel)
            count += 1
    _save_read_set(read_set)
    return {"ok": True, "count": count}


# ---------------------------------------------------------------------------
# Embedded frontend
# ---------------------------------------------------------------------------

# HTML_TEMPLATE is owned by nightshift_viewer.presentation.

# ---------------------------------------------------------------------------
# SPEC-070: Static board snapshot exporter
# ---------------------------------------------------------------------------

class ExportLeakError(ValueError):
    """Raised when export_board_html detects a residual absolute path in the HTML.

    The export is blocked before the caller can write it — fail-closed (AC7).
    ``leaks`` carries the list of offending strings for diagnostic messages.
    """

    def __init__(self, leaks: list[str]) -> None:
        self.leaks = leaks
        super().__init__(
            f"export blocked: {len(leaks)} residual absolute path(s) detected: "
            + ", ".join(repr(l) for l in leaks[:3])
        )


# CDN URLs for libs that must be inlined for offline use (AC2/AC6).
_LIB_URLS = {
    "marked": "https://cdn.jsdelivr.net/npm/marked@9.1.6/marked.min.js",
    "vis_network": "https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js",
}

# CDN <script src="..."> strings to remove from the template (replaced by inlined versions).
_REMOVE_SCRIPT_SRCS = [
    '<script src="https://cdn.jsdelivr.net/npm/sortablejs@1.15.2/Sortable.min.js"></script>',
    '<script src="https://cdn.jsdelivr.net/npm/marked@9.1.6/marked.min.js"></script>',
    '<script src="https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>',
]

# Google Fonts <link> to remove (offline export must not load external fonts).
_REMOVE_GOOGLE_FONTS = (
    '<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">'
)


def _default_lib_fetcher(url: str) -> bytes:
    """Download a JS library from a CDN URL. Raises on failure."""
    import urllib.request
    import urllib.error
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return r.read()
    except Exception as exc:
        raise RuntimeError(
            f"[board export] failed to fetch {url}: {exc}\n"
            "  Run with a network connection, or provide a lib_fetcher stub."
        ) from exc


def _build_graph_data(
    specs: list[dict],
    dependency_resolution: DependencyResolution | None = None,
    *, qualified_data: dict | None = None,
) -> dict:
    """Build the /api/graph payload from a list of frontmatter dicts."""
    nodes = []
    for s in specs:
        sid = s.get("id")
        if not sid:
            continue
        title = s.get("_title", sid)
        graph_title = _graph_display_title(sid, title)
        short_title = graph_title[:20] if len(graph_title) > 20 else graph_title
        nodes.append({
            "id": sid,
            "label": f"{sid}\n{short_title}",
            "status": s.get("status", "draft"),
            "group": s.get("status", "draft"),
            "provides": s.get("provides") or [],
            "requires": s.get("requires") or [],
            "touches": s.get("touches") or [],
            "parent": s.get("parent"),
            "type": s.get("type"),
            "unlocks": [],
            "external": False,
        })
    local_ids = {str(node["id"]) for node in nodes}
    if dependency_resolution is not None:
        referenced = {
            str(dep)
            for spec in specs
            for dep in (spec.get("after") or [])
            if dep and str(dep) not in local_ids
        }
        for spec_id in sorted(referenced):
            record = dependency_resolution.resolved.get(spec_id)
            if record is None:
                continue
            nodes.append({
                "id": spec_id,
                "label": f"{spec_id}\n{record.project.name} · external",
                "status": record.status,
                "group": record.status,
                "provides": record.frontmatter.get("provides") or [],
                "requires": record.frontmatter.get("requires") or [],
                "touches": record.frontmatter.get("touches") or [],
                "parent": record.frontmatter.get("parent"),
                "type": record.frontmatter.get("type"),
                "unlocks": [],
                "external": True,
                "project": record.project.name,
                "project_path": str(record.project.path),
                "spec_path": str(record.spec_path),
                "port": record.project.port,
            })
    edges = []
    unlocks: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for s in specs:
        sid = s.get("id")
        if not sid:
            continue
        for dep in (s.get("after") or []):
            edges.append({"from": dep, "to": sid, "arrows": "to"})
            unlocks.setdefault(dep, []).append(sid)
    for node in nodes:
        node["unlocks"] = sorted(unlocks.get(node["id"], []))
    node_ids = {n["id"] for n in nodes}
    parent_edges = []
    for s in specs:
        sid = s.get("id")
        pid = s.get("parent")
        if sid and pid and pid in node_ids:
            parent_edges.append({"from": pid, "to": sid, "kind": "parent", "dashes": True})
    # SPEC-NS-KIT-352 R8: a superseded spec points at its local successor(s). Kept apart from
    # `edges` so it never feeds unlocks, blocks chips or the dependency reduction.
    from spec_frontmatter import parse_superseded_by
    superseded_edges = []
    for s in specs:
        sid = s.get("id")
        if not sid:
            continue
        for project, target in parse_superseded_by(s).targets:
            if project is None and target in node_ids and target != sid:
                superseded_edges.append({"from": sid, "to": target, "kind": "superseded_by"})
    qualified_data = qualified_data or {'nodes': [], 'edges': []}
    return {"nodes": nodes + qualified_data['nodes'], "edges": edges,
            "parent_edges": parent_edges, "qualified_edges": qualified_data['edges'],
            "superseded_edges": superseded_edges}


def export_board_html(
    specs_dir: Path,
    project: str,
    *,
    lib_fetcher=None,
    reports_dir: Optional[Path] = None,
    worktree_status: Optional[dict] = None,
    archive_observed_at: Optional[float] = None,
) -> str:
    """Build and return a self-contained static HTML snapshot of the board.

    Parameters
    ----------
    specs_dir:
        Path to the ``.nightshift/specs`` directory (or any flat specs dir).
    project:
        Project name string (used as the board title).
    lib_fetcher:
        ``(url: str) -> bytes`` callable used to download external JS libs.
        Defaults to a urllib-based downloader. Tests pass a stub.
    reports_dir:
        Path to a reports directory.  When supplied, all ``*.md`` files are
        scanned and their contents embedded in STATIC.reportContents.
        When ``None``, the sibling ``../reports`` of *specs_dir* is used if
        it exists, otherwise reports are omitted.
    worktree_status:
        Pre-built worktree status dict ``{spec_id: [{branch, status, path}]}``.
        When ``None`` the export uses an empty dict (no worktree overlays).
        Absolute ``path`` values are tokenized via ``path_vars.tokenize``
        before embedding.

    Raises
    ------
    ExportLeakError
        If the final HTML contains a residual absolute path outside a code
        fence/span (AC7 fail-closed gate).
    RuntimeError
        If lib_fetcher raises (download failed and no stub provided).
    """
    import sys as _sys
    _board_dir = Path(__file__).parent
    _sys.path.insert(0, str(_board_dir))

    # Lazy imports — only needed at export time, not at server startup.
    try:
        import path_vars as _pv
    except ImportError:
        _pv = None  # type: ignore[assignment]

    try:
        from validate_specs import _detect_leak_paths
    except ImportError:
        def _detect_leak_paths(text: str) -> list[str]:  # type: ignore[misc]
            return []

    fetcher = lib_fetcher or _default_lib_fetcher

    # ── 1. Gather spec data ─────────────────────────────────────────────
    _cache = _ExportSpecCache(specs_dir, archive_observed_at=archive_observed_at)
    _cache.warm()
    all_fm = _cache.get_all_frontmatter()

    # Bodies: dict spec_id → raw body markdown (token-bearing, NOT resolved)
    bodies: dict[str, str] = {}
    for fm in all_fm:
        sid = fm.get("id")
        if sid:
            b = _cache.get_body(sid)
            bodies[sid] = b or ""

    # Graph data
    graph_data = _build_graph_data(all_fm)

    # ── 2. Gather reports ───────────────────────────────────────────────
    _rdir: Optional[Path] = reports_dir
    if _rdir is None:
        candidate = specs_dir.parent / "reports"
        if candidate.is_dir():
            _rdir = candidate

    report_list: list[dict] = []
    report_contents: dict[str, str] = {}

    if _rdir is not None and _rdir.is_dir():
        for rpath in sorted(_rdir.rglob("*.md")):
            # SPEC-367: reports/_wip/ is gitignored, machine-local working state
            # (heartbeats, parent notes), not board content. Skipping it narrows what
            # is exported; the leak scan below still runs on everything that is.
            if "_wip" in rpath.relative_to(_rdir).parts:
                continue
            try:
                rel = str(rpath.relative_to(_rdir.parent))
                content = rpath.read_text(encoding="utf-8")
                report_list.append({
                    "filename": rel,
                    "name": rpath.name,
                    "mtime": rpath.stat().st_mtime,
                    "is_read": False,
                })
                report_contents[rel] = content
            except (OSError, ValueError):
                continue
        report_list.sort(key=lambda r: r["mtime"], reverse=True)

    # ── 3. Projects registry ────────────────────────────────────────────
    registry_path = specs_dir.parent / "projects-registry.json"
    if registry_path.is_file():
        try:
            registry_data = json.loads(registry_path.read_text(encoding="utf-8"))
        except Exception:
            registry_data = {"generated_at": None, "projects": []}
    else:
        registry_data = {"generated_at": None, "projects": []}

    # ── 4. Tokenize abs paths in worktree status and registry ───────────
    wt_status: dict = worktree_status if worktree_status is not None else {}

    # Build tokenization anchors once; used for both worktree paths and registry paths.
    if _pv is not None:
        home = str(Path.home())
        project_root = str(specs_dir.parent.parent if specs_dir.name == "specs" else specs_dir.parent)
        argo_home_val = _pv._argo_home(specs_dir) or ""
        _anchors: dict[str, str] = {
            "PROJECT_ROOT": project_root,
            "ARGO_HOME": argo_home_val,
            "HOME": home,
        }
        _anchors = {k: v for k, v in _anchors.items() if v}  # drop empty
    else:
        _anchors = {}

    # Tokenize worktree entry "path" fields
    if wt_status and _anchors:
        tokenized_wt: dict = {}
        for spec_id, entries in wt_status.items():
            new_entries = []
            for entry in entries:
                new_entry = dict(entry)
                if "path" in new_entry and new_entry["path"]:
                    new_entry["path"] = _pv.tokenize(new_entry["path"], _anchors)
                new_entries.append(new_entry)
            tokenized_wt[spec_id] = new_entries
        wt_status = tokenized_wt

    # Sanitize registry project "path" fields.
    # Registry entries may contain machine-specific absolute paths that can't be
    # fully tokenized (e.g. /sessions/<id>/mnt/... from Cortex VM mounts, or
    # /Users/... paths from the local machine).  The "path" field is only useful
    # for the live server (board-to-board navigation links).  In a static export
    # those links are always dead, so stripping the field removes the leak without
    # losing any useful information.
    if isinstance(registry_data.get("projects"), list):
        stripped_projects = []
        for proj in registry_data["projects"]:
            new_proj = dict(proj)
            new_proj["path"] = None  # strip abs path — useless in static mode
            stripped_projects.append(new_proj)
        registry_data = dict(registry_data)
        registry_data["projects"] = stripped_projects

    # ── 4b. SPEC-360: artifact index metadata, explanations and registry help ────
    # Metadata and state only — no artifact content is ever bundled, so the exported detail view
    # explains the limitation instead of trying the (nonexistent) content route.
    artifacts_meta: dict[str, dict] = {}
    explanations: dict[str, dict] = {}
    for fm in all_fm:
        sid = fm.get("id")
        if not sid:
            continue
        try:
            a_state, a_entries, a_detail = _cache.get_artifact_index(sid)
        except KeyError:
            a_state, a_entries, a_detail = "missing", [], ""
        if a_state != "missing":
            artifacts_meta[sid] = {"entries": a_entries, "state": a_state, "detail": a_detail}
        explanation = _cache.get_explanation(sid)
        if explanation is not None:
            explanations[sid] = explanation
    try:
        from vocabulary import load_registry as _load_registry
        vocabulary_blob = {
            "registry_version": _load_registry()["version"],
            "concepts": [
                {"key": c["key"], "short_help": c.get("short_help") or c.get("definition") or ""}
                for c in _load_registry()["concepts"] if isinstance(c, dict) and c.get("key")
            ],
        }
    except Exception:
        vocabulary_blob = {"registry_version": 0, "concepts": []}

    # ── 5. Build STATIC blob ────────────────────────────────────────────
    search_observed_at = board_search.archive_observation(archive_observed_at)
    if search_observed_at is None:
        search_observed_at = time.time()
    search_project = _cache._search_project_code if _cache._search_project_code is not None else _search_project_code(specs_dir)
    search_metadata_policy = _spec_metadata_payload(specs_dir)
    static_blob = {
        "specs": all_fm,
        "searchProject": search_project,
        "searchObservedAt": search_observed_at,
        "specMetadata": search_metadata_policy,
        "bodies": bodies,
        "artifacts": artifacts_meta,
        "explanations": explanations,
        "vocabulary": vocabulary_blob,
        "graph": graph_data,
        "loopObservability": compute_loop_observability(None) if compute_loop_observability else {},
        "reports": report_list,
        "reportContents": report_contents,
        "registry": registry_data,
        "worktreeStatus": wt_status,
    }
    # ── AC7 pre-check: fail-closed leak detection ───────────────────────
    #
    # Two separate checks, because body/report text and structured data have
    # different code-fence semantics:
    #
    # A. Raw body + report content (before JSON encoding):
    #    _detect_leak_paths uses newline-based code-fence masking. Once text is
    #    JSON-dumped, real newlines become literal \n (two chars) and the masking
    #    breaks — abs paths inside fences produce spurious false positives. Run on
    #    the raw text so code-fence exemptions work correctly.
    #
    # B. Structured data (specs/frontmatter, graph, reports list, registry,
    #    worktreeStatus) as a JSON serialization. These components contain no
    #    markdown code fences, so JSON-encoding does not introduce false positives.
    #    Any abs path here is a genuine leak (e.g. registry paths from
    #    /sessions/... hosts, frontmatter fields, graph node metadata).
    _pre_leaks: list[str] = []

    # A. Raw bodies and report contents
    for _sid, _body_text in bodies.items():
        _pre_leaks.extend(_detect_leak_paths(_body_text))
    for _rkey, _rcontent in report_contents.items():
        _pre_leaks.extend(_detect_leak_paths(_rcontent))

    # B. Structured blob components (no code fences — every hit is a real leak)
    _struct_json = json.dumps(
        {
            "specs": all_fm,
            "searchProject": search_project,
            "searchObservedAt": search_observed_at,
            "specMetadata": search_metadata_policy,
            "artifacts": artifacts_meta,
            "explanations": explanations,
            "graph": graph_data,
            "reports": report_list,
            "registry": registry_data,
            "worktreeStatus": wt_status,
        },
        ensure_ascii=False,
        default=str,
    )
    _pre_leaks.extend(_detect_leak_paths(_struct_json))

    if _pre_leaks:
        raise ExportLeakError(_pre_leaks)

    static_json = json.dumps(static_blob, ensure_ascii=False, default=str)

    # ── 6. Download and inline external JS libs ─────────────────────────
    marked_js = fetcher(_LIB_URLS["marked"]).decode("utf-8", errors="replace")
    vis_js = fetcher(_LIB_URLS["vis_network"]).decode("utf-8", errors="replace")

    # ── 7. Patch HTML_TEMPLATE ──────────────────────────────────────────
    html = HTML_TEMPLATE
    html = html.replace("\"__SPEC_ID_STRICT_RE__\"", json.dumps(spec_id_grammar.STRICT_ID_JS_PATTERN))
    html = html.replace("__PROJECT__", project)
    html = html.replace("__STATUS_COLUMNS_JSON__", status_columns_json)
    html = html.replace("__PROJECT_KEY__", project)
    html = html.replace('"__ARCHIVE_OBSERVED_AT_JSON__"', json.dumps(search_observed_at))

    # Remove Google Fonts link (AC6 — no external resources)
    html = html.replace(_REMOVE_GOOGLE_FONTS, "")

    # Remove CDN <script src="..."> tags for libs we inline + SortableJS
    for tag in _REMOVE_SCRIPT_SRCS:
        html = html.replace(tag, "")

    # Build the injection block: STATIC blob + lib inlining + fetch shim + Sortable stub
    shim_js = _build_static_shim(static_json, marked_js, vis_js)

    # Inject the shim immediately before the first <script> that uses the data.
    # The first non-CDN <script> block begins after the CDN tags on line 2201.
    # We look for the "<script>" that opens the main JS block (after the CDN lines).
    _inject_marker = "<script>\nconst COLUMNS = __STATUS_COLUMNS_JSON__;"
    # After template substitution, COLUMNS is already filled in, so look for the result:
    _inject_marker_resolved = f"<script>\nconst COLUMNS = {status_columns_json};"
    if _inject_marker_resolved in html:
        html = html.replace(
            _inject_marker_resolved,
            shim_js + "\n" + _inject_marker_resolved,
        )
    else:
        # Fallback: inject right before </body>
        html = html.replace("</body>", shim_js + "\n</body>")

    # Note: AC7 leak detection was already run above on raw bodies/reports
    # (before JSON encoding). No further scan of the final HTML is needed —
    # the JSON-escaped blob is not human-readable text and would produce false
    # negatives (code-fence masking breaks on \n-escaped newlines).

    return html


def _build_static_shim(static_json: str, marked_js: str, vis_js: str) -> str:
    """Compatibility adapter: supply the shared search contract to the pure viewer."""
    return render_static_shim(static_json, marked_js, vis_js, search_javascript=board_search.javascript())


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Nightshift Board — local Kanban for specs")
    parser.add_argument("--port", type=int, default=None,
                        help="Port (default: hash-based per project, range 7800-7999)")
    parser.add_argument("--print-port", action="store_true",
                        help="Print the resolved port and exit without starting the board")
    parser.add_argument("--open", action="store_true", dest="open_browser",
                        help="Auto-open browser after startup")
    parser.add_argument("--specs", type=str, default=None,
                        help="Override specs directory path")
    parser.add_argument("--export", type=str, default=None, metavar="PATH.html",
                        help="Write a self-contained static HTML snapshot and exit")
    parser.add_argument("--summary", action="store_true",
                        help="Print reconciled spec frontmatter as JSON and exit")
    args = parser.parse_args()

    specs_dir = Path(args.specs).resolve() if args.specs else Path(__file__).parent / "specs"
    if not specs_dir.exists():
        print(f"✗ Specs dir not found: {specs_dir}")
        sys.exit(1)

    # When deployed as .nightshift/specs, go up two levels to reach project root
    project_root = _project_root_for_specs_dir(specs_dir)
    # SPEC-417-002: the name and port formulas live in board_ctl.py (FastAPI-free) so the
    # read-side client and this launcher can never disagree.
    from board_ctl import default_port_for_name, project_name_for_root
    project_name = project_name_for_root(project_root)

    # One derivation serves both startup and the launcher's readiness probe.
    port = args.port if args.port is not None else default_port_for_name(project_name)
    if args.print_port:
        print(port)
        sys.exit(0)

    try:
        board_branch = _validate_board_branch(project_root, specs_dir.parent / "config.yaml")
    except BoardBranchError as exc:
        print(f"✗ Board branch validation failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.export:
        # Static export mode — write HTML and exit, no server started.
        out_path = Path(args.export)
        try:
            html = export_board_html(specs_dir, project_name)
        except ExportLeakError as exc:
            print(f"✗ Export blocked: {exc}", file=sys.stderr)
            sys.exit(1)
        except RuntimeError as exc:
            print(f"✗ Export failed: {exc}", file=sys.stderr)
            sys.exit(1)
        out_path.write_text(html, encoding="utf-8")
        print(f"✓ Exported {out_path} ({out_path.stat().st_size // 1024} KB)")
        sys.exit(0)

    board_port = port  # SPEC-371-003 R4: module global for board_url auto-fill

    _bootstrap_start = time.monotonic()
    status_store = performance_registry.measure(
        "startup.status_store",
        lambda: StatusStore.for_specs_dir(specs_dir) if StatusStore is not None else None,
    )
    cache = SpecCache(specs_dir, status_store=status_store)
    cache.warm()
    performance_registry.record("startup.bootstrap", time.monotonic() - _bootstrap_start)

    if args.summary:
        print(json.dumps(cache.get_all_frontmatter(), default=str))
        sys.exit(0)

    reports_dir = specs_dir.parent / "reports"
    reads_file = specs_dir.parent / "board-reads.json"

    # SPEC-078/079: apply per-project column override; print startup note if active
    _override_note = _apply_column_override(specs_dir.parent / "config.yaml")

    count = len(cache.get_all_frontmatter())
    print(f"▸ NIGHTSHIFT BOARD — {project_name} — {count} specs")
    if _override_note:
        print(f"  {_override_note}")
    print(f"  branch: {board_branch}")
    if status_store is not None:
        print(f"  status store: {status_store.db_path}")
    print(f"  http://localhost:{port}")
    print("  stop: Ctrl+C")

    if args.open_browser:
        import threading
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{port}")).start()

    @app.on_event("startup")
    async def _record_http_ready() -> None:
        # Binding completed; the launcher separately proves a health response.
        performance_registry.record("startup.http_ready", 0.0)

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
