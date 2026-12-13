"""Native execution composition; no verifier, viewer or delivery imports.

The original sample admission, setup, advisory lease and capture algorithms are
shared by the legacy facade and the native child entrypoint. Lifecycle authority
and domain receipt enrollment remain with their existing owners.
"""
from __future__ import annotations
import contextlib
import hashlib
import json
import math
import os
import shlex
import sys
import time as _time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Iterable, Mapping, Callable
from execution_context import resolve_kit_root
from . import native_capture, native_context, native_evidence, native_ledger, native_timing
from .native_evidence import canonical_json, identity_digest, utc_now, _parse_iso, _positive
from .native_context import capture_verifier_footprint, _ledger_git
from .native_ledger import _check_ledger_owner, _new_ledger_promotion_owner

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('native backend source is linked')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('native backend source changed after import')
    return digest


@dataclass(frozen=True)
class SampleServices:
    preflight_verification_destinations: Callable
    _verification_launch_admission: Callable
    _suite_sample_stem: Callable
    verification_environment_setup: Callable
    persist_private: Callable
    _run_suite_sample: Callable
    _record_gate_wait: Callable
    load_heavy_config: Callable
    is_heavy_command: Callable
    CoordinatorLeaseStore: Callable
    lease_session_id: Callable
    heavy_suite_lease: Callable
    resolve_kit_root: Callable


HEAVY_LEASE_KEY = os.path.join(os.path.realpath(os.path.expanduser("~")), ".agent-chat-mcp", ".nightshift-heavy-suite")


HEAVY_DEFAULTS: dict[str, Any] = {"command_patterns": ("xcodebuild",), "wait_limit_s": 1800.0, "poll_s": 5.0}


class LeaseUnavailable(RuntimeError):
    """The coordinator lease could not be taken; callers fail open (SPEC-NS-KIT-001 R5)."""


def load_heavy_config(config_path: Path | None) -> dict[str, Any]:
    """`heavy_suite:` block of config.yaml (commands matching a pattern are heavy), with defaults."""
    config = dict(HEAVY_DEFAULTS)
    if config_path is None:
        return config
    try:
        import yaml

        for document in yaml.safe_load_all(config_path.read_text(encoding="utf-8")):
            block = document.get("heavy_suite") if isinstance(document, dict) else None
            if isinstance(block, dict):
                for key in HEAVY_DEFAULTS:
                    if block.get(key) is not None:
                        config[key] = block[key]
    except Exception:  # noqa: BLE001 - a malformed config keeps the defaults
        return dict(HEAVY_DEFAULTS)
    return config


def is_heavy_command(command: str, patterns: Iterable[str]) -> bool:
    return any(pattern and pattern in command for pattern in patterns)


