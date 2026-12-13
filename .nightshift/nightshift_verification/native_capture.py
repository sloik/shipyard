"""Native suite process capture and durable evidence storage.

Admission, read-only source observation and projections are explicit service
ports. This module never imports the verifier, board or release coordinator.
"""
from __future__ import annotations
import contextlib
import hashlib
import json
import os
import re
import signal
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .native_evidence import _iso, suite_process_record, parse_suite_output

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    """Bind the executing capture implementation; changed/linked source refuses."""
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError("native capture source is linked")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError("native capture source changed after import")
    return digest


@dataclass(frozen=True)
class CaptureServices:
    capture_verifier_footprint: Callable
    preflight_verification_destinations: Callable
    verification_launch_admission: Callable
    prepare_spool: Callable
    utc_now: Callable
    bounded_summary: Callable
    append_timing_record: Callable


class SuiteSampleSpool:
    """Preopened raw/native records survive failure of optional final projections."""

    def __init__(self, root: Path, stem: str, *, persist_private: Callable):
        self.persist_private = persist_private
        self.root, self.stem = root, stem
        self.directory = Path(tempfile.mkdtemp(prefix=".suite-sample-", dir=root))
        self.raw = None
        self.journal = None
        try:
            self.raw = open(self.directory / "raw.log", "xb")
            self.journal = open(self.directory / "native.jsonl", "xb")
            # An actual write/fsync probe, not a permission-bit guess.
            self.raw.flush()
            os.fsync(self.raw.fileno())
            self.journal.write(b"preflight\n")
            self.journal.flush()
            os.fsync(self.journal.fileno())
            self.journal.seek(0)
            self.journal.truncate()
            self.journal.flush()
            os.fsync(self.journal.fileno())
        except BaseException:
            self.close()
            raise

    def write_raw(self, data: bytes) -> None:
        assert self.raw is not None
        self.raw.write(data)

    def sync_raw(self) -> None:
        assert self.raw is not None
        self.raw.flush()
        os.fsync(self.raw.fileno())

    def append(self, record: Mapping[str, Any]) -> None:
        assert self.journal is not None
        self.journal.write((json.dumps(record, sort_keys=True) + "\n").encode())
        self.journal.flush()
        os.fsync(self.journal.fileno())

    def publish(self, suffix: str, text: str | None = None) -> dict[str, Any]:
        name = f"{self.stem}.{suffix}"
        if suffix == "log":
            # persist_private's text conversion cannot represent arbitrary native bytes.
            # Keep its final-projection seam while publishing the original binary spool.
            record = self.persist_private(self.directory, name, "")
            source = self.directory / name
            with open(source, "wb") as destination, open(self.directory / "raw.log", "rb") as raw:
                import shutil
                shutil.copyfileobj(raw, destination)
                destination.flush()
                os.fsync(destination.fileno())
            data = source.read_bytes()
            record.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        else:
            record = self.persist_private(self.directory, name, text or "")
            source = self.directory / name
        # Atomic replacement replaces a late symlink entry, never its external target.
        target = self.root / name
        os.replace(source, target)
        return {**record, "path": str(target)}

    def close(self) -> None:
        for handle in (self.raw, self.journal):
            if handle is not None and not handle.closed:
                try:
                    handle.close()
                except OSError as exc:
                    print(f"suite-sample: evidence handle close failure: {exc}", file=sys.stderr)


