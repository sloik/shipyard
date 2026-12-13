#!/usr/bin/env python3
"""run_validation.py — mechanize Step 9 validation capture (SPEC-092).

Runs the configured build/test/lint/type_check commands and writes a structured
`metrics/<spec-id>.validation.json` that `record_metrics.py --mark-commit` reads for
AUTHORITATIVE test/lint/type/build numbers (instead of best-effort report-parsing).
Additive: if the file is absent the metrics hook falls back to its old behaviour.

Null/empty commands are skipped and recorded as skipped (Null Command Policy), never
silently dropped. Test-count parsing is best-effort (pytest `N passed/failed`; exit-code
fallback otherwise) — a present-but-coarse count beats none.

Usage:
    python3 run_validation.py --spec-id SPEC-XXX [--config .nightshift/config.yaml]
        [--metrics-dir .nightshift/metrics] [--repo .] [--dry-run]
Exit code mirrors overall validation: 0 if every run command passed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import managed_payload_provenance

try:
    import yaml
except ImportError:  # pragma: no cover
    print("Error: PyYAML required.", file=sys.stderr)
    sys.exit(2)

_PYTEST_PASSED = re.compile(r"(\d+)\s+passed")
_PYTEST_FAILED = re.compile(r"(\d+)\s+failed")
_PYTEST_ERROR = re.compile(r"(\d+)\s+error")


def load_commands(config_path: Path) -> dict:
    """Extract the `commands` block from a (possibly multi-document) config.yaml."""
    cfg = {}
    if config_path.is_file():
        try:
            for doc in yaml.safe_load_all(config_path.read_text()):
                if isinstance(doc, dict):
                    cfg.update(doc)
        except yaml.YAMLError:
            pass
    return cfg.get("commands", {}) or {}


def _run(cmd: str, cwd: Path, timeout: int | None) -> tuple[int, str]:
    """Run a shell command, return (exit_code, combined_output). 124 on timeout."""
    try:
        p = subprocess.run(
            cmd, shell=True, cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout if timeout and timeout > 0 else None,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 127, str(e)


def parse_tests(output: str, exit_code: int) -> tuple[int, int, int]:
    """Best-effort (total, passed, failed) from test output; exit-code fallback."""
    passed = int(m.group(1)) if (m := _PYTEST_PASSED.search(output)) else None
    failed = int(m.group(1)) if (m := _PYTEST_FAILED.search(output)) else 0
    errors = int(m.group(1)) if (m := _PYTEST_ERROR.search(output)) else 0
    failed += errors
    if passed is None:
        # unparseable: fall back to exit code only (0 passed/0 failed is honest "unknown")
        return (0, 0, 0 if exit_code == 0 else 0)
    return (passed + failed, passed, failed)


def run_validation(
    spec_id: str,
    commands: dict,
    repo: Path,
    *,
    terminal_integrity: dict | None = None,
    authoring_provider: managed_payload_provenance.AuthoringProvider | None = None,
) -> dict:
    """Run each configured command; return the validation result mapping."""
    result: dict = {
        "spec_id": spec_id,
        "build_pass": True,
        "tests_total": 0, "tests_passed": 0, "tests_failed": 0,
        "lint_errors": 0, "type_errors": 0,
        "commands": {},
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if terminal_integrity is not None:
        acceptance = managed_payload_provenance.verify_terminal_integrity(
            Path(terminal_integrity["install"]),
            spec_id=spec_id,
            receipt_ref=str(terminal_integrity["receipt_ref"]),
            receipt_sha256=str(terminal_integrity["receipt_sha256"]),
            run_id=terminal_integrity.get("run_id"),
            **({"authoring_provider": authoring_provider} if authoring_provider is not None else {}),
        ).to_dict()
        result["managed_payload_acceptance"] = acceptance
        if not acceptance["ok"]:
            if acceptance.get("reason_code") == managed_payload_provenance.REASON_RELEASE_SUPERSEDED:
                result["integrity_outcome"] = "superseded"  # SPEC-NS-KIT-007: re-admit and re-run, never accept
            result["build_pass"] = False
            result["commands_skipped_reason"] = "managed_payload_integrity"
            return result
    test_timeout = commands.get("test_timeout_s", 300)

    for key in ("build", "test", "lint", "type_check"):
        if key == "test" and _run_suites(commands, repo, result):
            continue
        cmd = str(commands.get(key, "") or "").strip()
        if not cmd:
            result["commands"][key] = {"cmd": None, "exit": None, "skipped": True}
            continue
        timeout = test_timeout if key == "test" else None
        code, out = _run(cmd, repo, timeout)
        result["commands"][key] = {"cmd": cmd, "exit": code}
        if key == "build" and code != 0:
            result["build_pass"] = False
        elif key == "test":
            total, passed, failed = parse_tests(out, code)
            result["tests_total"], result["tests_passed"], result["tests_failed"] = total, passed, failed
            if code != 0 and failed == 0:
                result["tests_failed"] = max(1, failed)  # nonzero exit, unparseable → at least 1
        elif key == "lint" and code != 0:
            result["lint_errors"] = 1
        elif key == "type_check" and code != 0:
            result["type_errors"] = 1
    return result


def _run_suites(commands: dict, repo: Path, result: dict) -> bool:
    """SPEC-NS-KIT-348: list-form commands.test; False leaves the string path unchanged.

    Runs the declared test_build once (own bound), then every suite under its
    own bound. Counts are summed over suites; any suite failure or timeout,
    a build failure, or an invalid declaration is at least one failed test and
    is named in ``commands.test.error``.
    """
    try:
        plan = plan_for(commands)
    except TestSuitesError as error:
        result["commands"]["test"] = {"cmd": None, "exit": None, "error": f"commands.test is invalid: {error}"}
        result["tests_failed"] = max(1, result["tests_failed"])
        return True
    if plan is None:
        return False
    outcome = run_plan(plan, shell_runner(repo))
    total = passed = failed = 0
    for row in outcome.suites:
        code = 124 if row.timed_out else row.exit if row.exit is not None else 127
        suite_total, suite_passed, suite_failed = parse_tests(row.output, code)
        if code != 0 and suite_failed == 0:
            suite_failed = 1  # nonzero exit/timeout, unparseable -> at least 1
        total, passed, failed = total + suite_total, passed + suite_passed, failed + suite_failed
    if outcome.build is not None and not outcome.build.passed:
        failed = max(1, failed)
    first = outcome.failures[0] if outcome.failures else None
    result["tests_total"], result["tests_passed"], result["tests_failed"] = total, passed, failed
    result["commands"]["test"] = {
        "cmd": plan.display(),
        "exit": 0 if first is None else (124 if first.timed_out else first.exit if first.exit is not None else 127),
        "suites": outcome.to_dict(),
        **({"error": outcome.failure_message()} if first is not None else {}),
    }
    return True


def overall_ok(result: dict) -> bool:
    return (result["build_pass"] and result["tests_failed"] == 0
            and result["lint_errors"] == 0 and result["type_errors"] == 0)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Run configured validation commands; write validation.json.")
    p.add_argument("--spec-id", required=True)
    p.add_argument("--config", default=".nightshift/config.yaml", type=Path)
    p.add_argument("--metrics-dir", default=".nightshift/metrics", type=Path)
    p.add_argument("--repo", default=".", type=Path)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--integrity-install", type=Path)
    p.add_argument("--integrity-receipt")
    p.add_argument("--integrity-receipt-sha256")
    p.add_argument("--run-id")
    args = p.parse_args(argv)

    integrity_values = (args.integrity_install, args.integrity_receipt, args.integrity_receipt_sha256)
    if any(value is not None for value in integrity_values) and not all(value is not None for value in integrity_values):
        p.error("terminal integrity requires --integrity-install, --integrity-receipt, and --integrity-receipt-sha256")
    terminal_integrity = (
        {
            "install": args.integrity_install,
            "receipt_ref": args.integrity_receipt,
            "receipt_sha256": args.integrity_receipt_sha256,
            "run_id": args.run_id,
        }
        if args.integrity_install is not None
        else None
    )

    commands = load_commands(args.config)
    result = run_validation(args.spec_id, commands, args.repo, terminal_integrity=terminal_integrity)

    if args.dry_run:
        print(json.dumps(result, indent=2))
        return 0 if overall_ok(result) else 1

    from telemetry_state import resolve_telemetry_directory
    args.metrics_dir = resolve_telemetry_directory(args.metrics_dir)
    args.metrics_dir.mkdir(parents=True, exist_ok=True)
    out = args.metrics_dir / f"{args.spec_id}.validation.json"
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Wrote {out} (build_pass={result['build_pass']} "
          f"tests={result['tests_passed']}/{result['tests_total']} "
          f"lint_errors={result['lint_errors']} type_errors={result['type_errors']})")
    return 0 if overall_ok(result) else 1


# --------------------------------------------------------------------------- multi-suite commands.test
# SPEC-NS-KIT-348. ``commands.test`` is either one command string (unchanged
# meaning) or a list of named suites, each with its own command and bound:
#
#     commands:
#       test:
#         - {name: unit, command: "pytest tests/unit", timeout_s: 900}
#         - {name: ui, command: "pytest tests/ui", timeout_s: 1800}
#       test_build: {command: "make build-for-testing", timeout_s: 600}   # optional
#
# Every gate (preflight / LOOP Step 1, this module, fresh-main validation) runs the
# optional build once, under its own bound and charged to no suite, then every
# declared suite in order, each under its own bound. A build failure or timeout
# is a non-pass naming the build and no suite runs after it. Any suite failure or
# timeout is a non-pass of the whole gate naming every failing suite. An invalid
# declaration is a named refusal, never "no tests configured". This section is
# the one parser and sequencing rule; a string commands.test never reaches it
# (``plan_for`` returns None) and keeps its existing path.

SUITE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SUITE_KEYS = frozenset({"name", "command", "timeout_s"})
BUILD_KEYS = frozenset({"command", "timeout_s"})
# Declarations that derive or select their own suite commands from a single
# full command. Combining them with list form would be two competing
# definitions of "the suites", so the combination is refused.
CONFLICTING_KEYS = ("suites", "domain_catalog", "domain_catalog_file", "domain_suite_policy", "domain_results")
BUILD_LABEL = "test_build"


class TestSuitesError(ValueError):
    """An invalid multi-suite declaration; the message names the field."""

    __test__ = False  # not a pytest test class


@dataclass(frozen=True)
class Step:
    """One bounded command: a suite, or the shared build (``name == "test_build"``)."""

    __test__ = False

    name: str
    command: str
    timeout_s: float


@dataclass(frozen=True)
class TestPlan:
    """The validated list-form declaration."""

    __test__ = False

    suites: tuple[Step, ...]
    build: Step | None = None

    @property
    def commands(self) -> list[str]:
        return [suite.command for suite in self.suites]

    def timeout_for(self, command: str) -> float:
        """The declared bound of the suite whose command is *command*."""
        for suite in self.suites:
            if suite.command == command:
                return suite.timeout_s
        raise TestSuitesError("commands.test: no declared suite runs this command")

    def suite_for(self, command: str) -> Step:
        for suite in self.suites:
            if suite.command == command:
                return suite
        raise TestSuitesError("commands.test: no declared suite runs this command")

    def display(self) -> str:
        """A readable single-line summary for result fields that hold one command string."""
        return " ; ".join(f"[{suite.name}] {suite.command}" for suite in self.suites)

    def declaration(self) -> dict[str, Any]:
        return {"suites": [{"name": s.name, "command": s.command, "timeout_s": s.timeout_s} for s in self.suites],
                "build": None if self.build is None else {"command": self.build.command, "timeout_s": self.build.timeout_s}}


def is_list_form(commands: Any) -> bool:
    return isinstance(commands, Mapping) and isinstance(commands.get("test"), list)


def _timeout(value: Any, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise TestSuitesError(f"{field} must be a positive number of seconds")
    return value


def _command(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TestSuitesError(f"{field} must be a non-empty command string")
    return value.strip()


def plan_for(commands: Any) -> TestPlan | None:
    """The validated plan for list form; ``None`` for a string/absent ``commands.test``.

    Raises ``TestSuitesError`` for any invalid declaration, including
    ``commands.test_build`` without list form, so a string ``commands.test``
    keeps its exact previous behaviour and a malformed list never degrades to
    "not configured".
    """
    if not isinstance(commands, Mapping):
        return None
    raw = commands.get("test")
    build_raw = commands.get("test_build")
    if not isinstance(raw, list):
        if build_raw is not None:
            raise TestSuitesError("commands.test_build requires list-form commands.test")
        return None
    if not raw:
        raise TestSuitesError("commands.test list must declare at least one suite")
    conflicts = [key for key in CONFLICTING_KEYS if commands.get(key) is not None]
    if conflicts:
        raise TestSuitesError("list-form commands.test cannot be combined with commands." + conflicts[0])
    suites: list[Step] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        field = f"commands.test[{index}]"
        if not isinstance(entry, Mapping):
            raise TestSuitesError(f"{field} must be a mapping with name, command and timeout_s")
        missing = SUITE_KEYS - set(entry)
        unknown = set(entry) - SUITE_KEYS
        if missing or unknown:
            raise TestSuitesError(f"{field} needs exactly name, command and timeout_s"
                                  + (f" (missing {', '.join(sorted(missing))})" if missing else "")
                                  + (f" (unknown {', '.join(sorted(map(str, unknown)))})" if unknown else ""))
        name = entry["name"]
        if not isinstance(name, str) or not SUITE_NAME.fullmatch(name) or name == BUILD_LABEL:
            raise TestSuitesError(f"{field}.name must match {SUITE_NAME.pattern} and not be {BUILD_LABEL!r}")
        if name in seen:
            raise TestSuitesError(f"commands.test suite name {name!r} is declared twice")
        seen.add(name)
        suites.append(Step(name, _command(entry["command"], f"{field}.command"), _timeout(entry["timeout_s"], f"{field}.timeout_s")))
    if len({suite.command for suite in suites}) != len(suites):
        raise TestSuitesError("commands.test suites must have distinct commands")
    build = None
    if build_raw is not None:
        if not isinstance(build_raw, Mapping) or set(build_raw) != BUILD_KEYS:
            raise TestSuitesError("commands.test_build needs exactly command and timeout_s")
        build = Step(BUILD_LABEL, _command(build_raw["command"], "commands.test_build.command"),
                     _timeout(build_raw["timeout_s"], "commands.test_build.timeout_s"))
    return TestPlan(tuple(suites), build)


@dataclass(frozen=True)
class StepResult:
    """One executed step. ``exit`` is ``None`` when the step timed out or could not start."""

    __test__ = False

    step: Step
    exit: int | None
    timed_out: bool
    output: str

    @property
    def passed(self) -> bool:
        return not self.timed_out and self.exit == 0

    def describe(self) -> str:
        subject = ("commands.test_build" if self.step.name == BUILD_LABEL
                   else f"commands.test suite {self.step.name!r}")
        if self.timed_out:
            return f"{subject} timed out after {_seconds(self.step.timeout_s)}s"
        if self.exit is None:
            return f"{subject} could not run"
        return f"{subject} exited {self.exit}"


def _seconds(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


@dataclass(frozen=True)
class PlanResult:
    __test__ = False

    build: StepResult | None
    suites: tuple[StepResult, ...]

    @property
    def passed(self) -> bool:
        return (self.build is None or self.build.passed) and bool(self.suites) and all(r.passed for r in self.suites)

    @property
    def failures(self) -> list[StepResult]:
        if self.build is not None and not self.build.passed:
            return [self.build]
        return [result for result in self.suites if not result.passed]

    def failure_message(self) -> str | None:
        failures = self.failures
        return "; ".join(result.describe() for result in failures) if failures else None

    def to_dict(self) -> dict[str, Any]:
        def row(result: StepResult) -> dict[str, Any]:
            return {"name": result.step.name, "cmd": result.step.command, "timeout_s": result.step.timeout_s,
                    "exit": result.exit, "timed_out": result.timed_out, "passed": result.passed}
        return {"build": None if self.build is None else row(self.build),
                "suites": [row(result) for result in self.suites],
                "failed": [result.step.name for result in self.failures]}


Runner = Callable[[Step], StepResult]


def run_plan(plan: TestPlan, runner: Runner) -> PlanResult:
    """Build once (own bound), then every suite in order (each its own bound).

    A failed or timed-out build stops before any suite: the suites would run
    against an unbuilt product. Every suite runs even after an earlier suite
    fails, so the result names every failing suite (R2).
    """
    build = None
    if plan.build is not None:
        build = runner(plan.build)
        if not build.passed:
            return PlanResult(build, ())
    return PlanResult(build, tuple(runner(suite) for suite in plan.suites))


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def shell_runner(cwd: Path) -> Runner:
    """Run each step through the shell in *cwd* under the step's own bound.

    The step runs in its own process group; on timeout the whole group is
    killed so a compound command cannot leave a child holding the gate open.
    """

    def run(step: Step) -> StepResult:
        try:
            process = subprocess.Popen(step.command, shell=True, cwd=str(cwd), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, start_new_session=True)
        except OSError as error:
            return StepResult(step, None, False, str(error))
        try:
            stdout, stderr = process.communicate(timeout=step.timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            stdout, stderr = process.communicate()
            return StepResult(step, None, True, _text(stdout) + _text(stderr))
        return StepResult(step, process.returncode, False, _text(stdout) + _text(stderr))

    return run


if __name__ == "__main__":
    sys.exit(main())