class CoordinatorLeaseStore:
    """Real adapter. The read side mirrors hooks/main-freeze.sh (read-only sqlite, same
    liveness/expiry rule). Kit code has no coordinator write path, so a free lease cannot be
    claimed from here: a session that claimed the key through the coordinator holds the lease; a
    free key makes acquire() raise LeaseUnavailable and the caller fails open with a warning; a
    live lease held by another session is honoured (the waiter records gate wait)."""

    def __init__(self, db_path: str | None = None, key: str = HEAVY_LEASE_KEY, *, now: Any = None) -> None:
        self.db_path = db_path or os.environ.get("AGENT_CHAT_LOCAL_COORDINATOR_DB") or os.path.expanduser(
            "~/.agent-chat-mcp/local-coordinator.db")
        self.key, self._now = key, now or (lambda: datetime.now(timezone.utc))

    def holder(self) -> tuple[str | None, set[str]]:
        """(live holder session id or None, coordinator session ids that are this caller)."""
        import sqlite3
        from urllib.parse import quote

        try:
            con = sqlite3.connect(f"file:{quote(self.db_path)}?mode=ro", uri=True, timeout=0.2)
            try:
                row = con.execute(
                    "SELECT c.session_id, c.expires_at, s.status FROM local_path_claims c "
                    "LEFT JOIN local_sessions s ON s.session_id = c.session_id WHERE c.canonical_path = ?",
                    (self.key,)).fetchone()
                mine: set[str] = set()
                override = os.environ.get("NIGHTSHIFT_COORDINATOR_SESSION", "").strip()
                if override:  # same identity resolution as hooks/main-freeze.sh
                    mine.add(override)
                else:
                    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "HERMES_SESSION_ID"):
                        external = os.environ.get(name, "").strip()
                        if external:
                            mine.update(r[0] for r in con.execute(
                                "SELECT session_id FROM local_sessions WHERE external_id = ? AND status != 'ended'",
                                (external,)))
                            break
            finally:
                con.close()
        except Exception as error:  # noqa: BLE001 - any read failure is an advisory outage
            raise LeaseUnavailable(f"coordinator store unreadable ({type(error).__name__})") from error
        if not row or row[2] in (None, "ended"):
            return None, mine
        try:
            expires = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
        except ValueError:
            return None, mine
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return (str(row[0]) if expires > self._now() else None), mine

    def acquire(self, session: str) -> str | None:
        holder, mine = self.holder()
        if holder is not None and (holder == session or holder in mine):
            return None  # this session claimed the key (a coordinator path claim): it holds the lease
        if holder is not None:
            return holder
        raise LeaseUnavailable("lease not claimed and kit code has no coordinator write path; "
                               "claim the key through the coordinator before a heavy suite")

    def release(self, session: str) -> None:
        return None


def lease_session_id() -> str:
    for name in ("NIGHTSHIFT_COORDINATOR_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "HERMES_SESSION_ID"):
        if os.environ.get(name, "").strip():
            return os.environ[name].strip()
    return f"pid-{os.getpid()}"


@contextlib.contextmanager
def heavy_suite_lease(
    store: Any, *, session: str, wait_limit_s: float = 1800.0, poll_s: float = 5.0,
    clock: Any = _time.monotonic, sleep: Any = _time.sleep,
):
    """Serialise heavy suites per host (R1). Yields {acquired, fail_open, gate_wait_s, warning}.

    Waiting is bounded; an outage, a wait past the limit or any store error fails open with a
    warning on stderr (advisory lease, like SPEC-NS-KIT-001)."""
    info: dict[str, Any] = {"acquired": False, "fail_open": False, "gate_wait_s": 0.0, "warning": None}
    started = clock()
    try:
        while True:
            holder = store.acquire(session)
            if holder is None:
                info["acquired"] = True
                break
            if clock() - started >= wait_limit_s:
                info.update(fail_open=True, warning=f"heavy-suite lease still held by {holder} after {wait_limit_s:g}s")
                break
            sleep(poll_s)
    except Exception as error:  # noqa: BLE001 - lease outage never blocks the suite
        info.update(fail_open=True, warning=f"heavy-suite lease unavailable ({error})")
    info["gate_wait_s"] = round(clock() - started, 3)
    if info["warning"]:
        print(f"[nightshift heavy-suite lease] WARNING: {info['warning']}; running without the lease (advisory)",
              file=sys.stderr)
    try:
        yield info
    finally:
        if info["acquired"]:
            with contextlib.suppress(Exception):
                store.release(session)


def _record_gate_wait(metrics_dir: Path, spec_id: str, waited_s: float) -> None:
    from nightshift_verification import native_timing as record_metrics

    try:
        sidecar = record_metrics.load_timing_sidecar(record_metrics.timing_sidecar_path(metrics_dir, spec_id))
        before = sidecar["stages"].get("coordination_gate_wait")
        total = (before if _positive(before) else 0.0) + waited_s
        record_metrics.publish_timing_record(metrics_dir, spec_id, "stage",
                                            {"stage": "coordination_gate_wait", "seconds": round(total, 3)})
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"suite-sample: could not record gate wait: {exc}", file=sys.stderr)