def prepare_spool(root: Path, stem: str, *, spool_factory: Callable) -> SuiteSampleSpool:
    if root.is_symlink():
        raise ValueError("output root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("output root is not a directory")
    for suffix in ("log", "process.json"):
        member = root / f"{stem}.{suffix}"
        if member.is_symlink() or member.exists() and not member.is_file():
            raise ValueError(f"unsafe existing output member: {member.name}")
    return spool_factory(root, stem)


def sample_stem(spec_id: str, arm: str, suite: str, sample: int) -> str:
    for field, value in (("spec_id", spec_id), ("arm", arm), ("suite", suite)):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
            raise ValueError(f"invalid {field}: expected an ASCII filename identifier of 1..64 characters")
    if not isinstance(sample, int) or isinstance(sample, bool) or sample < 1:
        raise ValueError("invalid sample: expected a positive integer")
    return f"{spec_id}-{arm}-{suite}-{sample}"


def run_sample(
    command: list[str], *, services: CaptureServices, spec_id: str, arm: str, suite: str, sample: int,
    metrics_dir: Path, xcode: bool, output_dir: Path | None,
    economics_context: Mapping[str, Any] | None = None, economics_binding: Path | None = None,
    read_only_arms: Iterable[Path] = (), temporary_dir: Path | None = None,
    native_timeout_s: float | None = None,
    dispatch_plan: Mapping[str, Any] | None = None, source_review: Mapping[str, Any] | None = None,
) -> int:
    capture_verifier_footprint = services.capture_verifier_footprint
    preflight_verification_destinations = services.preflight_verification_destinations
    _verification_launch_admission = services.verification_launch_admission
    _prepare_suite_sample_spool = services.prepare_spool
    _suite_sample_stem = sample_stem
    utc_now = services.utc_now
    bounded_summary = services.bounded_summary
    from source_compliance import launch
    try:
        source_review_launch = launch(dispatch_plan, source_review, arm=arm, command=command, root=Path.cwd())
    except (ValueError, OSError) as error:
        print(f'suite-sample: {error}; child not launched', file=sys.stderr)
        return 78
    import codecs
    import time

    append_timing_record = services.append_timing_record
    from telemetry_state import resolve_telemetry_directory, resolve_telemetry_destination
    telemetry_install = Path(metrics_dir).parent
    metrics_dir = resolve_telemetry_directory(Path(metrics_dir))
    if output_dir is not None:
        output_dir = resolve_telemetry_destination(Path(output_dir))
    telemetry_run = os.environ.get("NIGHTSHIFT_RUN_ID")
    telemetry_log = None
    if telemetry_run and (telemetry_install / "config.yaml").is_file():
        from loop_events import open_run_log
        telemetry_log = open_run_log(telemetry_install, telemetry_run)
    read_only_arms = tuple(read_only_arms)
    footprint_roots = {Path(path).resolve() for path in read_only_arms}
    cwd = Path.cwd().resolve()
    for parent in (cwd, *cwd.parents):
        if parent.name in {'verifier-head', 'verifier-baseline'}:
            footprint_roots.add(parent)
    footprints = {}
    try:
        for path in footprint_roots:
            footprints[path] = capture_verifier_footprint(path)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f'suite-sample: footprint unavailable: {exc}; child not launched', file=sys.stderr)
        return 78

    try:
        stem = _suite_sample_stem(spec_id, arm, suite, sample)
    except ValueError as exc:
        print(f"suite-sample: {exc}", file=sys.stderr)
        return 64
    try:
        preflight_verification_destinations(metrics_dir=metrics_dir, output_dir=output_dir,
            read_only_arms=read_only_arms, temporary_dir=temporary_dir)
        admission = _verification_launch_admission(Path.cwd(), spec_id=spec_id,
            run_id=os.environ.get('NIGHTSHIFT_RUN_ID', 'manual'), command=command[2] if len(command) == 3 and command[:2] in (['bash', '-c'], ['sh', '-c']) else shlex.join(command), arm=arm,
            action='suite_sample', action_id=f'{arm}:{suite}:{sample}', phase='sample',
            context=economics_context, binding=economics_binding)
        if admission is not None and not admission['launch_allowed']:
            raise ValueError('verification economics hold: ' + ','.join(admission['reason_codes']))
    except (ValueError, OSError) as exc:
        print(f'suite-sample: admission refused: {exc}; child not launched', file=sys.stderr)
        return 78
    try:
        spool = _prepare_suite_sample_spool(
            output_dir if output_dir is not None else metrics_dir / "suite-sample", stem)
    except (ValueError, OSError) as exc:
        print(f"suite-sample: preflight storage failure: {exc}; child not launched", file=sys.stderr)
        return 74

    def load() -> Any:
        try:
            return round(os.getloadavg()[0], 2)
        except (OSError, AttributeError):  # pragma: no cover - platform without getloadavg
            return "unavailable"

    load_start, started = load(), time.monotonic()
    identity = {"command": command, "cwd": str(Path.cwd()), "spec_id": spec_id,
                "arm": arm, "suite": suite, "sample": sample,
                "run_id": dispatch_plan["run_id"] if dispatch_plan is not None else os.environ.get("NIGHTSHIFT_RUN_ID") or None}
    invocation_identity = hashlib.sha256(json.dumps({**identity, "started": started}, sort_keys=True).encode()).hexdigest()
    errors: list[dict[str, str]] = []
    captured: list[bytes] = []
    digest = hashlib.sha256()
    raw_complete, native_retained, denied = True, False, False
    timed_out = False
    native_started_at = native_ended_at = None
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def error(stage: str, exc: Exception) -> None:
        errors.append({"stage": stage, "error": str(exc)})
        print(f"suite-sample: {stage}: {exc}", file=sys.stderr)

    def retain(chunk: bytes) -> None:
        nonlocal raw_complete
        captured.append(chunk)
        digest.update(chunk)
        if raw_complete:
            try:
                spool.write_raw(chunk)
            except OSError as exc:
                raw_complete = False
                error("raw_storage", exc)
        if output_dir is None:
            try:
                sys.stdout.write(decoder.decode(chunk))
            except (OSError, ValueError) as exc:
                error("live_presentation", exc)

    try:
        try:
            head_native_created = _iso(utc_now()) if os.environ.get("NIGHTSHIFT_LEDGER_HEAD_CAPTURE") == "1" else None
            options = {'start_new_session': True} if native_timeout_s is not None else {}
            source_review_launch = launch(dispatch_plan, source_review, arm=arm, command=command, root=Path.cwd())
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options)
        except (OSError, ValueError) as exc:
            denied = True
            code = None
            retain(f"cannot launch command: {exc}".encode())
        else:
            native_started_at = utc_now().isoformat()
            if telemetry_log is not None:
                telemetry_log.emit("verification_arm_started", spec_id, arm=arm, suite=suite, sample=sample, ts=native_started_at)
            assert proc.stdout is not None
            if native_timeout_s is None:
                with proc.stdout:
                    while chunk := proc.stdout.read1(65536):
                        retain(chunk)
                code = proc.wait()
            else:
                # The leader is not polled/reaped before signalling: its PID
                # cannot be reused for an unrelated group at this boundary.
                import selectors
                deadline = time.monotonic() + native_timeout_s
                drain_deadline = None
                def expire():
                    nonlocal timed_out, drain_deadline
                    timed_out = True
                    drain_deadline = time.monotonic() + 5
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                with proc.stdout, selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = (drain_deadline if timed_out else deadline) - time.monotonic()
                        if remaining <= 0:
                            if not timed_out:
                                expire()
                                continue
                            raw_complete = False
                            error('native_drain', ValueError('owned timeout output did not close'))
                            break
                        if not selector.select(min(remaining, 1)):
                            continue
                        chunk = proc.stdout.read1(65536)
                        if not chunk:
                            break
                        retain(chunk)
                try:
                    code = proc.wait(timeout=5 if timed_out else max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    if not timed_out:
                        expire()
                    code = proc.wait(timeout=5)
        for path, before in footprints.items():
            try:
                after = capture_verifier_footprint(path)
            except (ValueError, OSError, RuntimeError) as exc:
                error('footprint_unavailable', exc)
            else:
                if after != before:
                    error('footprint', ValueError(f'read-only arm changed: {path}; native result retained as polluted evidence'))
        if not denied:
            native_ended_at = utc_now().isoformat()
            if telemetry_log is not None:
                telemetry_log.emit("verification_arm_finished", spec_id, arm=arm, suite=suite, sample=sample, ts=native_ended_at)
        wall, load_end = round(time.monotonic() - started, 3), load()
        text = b"".join(captured).decode("utf-8", errors="replace")
        try:
            spool.sync_raw()
        except OSError as exc:
            raw_complete = False
            error("raw_storage", exc)
        native = {"kind": "native", **identity, "source_review_launch": source_review_launch, "invocation_identity": invocation_identity,
                  "native_exit_code": code, "launch_denied": denied, "raw_complete": raw_complete,
                  "started_at": native_started_at, "ended_at": native_ended_at,
                  "candidate_source": admission.get("source_identity") if admission else None,
                  "raw_path": str(spool.directory / "raw.log"), "raw_sha256": digest.hexdigest(),
                  "raw_bytes": sum(map(len, captured)), "wall_s": wall}
        if native_timeout_s is not None:
            native.update(timed_out=timed_out, native_timeout_s=native_timeout_s,
                          process_group_id=proc.pid if not denied else None)
        if not denied and head_native_created is not None:
            native["created"] = head_native_created
        try:
            spool.append(native)
            native_retained = True
        except OSError as exc:
            error("native_storage", exc)
        # Everything below is secondary to the fsynced exact-byte/native record.
        process = suite_process_record(text, arm=arm, invocation_identity=invocation_identity,
                                       exit_code=code, denied=denied,
                                       **({'timed_out': timed_out} if native_timeout_s is not None else {}))
        process.update(raw_sha256=digest.hexdigest(), raw_encoding="binary", retained_native=native)
        if any(item['stage'] == 'footprint_unavailable' for item in errors):
            process.update(state='evidence_gap', evidence_gap='read_only_arm_unverified')
        if any(item['stage'] == 'footprint' for item in errors):
            process.update(state='evidence_gap', evidence_gap='read_only_arm_polluted')
        if not raw_complete or not native_retained:
            process.update(state="unavailable", evidence_gap="native_storage_unavailable")
        if output_dir is not None:
            record_file = None
            if raw_complete:
                try:
                    record_file = spool.publish("log")
                except (ValueError, OSError) as exc:
                    error("final_log_storage", exc)
            try:
                spool.publish("process.json", json.dumps(process, sort_keys=True))
            except (ValueError, OSError) as exc:
                error("final_process_storage", exc)
            if record_file is not None:
                try:
                    print(bounded_summary({**record_file, "exit_code": code,
                        "command_exit_marker": f"NS-EXIT={code}" if code is not None else "NS-EXIT=unavailable"}, text))
                except (ValueError, OSError, TypeError) as exc:
                    error("summary_presentation", exc)
        elif not denied:
            try:
                sys.stdout.write(decoder.decode(b"", final=True))
            except (ValueError, OSError) as exc:
                error("live_presentation", exc)
        try:
            record = {"suite": suite, "arm": arm, "sample": sample, "wall_s": wall,
                      "load_start": load_start, "load_end": load_end,
                      **parse_suite_output(text, xcode=xcode), "process": process}
            if denied or code == 124 or not raw_complete or not native_retained:
                record.update(executed_tests="unavailable", skipped_tests="unavailable")
            from timing_observations import native_sample
            record.update(native_sample(native, arm=arm, suite=suite, sample=sample,
                run_id=identity.get('run_id'), invocation_identity=invocation_identity))
            append_timing_record(metrics_dir, spec_id, "sample", record)
        except (ValueError, OSError, TimeoutError) as exc:
            error("metrics", exc)
        wrapper = {"kind": "wrapper", "invocation_identity": invocation_identity,
                   "native_exit_code": code, "wrapper_outcome": "failed" if errors else "completed",
                   "errors": errors, "raw_complete": raw_complete, "native_retained": native_retained}
        try:
            spool.append(wrapper)
        except OSError as exc:
            error("wrapper_storage", exc)
        if errors:
            print(json.dumps({"suite_sample": "evidence_gap" if not raw_complete or not native_retained else "wrapper_failure",
                              **native, "native_journal": str(spool.directory / "native.jsonl"), "errors": errors}, sort_keys=True), file=sys.stderr)
        if denied:
            print(f"suite-sample: {text}", file=sys.stderr)
            return 127
        if timed_out:
            return 124
        # Metrics alone never relabels a healthy native execution; storage/presentation
        # failures cannot masquerade as a successful wrapper when the child exited zero.
        return code if code or not any(e["stage"] != "metrics" for e in errors) else 74
    finally:
        spool.close()