def run_suite_sample(command: list[str], *, spec_id: str, arm: str, suite: str, sample: int, metrics_dir: Path, xcode: bool=False, output_dir: Path | None=None, heavy: bool=False, lease_store: Any=None, heavy_config: Mapping[str, Any] | None=None, economics_context: Mapping[str, Any] | None=None, economics_binding: Path | None=None, read_only_arms: Iterable[Path]=(), temporary_dir: Path | None=None, native_timeout_s: float | None=None, dispatch_plan: Mapping[str, Any] | None=None, source_review: Mapping[str, Any] | None=None, services: SampleServices) -> int:
    """Run a suite command transparently and record one sample; return its exit code.

    SPEC-NS-KIT-002-007: a heavy command (config `heavy_suite.command_patterns`) first takes the
    per-host advisory lease and records its gate wait as the `coordination_gate_wait` stage; the
    sample's wall time starts after acquisition. With `output_dir` the full output is persisted
    privately before a bounded summary (path, sha256, head/tail, exit marker) is printed."""
    preflight_verification_destinations = services.preflight_verification_destinations
    _verification_launch_admission = services._verification_launch_admission
    _suite_sample_stem = services._suite_sample_stem
    verification_environment_setup = services.verification_environment_setup
    persist_private = services.persist_private
    _run_suite_sample = services._run_suite_sample
    _record_gate_wait = services._record_gate_wait
    load_heavy_config = services.load_heavy_config
    is_heavy_command = services.is_heavy_command
    CoordinatorLeaseStore = services.CoordinatorLeaseStore
    lease_session_id = services.lease_session_id
    heavy_suite_lease = services.heavy_suite_lease
    resolve_kit_root = services.resolve_kit_root
    import execution_context as preflight
    from source_compliance import launch
    try:
        launch(dispatch_plan, source_review, arm=arm, command=command, root=Path.cwd())
    except (ValueError, OSError) as error:
        print(f'suite-sample: {error}; child not launched', file=sys.stderr)
        return 78
    read_only_arms = tuple(read_only_arms)
    timeout_options = {'dispatch_plan': dispatch_plan, 'source_review': source_review}
    if native_timeout_s is not None:
        timeout_options['native_timeout_s'] = native_timeout_s
    try:
        if native_timeout_s is not None and (type(native_timeout_s) not in (int, float) or not math.isfinite(native_timeout_s) or native_timeout_s <= 0):
            raise ValueError('native timeout must be finite and positive')
        _suite_sample_stem(spec_id, arm, suite, sample)
    except ValueError as error:
        print(f'suite-sample: {error}', file=sys.stderr)
        return 64
    try:
        preflight_verification_destinations(metrics_dir=metrics_dir, output_dir=output_dir, read_only_arms=read_only_arms, temporary_dir=temporary_dir)
        admission = _verification_launch_admission(Path.cwd(), spec_id=spec_id, run_id=os.environ.get('NIGHTSHIFT_RUN_ID', 'manual'), command=command[2] if len(command) == 3 and command[:2] in (['bash', '-c'], ['sh', '-c']) else shlex.join(command), arm=arm, action='suite_sample', action_id=f'{arm}:{suite}:{sample}', phase='review', context=economics_context, binding=economics_binding)
        if admission is not None and (not admission['launch_allowed']):
            raise ValueError('verification economics hold: ' + ','.join(admission['reason_codes']))
    except (ValueError, OSError) as error:
        print(f'suite-sample: {error}; child not launched', file=sys.stderr)
        return 78
    setup_root = metrics_dir / '_wip' / 'suite-environment'
    try:
        setup_root.mkdir(parents=True, exist_ok=True, mode=448)
        actual_output = output_dir if output_dir is not None else metrics_dir / 'suite-sample'
        actual_output.mkdir(parents=True, exist_ok=True, mode=448)
        record = verification_environment_setup(command, root=Path.cwd(), output_root=actual_output,
                                                resolve_kit=resolve_kit_root)
        persist_private(setup_root, f'{spec_id}-{arm}-{sample}-{uuid.uuid4().hex}.json', json.dumps(record, sort_keys=True))
    except (ValueError, OSError) as error:
        print('suite-sample: setup evidence unavailable; suite not launched', file=sys.stderr)
        return 78
    if not record['launch_allowed']:
        print('suite-sample: setup gap: ' + ','.join(record['reason_codes']) + '; suite not launched', file=sys.stderr)
        return 78
    if heavy:
        try:
            config = dict(heavy_config) if heavy_config is not None else load_heavy_config(resolve_kit_root(Path.cwd()) / 'config.yaml')
        except Exception:
            config = dict(HEAVY_DEFAULTS)
        if is_heavy_command(' '.join(command), config['command_patterns']):
            store = lease_store if lease_store is not None else CoordinatorLeaseStore()
            with heavy_suite_lease(store, session=lease_session_id(), wait_limit_s=float(config['wait_limit_s']), poll_s=float(config['poll_s'])) as lease:
                code = _run_suite_sample(command, spec_id=spec_id, arm=arm, suite=suite, sample=sample, metrics_dir=metrics_dir, xcode=xcode, output_dir=output_dir, economics_context=economics_context, economics_binding=economics_binding, read_only_arms=read_only_arms, temporary_dir=temporary_dir, **timeout_options)
            try:
                _record_gate_wait(metrics_dir, spec_id, lease['gate_wait_s'])
            except (ValueError, OSError, TimeoutError) as exc:
                print(f'suite-sample: gate-wait metrics: {exc}; native exit retained: {code}', file=sys.stderr)
            return code
    return _run_suite_sample(command, spec_id=spec_id, arm=arm, suite=suite, sample=sample, metrics_dir=metrics_dir, xcode=xcode, output_dir=output_dir, economics_context=economics_context, economics_binding=economics_binding, read_only_arms=read_only_arms, temporary_dir=temporary_dir, **timeout_options)


def producer_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _prepare_spool(root, stem):
    return native_capture.prepare_spool(root, stem, spool_factory=lambda r, s:
        native_capture.SuiteSampleSpool(r, s, persist_private=native_context.persist_private))


def _run_sample(command, **kwargs):
    services = native_capture.CaptureServices(
        native_context.capture_verifier_footprint,
        native_context.preflight_verification_destinations,
        native_context._verification_launch_admission,
        _prepare_spool, native_evidence.utc_now, native_context.bounded_summary,
        native_timing.publish_timing_record)
    return native_capture.run_sample(command, services=services, **kwargs)


def sample_services() -> SampleServices:
    return SampleServices(
        native_context.preflight_verification_destinations,
        native_context._verification_launch_admission,
        native_capture.sample_stem,
        native_context.verification_environment_setup,
        native_context.persist_private,
        _run_sample, _record_gate_wait, load_heavy_config, is_heavy_command,
        CoordinatorLeaseStore, lease_session_id, heavy_suite_lease, resolve_kit_root)


def ledger_services(*, tool_root: Path | None = None, kit_root: Path | None = None,
                    inherited_fds: tuple[int, ...] = ()) -> native_ledger.LedgerServices:
    tool_root = producer_root() if tool_root is None else Path(tool_root).resolve()
    services = native_ledger.LedgerServices(
        entrypoint=tool_root / 'native_verification.py',
        _run_git=native_context._run_git,
        capture_verifier_footprint=native_context.capture_verifier_footprint,
        preflight_verification_destinations=native_context.preflight_verification_destinations,
        _verification_launch_admission=native_context._verification_launch_admission,
        verification_environment_setup=native_context.verification_environment_setup,
        persist_private=native_context.persist_private,
        _record_native_timing=partial(native_context._record_native_timing, install_root=tool_root),
        _suite_sample_stem=native_capture.sample_stem,
        write_ledger=native_ledger.write_ledger,
        _head_pytest_capture=lambda command, junit, environment:
            native_ledger.pytest_capture(command, junit, environment, services=services),
        kit_root=kit_root, inherited_fds=inherited_fds)
    return services


def _run_ledger_full(plan, out_dir, *, services=None, **kwargs):
    return native_ledger.run_full(plan, out_dir, services=ledger_services() if services is None else services, **kwargs)


def _full_native_run_errors(record, *, services=None, **kwargs):
    return native_ledger.run_errors(record, services=ledger_services() if services is None else services, **kwargs)
