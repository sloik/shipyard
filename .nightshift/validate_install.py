#!/usr/bin/env python3
"""validate_install.py — fail-closed installation and integration admission gate (SPEC-229).

Answers one question before any Nightshift start surface crosses the LOOP
boundary: is this exact Nightshift install safe to use for this start? It is a
fast, deterministic, side-effect-free validator. It never executes project
build/test/lint commands and never changes Git, specs, configuration, managed
payload, lifecycle state, or application files. Its only allowed write is one
atomic JSON artifact under the install's ignored ``reports/_wip/install-validation/``
directory.

Exit codes: ``0`` allow (warnings permitted), ``1`` deny (a proven required
invariant failed), ``2`` indeterminate (validator/artifact failure or a
required ``unknown`` result). The JSON artifact plus its externally computed
SHA-256 is the machine contract; terminal prose is never authoritative.

Reused, not reimplemented: ``release.py`` supplies manifest/fingerprint/mode
logic, ``managed_payload_provenance.py`` supplies retained-manifest and
divergence-classification logic. This module adds the admission boundary,
config-severity contract, and signal contract around them.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    print("Error: PyYAML required.", file=sys.stderr)
    sys.exit(2)

CANONICAL_DIR = Path(__file__).resolve().parent
if str(CANONICAL_DIR) not in sys.path:
    sys.path.insert(0, str(CANONICAL_DIR))

import release  # noqa: E402
from nightshift_contracts.payload_validation import (
    REQUIRED_RUNTIME_ENTRYPOINTS, RUNTIME_RESOURCE_DECLARATIONS, runtime_closure_gaps,
)
import managed_payload_provenance as provenance  # noqa: E402
import config_migrations  # noqa: E402

SCHEMA_VERSION = "1.0.0"
VALIDATOR_VERSION = "1.1.0"

ADMISSION_ALLOW = "allow"
ADMISSION_DENY = "deny"
ADMISSION_INDETERMINATE = "indeterminate"

# SPEC-245: the documented invocation_kind vocabulary. Enforced in run_validation
# itself (not only in the CLI argparse choices=) so non-CLI callers — which is
# every production caller today — cannot pass an undocumented value. See the
# Signal Contract in SPEC-229's spec body for the seven-value rationale.
INVOCATION_KINDS = (
    "normal", "kickoff", "bootstrap", "orchestrator", "preflight",
    "instructions", "coordinator",
)

STATUS_SEVERITY_RANK = {
    "pass": 0,
    "not_applicable": 0,
    "warning": 1,
    "unknown": 2,
    "fail": 3,
}

# Entrypoint inventory: every supported start surface that this validator
# proves invokes the gate before any lifecycle/Git/command/dispatch action.
# This list is deliberately the authority for INT.ENTRYPOINTS: it must name
# only surfaces that are ACTUALLY wired, so a partial-wiring rollout never
# reports a false ALLOW. The AC8 entrypoint-inventory regression test
# (test_validate_install.py::test_entrypoint_inventory_matches_repo) is the
# mechanism that fails when a new start surface is added without wiring it
# here first — see the "Suggested Follow-up Specs" section of the SPEC-229
# report for the out-of-repository board-copied kickoff skill route.
ENTRYPOINT_INVENTORY: tuple[dict[str, str], ...] = (
    {"path": "preflight.py", "marker": "validate_install"},
    {"path": "nightshift_coordinator.py", "marker": "run_install_admission"},
    {"path": "nightshift-instructions.py", "marker": "run_install_admission"},
    {"path": "LOOP.md", "marker": "validate_install.py"},
    {"path": "ORCHESTRATOR.md", "marker": "validate_install.py"},
    {"path": "BOOTSTRAP.md", "marker": "validate_install.py"},
)

SUPPORTED_START_ENTRYPOINTS: tuple[str, ...] = (
    "preflight.py",
    "nightshift_coordinator.py",
    "nightshift-instructions.py",
)


def entrypoint_inventory_gaps(
    supported: tuple[str, ...] = SUPPORTED_START_ENTRYPOINTS,
    inventory: tuple[dict[str, str], ...] = ENTRYPOINT_INVENTORY,
) -> list[str]:
    """Return supported start surfaces absent from the admission inventory."""
    inventoried = {entry.get("path") for entry in inventory}
    return sorted(path for path in supported if path not in inventoried)


PLACEHOLDER_PROJECT_NAMES = {
    "", "my-app", "tram-tracker", "multi-stack-example", "change_me", "todo",
    "your-project-name", "project-name", "example",
}
KIT_BOOTSTRAP_FIXTURE_MARKERS = ("_eval-project", "eval-project", "kit bootstrap fixture")
# SPEC-327 R4: this validator's required-section sets are read from
# config_migrations.py, not declared here, so the registered 3.2.0 migration
# (config_migrations.add_required_config_sections) can never drift out of
# sync with what this file actually requires — see config_migrations.py's
# module docstring for why the import runs in this direction.
REQUIRED_CONFIG_SECTIONS = config_migrations.REQUIRED_CONFIG_SECTIONS
CFG_RUNNER_POLICY_SECTIONS = config_migrations.CFG_RUNNER_POLICY_SECTIONS
RUNNER_MODES = {"inline", "orchestrator"}
# SPEC-NS-KIT-347: runner kinds the ledger head run parses per test; mirrors
# nightshift_verification.native_context.LEDGER_RUNNER_KINDS (a test pins the parity).
TEST_RUNNER_KINDS = ("pytest", "swift", "xcodebuild")
SUPPORTED_SCHEMA_VERSIONS = config_migrations.SUPPORTED_SCHEMA_VERSIONS
EFFECTIVE_DOMAINS = {"code", "research", "analysis"}
REVIEW_MODES = {"self", "subagent", "hybrid"}
REVIEW_PERSONAS = {"architect", "security", "performance", "domain", "quality", "user"}
KNOWN_TOP_LEVEL_KEYS = {
    "schema_version", "kit_version", "project", "release_policy", "nightshift_state",
    "observability", "commands", "conventions", "review", "knowledge", "devkb", "metrics",
    "circuit_breaker", "git", "runner", "comparison", "watcher", "checkpointing", "stacks",
    "parallel_admission", "domain", "handlers", "outcomes", "outcome_routing", "verification",
    # SPEC-266/SPEC-259/SPEC-260 config blocks; schema-documented as of SPEC-269 (3.1.0).
    "resilience", "unblock", "parallel_integration", "run_token_ceiling",
}
SAFE_INVOCATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
SAFE_SPEC_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ARTIFACT_LOCK_NAME = ".validate_install.lock"


DuplicateKeyLoader = config_migrations.DuplicateKeyLoader


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict:
    return config_migrations._construct_mapping(loader, node)


ConfigParseError = config_migrations.ConfigParseError


@dataclass
class Invariant:
    id: str
    category: str
    required: bool
    status: str = "unknown"
    severity: str = "unknown"
    expected: Any = None
    observed: Any = None
    evidence: list[str] = field(default_factory=list)
    owner: str = "unknown"
    remediation_code: str = "NS-REM-UNKNOWN"
    blocks_loop: bool = False
    detail: str = ""

    def set(
        self,
        status: str,
        *,
        severity: str | None = None,
        expected: Any = None,
        observed: Any = None,
        evidence: list[str] | None = None,
        owner: str | None = None,
        remediation_code: str | None = None,
        detail: str = "",
    ) -> "Invariant":
        self.status = status
        self.severity = severity if severity is not None else status
        self.expected = expected
        self.observed = observed
        self.evidence = evidence or []
        if owner is not None:
            self.owner = owner
        if remediation_code is not None:
            self.remediation_code = remediation_code
        self.detail = detail
        self.blocks_loop = self.required and status in ("fail", "unknown")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "required": self.required,
            "status": self.status,
            "severity": self.severity,
            "expected": self.expected,
            "observed": self.observed,
            "evidence": self.evidence,
            "owner": self.owner,
            "remediation_code": self.remediation_code,
            "blocks_loop": self.blocks_loop,
            "safe_auto_fix": False,
            "detail": self.detail,
        }


def _rel(base: Path, target: Path) -> str:
    """Return a project-relative evidence path; never leaks an absolute path."""
    try:
        return str(target.resolve().relative_to(base.resolve()))
    except ValueError:
        return f"<outside-root>/{target.name}"


def _load_config_documents(config_path: Path) -> list[dict[str, Any]]:
    """Read the existing shared strict configuration contract."""
    if not config_path.is_file():
        raise ConfigParseError("config.yaml absent")
    return config_migrations.load_config_documents(config_path.read_text(encoding="utf-8"))


def _merge_documents(documents: list[dict[str, Any]]) -> dict[str, Any]:
    return config_migrations.merge_config_documents(documents)


def _is_placeholder_name(name: Any) -> bool:
    if not isinstance(name, str):
        return True
    return name.strip().lower() in PLACEHOLDER_PROJECT_NAMES


def _git_run(repo: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
        )
        return proc.returncode, (proc.stdout or "").strip()
    except OSError:
        return 127, ""


def _git_path(repo: Path, name: str) -> Path | None:
    code, out = _git_run(repo, "rev-parse", "--git-path", name)
    if code != 0 or not out:
        return None
    path = Path(out)
    return path if path.is_absolute() else (repo / path)


def _git_dir_output(repo: Path, flag: str) -> Path | None:
    """Resolve a bare ``git rev-parse <flag>`` (e.g. --git-dir,
    --git-common-dir) relative to ``repo`` the same way ``_git_path`` does
    for --git-path, without requiring a git-path name argument."""
    code, out = _git_run(repo, "rev-parse", flag)
    if code != 0 or not out:
        return None
    path = Path(out)
    return path if path.is_absolute() else (repo / path)


@dataclass
class ValidationContext:
    root: Path
    install: Path
    profile: str
    kind: str
    spec_id: str | None
    config_path: Path
    invariants: list[Invariant] = field(default_factory=list)

    def add(self, inv: Invariant) -> Invariant:
        self.invariants.append(inv)
        return inv


def check_root_identity(ctx: ValidationContext) -> None:
    inv = Invariant("ROOT.IDENTITY", "root", required=True)
    try:
        install = ctx.install.resolve(strict=False)
        requested_root = ctx.root
        code, toplevel = _git_run(install, "rev-parse", "--show-toplevel")
        code2, _common = _git_run(install, "rev-parse", "--git-common-dir")
        if code != 0 or code2 != 0:
            inv.set(
                "fail",
                observed="not-a-git-repository",
                expected="git-repository",
                evidence=[],
                owner="operator",
                remediation_code="NS-REM-GIT-ROOT",
                detail="install root does not resolve to a Git repository",
            )
            ctx.add(inv)
            return
        toplevel_path = Path(toplevel).resolve()
        direct_install_root = requested_root.name == ".nightshift"
        requested_project = requested_root.parent if direct_install_root else requested_root
        requested_project_resolved = requested_project.resolve(strict=False)
        requested_symlink = (
            requested_root != requested_root.resolve(strict=False)
            or ctx.install != install
        )
        is_toplevel_project = requested_project_resolved == toplevel_path
        try:
            requested_project_resolved.relative_to(toplevel_path)
            is_inside_toplevel = not is_toplevel_project
        except ValueError:
            is_inside_toplevel = False
        # BUG-328: a requested root that is a real (non-symlinked,
        # non-escaping) subdirectory of the repository's toplevel, whose own
        # `.nightshift` is itself a kit install, is a legitimate nested
        # install (Cortex/api, Fartownik/BE, canonical's own dogfood
        # install, ...). It is bound to this Git repository exactly as
        # tightly as a toplevel install -- just not *at* the toplevel.
        is_nested_install = (
            ctx.profile == "installed"
            and is_inside_toplevel
            and not requested_symlink
            and install == (requested_project_resolved / ".nightshift").resolve(strict=False)
            and release.is_kit_install(install)
        )
        wrong_project = (
            ctx.profile == "installed"
            and not is_toplevel_project
            and not is_nested_install
        )
        wrong_install = (
            ctx.profile == "installed"
            and not is_nested_install
            and install != (toplevel_path / ".nightshift").resolve(strict=False)
        )
        if requested_symlink or wrong_project or wrong_install:
            inv.set(
                "fail",
                observed="foreign-nested-or-escaped-root",
                expected="install-bound-to-requested-git-root",
                owner="operator",
                remediation_code="NS-REM-ROOT-ESCAPE",
                detail="requested root and install do not share one direct Git worktree identity",
            )
        elif ctx.spec_id is not None and SAFE_SPEC_ID.fullmatch(ctx.spec_id) is None:
            inv.set(
                "unknown",
                observed="invalid-spec-id",
                expected="bounded-portable-spec-id",
                owner="operator",
                remediation_code="NS-REM-ROOT-ESCAPE",
                detail="selected spec identifier contains unsupported characters or length",
            )
        elif is_nested_install:
            inv.set(
                "pass",
                observed="nested-install",
                expected="resolved",
                evidence=[
                    _rel(ctx.root, install),
                    f"toplevel={os.path.relpath(toplevel_path, requested_project_resolved)}",
                ],
                owner="validator",
                remediation_code="NS-REM-NONE",
            )
        else:
            inv.set(
                "pass",
                observed="resolved",
                expected="resolved",
                evidence=[_rel(ctx.root, install)],
                owner="validator",
                remediation_code="NS-REM-NONE",
            )
    except OSError as exc:
        inv.set(
            "unknown",
            observed=str(exc.__class__.__name__),
            expected="resolved",
            owner="validator",
            remediation_code="NS-REM-IO",
            detail="I/O failure while resolving root identity",
        )
    ctx.add(inv)


def _canonical_names() -> list[str]:
    """Load CANONICAL_PROTOCOL_FILES without importing nightshift-sync.py as a module
    that would itself need to be on the release manifest (it already is)."""
    sync_path = CANONICAL_DIR.parent / "nightshift-sync.py"
    spec = importlib.util.spec_from_file_location("nightshift_sync", sync_path)
    if spec is None or spec.loader is None:
        raise ConfigParseError("nightshift-sync.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.CANONICAL_PROTOCOL_FILES)


def check_kit_marker_and_payload_canonical(ctx: ValidationContext) -> None:
    marker_inv = Invariant("KIT.MARKER", "payload", required=True)
    payload_inv = Invariant("KIT.PAYLOAD", "payload", required=True)
    try:
        names = _canonical_names()
    except (ConfigParseError, OSError) as exc:
        marker_inv.set("unknown", observed=str(exc), owner="validator", remediation_code="NS-REM-IO")
        payload_inv.set("unknown", observed="not-checked", owner="validator", remediation_code="NS-REM-IO")
        ctx.add(marker_inv)
        ctx.add(payload_inv)
        return

    ok, errors, manifest = release.validate_manifest(ctx.install, names)
    version_errors = [e for e in errors if "version" in e or "changelog" in e]
    file_errors = [e for e in errors if e not in version_errors]

    if manifest is None:
        marker_inv.set(
            "fail", observed="manifest-missing-or-corrupt", expected="valid-release-manifest",
            owner="canonical-release-maintainer", remediation_code="NS-REM-MARKER-MISSING",
            evidence=[_rel(ctx.root, ctx.install / "release-manifest.json")],
        )
    elif version_errors:
        marker_inv.set(
            "fail", observed="version-mismatch", expected="kit/schema/changelog-agree",
            owner="canonical-release-maintainer", remediation_code="NS-REM-MARKER-VERSION",
            detail="; ".join(version_errors)[:400],
        )
    else:
        marker_inv.set("pass", observed="agree", expected="agree", owner="validator", remediation_code="NS-REM-NONE")
    ctx.add(marker_inv)

    declared = len(names)
    checked = len(manifest["files"]) if manifest else 0
    if manifest is not None and not file_errors and declared > 0 and checked == declared:
        payload_inv.set(
            "pass", observed=f"{checked}/{declared}", expected=f"{declared}/{declared}",
            owner="validator", remediation_code="NS-REM-NONE",
        )
    else:
        payload_inv.set(
            "fail",
            observed=f"{checked}/{declared}" if manifest else "0/0",
            expected=f"{declared}/{declared}",
            owner="canonical-release-maintainer", remediation_code="NS-REM-PAYLOAD-MISMATCH",
            detail="; ".join(file_errors)[:400],
        )
    ctx.add(payload_inv)


def check_kit_marker_and_payload_installed(ctx: ValidationContext) -> None:
    marker_inv = Invariant("KIT.MARKER", "payload", required=True)
    payload_inv = Invariant("KIT.PAYLOAD", "payload", required=True)
    try:
        marker = json.loads((ctx.install / release.MARKER).read_text(encoding="utf-8"))
        retained = marker.get("release_manifest") if isinstance(marker, dict) else None
        if not isinstance(retained, dict):
            raise provenance.MetadataError("release marker has no retained per-file release manifest")
        if retained.get("fingerprint") != provenance._manifest_fingerprint(retained):
            raise provenance.MetadataError("retained release manifest fingerprint is missing or corrupt")
        if (
            marker.get("fingerprint") != retained.get("fingerprint")
            or marker.get("kit_version") != retained.get("kit_version")
            or marker.get("schema_version") != retained.get("schema_version")
        ):
            raise provenance.MetadataError("release marker and retained manifest disagree")
    except (OSError, json.JSONDecodeError, provenance.MetadataError) as exc:
        marker_inv.set(
            "fail", observed="marker-invalid", expected="fingerprint-bound-retained-manifest",
            owner="operator", remediation_code="NS-REM-MARKER-MISSING", detail=str(exc)[:300],
        )
        payload_inv.set("unknown", observed="not-checked", owner="validator", remediation_code="NS-REM-IO")
        ctx.add(marker_inv)
        ctx.add(payload_inv)
        return

    try:
        current_version = tuple(int(part) for part in release.kit_version(CANONICAL_DIR).split("."))
        retained_version = tuple(int(part) for part in str(retained.get("kit_version", "")).split("."))
    except (OSError, ValueError):
        current_version = retained_version = ()
    supported = (
        isinstance(retained.get("schema_version"), str)
        and retained.get("schema_version") in SUPPORTED_SCHEMA_VERSIONS
        and len(retained_version) == 3
        and len(current_version) == 3
        and retained_version <= current_version
    )
    if not supported:
        marker_inv.set(
            "fail", observed="unsupported-release", expected="supported-retained-release",
            owner="operator", remediation_code="NS-REM-MARKER-VERSION",
            detail="retained release is newer than this validator or uses an unsupported schema",
        )
    else:
        current_fingerprint = None
        try:
            names = _canonical_names()
            _ok, _errors, current = release.validate_manifest(CANONICAL_DIR, names)
            current_fingerprint = current.get("fingerprint") if current else None
        except (ConfigParseError, OSError, ValueError):
            pass
        classification = (
            provenance.EXACT_CURRENT
            if current_fingerprint == retained.get("fingerprint")
            else provenance.RETAINED_PRIOR_RELEASE
        )
        marker_inv.set(
            "pass", observed=classification, expected="supported-release",
            owner="validator", remediation_code="NS-REM-NONE",
        )
    ctx.add(marker_inv)

    errors: list[str] = []
    try:
        declared = len(provenance.managed_payload_paths(retained))
    except provenance.MetadataError as exc:
        declared = 0
        errors.append(str(exc))
    if not errors:
        ok, errors = release.verify_install(ctx.install, retained)
    else:
        ok = False
    if ok and declared > 0:
        payload_inv.set(
            "pass", observed=f"{declared}/{declared}", expected=f"{declared}/{declared}",
            owner="validator", remediation_code="NS-REM-NONE",
        )
    else:
        payload_inv.set(
            "fail", observed=f"{declared - len(errors)}/{declared}" if declared else "0/0",
            expected=f"{declared}/{declared}",
            owner="operator", remediation_code="NS-REM-PAYLOAD-MISMATCH",
            detail="; ".join(errors)[:400],
        )
    ctx.add(payload_inv)

    # AC4: distinguish exact-current / retained-prior-release / unresolved-divergence
    # for dirty managed paths. Requires Git; not_applicable when unavailable.
    try:
        rows = provenance.audit_git_install(ctx.install, current_manifest=retained)
        divergent = [r for r in rows if r.classification == provenance.UNRESOLVED_DIVERGENCE]
        if divergent:
            payload_inv.status = "fail"
            payload_inv.severity = "fail"
            payload_inv.detail = (payload_inv.detail + "; unresolved-divergence on dirty managed paths")[:400]
            payload_inv.blocks_loop = True
    except provenance.MetadataError:
        pass


def check_kit_closure(ctx: ValidationContext) -> None:
    inv = Invariant("KIT.CLOSURE", "payload", required=True)
    missing: list[str] = []
    unprobeable: list[str] = []
    for name in REQUIRED_RUNTIME_ENTRYPOINTS:
        path = ctx.install / name
        if not path.is_file():
            missing.append(name)
            continue
        if name.endswith(".py"):
            try:
                import ast
                ast.parse(path.read_text(encoding="utf-8"), filename=name)
            except (SyntaxError, UnicodeDecodeError):
                unprobeable.append(name)
        elif name.endswith(".sh"):
            if not (path.stat().st_mode & 0o111):
                unprobeable.append(name)

    try:
        names = _canonical_names() if ctx.profile == "canonical" else [
            entry["path"] for entry in provenance.retained_manifest(ctx.install).get("files", [])
        ]
        gaps = runtime_closure_gaps(ctx.install, names)
    except (ConfigParseError, provenance.MetadataError, OSError):
        gaps = []
    # Canonical validation proves new official entrypoints cannot ship without
    # the terminal marker. Retained prior installs remain supported by their
    # own exact manifest and are not retroactively required to contain code
    # introduced by this release.
    terminal_gaps = provenance.terminal_entrypoint_gaps(ctx.install) if ctx.profile == "canonical" else []

    if missing or unprobeable or gaps or terminal_gaps:
        inv.set(
            "fail",
            observed={"missing": missing, "unprobeable": unprobeable, "import_gaps": len(gaps), "terminal_gate_gaps": terminal_gaps},
            expected="all-declared-present-and-probeable",
            owner="canonical-release-maintainer", remediation_code="NS-REM-CLOSURE-GAP",
            detail=("; ".join(gaps)[:300] if gaps else ""),
        )
    else:
        inv.set(
            "pass", observed="closed", expected="closed",
            owner="validator", remediation_code="NS-REM-NONE",
        )
    ctx.add(inv)


# ---------------------------------------------------------------------------
# Configuration Severity Contract (R4)
# ---------------------------------------------------------------------------

@dataclass
class ConfigFinding:
    key: str
    status: str  # error|warning|not_applicable|pass|unknown
    code: str
    owner: str
    action: str


def _test_suites_findings(commands: dict, stacks: dict) -> list[tuple[str, str, str, str]]:
    """SPEC-NS-KIT-348: list-form commands.test is checked at load; a string form adds nothing.

    An invalid list, a misplaced test_build or a list-form stack test denies
    admission; commands.test_timeout_s beside a list is ignored, with a warning.
    """
    found = [(f"stacks.{name}.commands.test", "error", "NS-CFG-TEST-SUITES-INVALID",
              "list-form suites are top-level commands.test only")
             for name, profile in sorted(stacks.items())
             if isinstance(profile, dict) and isinstance(profile.get("commands"), dict)
             and (isinstance(profile["commands"].get("test"), list) or profile["commands"].get("test_build") is not None)]
    if not isinstance(commands.get("test"), list) and commands.get("test_build") is None:
        return found  # a string commands.test keeps its existing checks only
    try:
        import run_validation
        run_validation.plan_for(commands)
    except ImportError:
        found.append(("commands.test", "error", "NS-CFG-TEST-SUITES-INVALID", "run_validation.py is unavailable"))
    except ValueError as error:  # run_validation.TestSuitesError
        found.append(("commands.test", "error", "NS-CFG-TEST-SUITES-INVALID", str(error)))
    if isinstance(commands.get("test"), list) and "test_timeout_s" in commands:
        found.append(("commands.test_timeout_s", "warning", "NS-CFG-TEST-TIMEOUT-IGNORED",
                      "ignored for list-form commands.test: each suite's timeout_s applies"))
    return found


def classify_config_findings(findings: list[ConfigFinding]) -> tuple[str, str, int]:
    """Return the config contract's highest result, admission, and exit code."""
    statuses = {finding.status for finding in findings}
    if "error" in statuses:
        return "error", ADMISSION_DENY, 1
    if "unknown" in statuses:
        return "unknown", ADMISSION_INDETERMINATE, 2
    if "warning" in statuses:
        return "warning", ADMISSION_ALLOW, 0
    if statuses and statuses <= {"not_applicable"}:
        return "not_applicable", ADMISSION_ALLOW, 0
    return "pass", ADMISSION_ALLOW, 0


def _parallel_limit_is_fail_closed(config: dict[str, Any]) -> bool:
    """Prove the runtime disables parallel admission for an invalid limit."""
    try:
        import parallel_executor

        return parallel_executor.parallel_worker_limit(config) is None
    except (ImportError, AttributeError, TypeError, ValueError):
        return False


def evaluate_config(ctx: ValidationContext) -> tuple[list[ConfigFinding], dict[str, Any] | None, str | None]:
    """Return (findings, merged-config-or-None, config-sha256-or-None)."""
    findings: list[ConfigFinding] = []
    try:
        raw = ctx.config_path.read_bytes()
        config_sha = hashlib.sha256(raw).hexdigest()
    except OSError:
        config_sha = None

    try:
        documents = _load_config_documents(ctx.config_path)
        config = _merge_documents(documents)
    except OSError as exc:
        findings.append(ConfigFinding("<root>", "unknown", "NS-CFG-IO", "operator",
                                      f"configuration I/O failed: {exc.__class__.__name__}"))
        return findings, None, config_sha
    except ConfigParseError as exc:
        findings.append(ConfigFinding("<root>", "error", "NS-CFG-PARSE", "operator", str(exc)))
        return findings, None, config_sha

    # BUG308: one declaration/collision policy shared with actual projection.
    from verification_report import projected_section_declarations, ProjectedSectionsError
    try:
        projected_section_declarations(config)
    except ProjectedSectionsError as error:
        rule = ("NS-CFG-PROJECTED-SECTIONS-WITHHELD" if error.reason == "projected_sections_withheld"
                else "NS-CFG-PROJECTED-SECTIONS-INVALID")
        findings.append(ConfigFinding("verification.projected_sections", "error", rule, "operator", str(error)))

    from suite_lanes import configuration_warnings, resolve_catalog_configuration, read_catalog_in_root
    # The catalog path and the tracked-path inventory are repository-relative
    # (the same convention as the git-object capture). For the canonical profile
    # ctx.root is the kit directory, so resolving against it read
    # <kit>/canonical/domain-dependencies.json and reported the valid catalog as
    # suite_domain_catalog_invalid. Resolve both against the repository root;
    # read_catalog_in_root still refuses any path escaping it.
    repository_root = ctx.root
    try:
        toplevel = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=ctx.root,
            capture_output=True, text=True, check=False)
        if toplevel.returncode == 0 and toplevel.stdout.strip():
            repository_root = Path(toplevel.stdout.strip())
    except OSError:
        pass
    try:
        tracked_result = subprocess.run(['git', 'ls-files', '-z'], cwd=repository_root,
            capture_output=True, text=True, check=False)
        tracked = tracked_result.stdout.rstrip('\0').split('\0') if tracked_result.returncode == 0 else []
    except OSError:
        tracked = []
    suite_config = resolve_catalog_configuration(config, lambda path: read_catalog_in_root(repository_root, path),
                                                 tracked_paths=tracked)
    for rule, message in configuration_warnings(suite_config, tracked):
        findings.append(ConfigFinding('commands.suites', 'warning', rule, 'project-maintainer', message))

    schema_version = config.get("schema_version")
    if (
        not isinstance(schema_version, str)
        or not re.match(r"^\d+\.\d+\.\d+$", schema_version or "")
        or schema_version not in SUPPORTED_SCHEMA_VERSIONS
    ):
        findings.append(ConfigFinding("schema_version", "error", "NS-CFG-SCHEMA-VERSION", "operator",
                                       "set schema_version to a supported x.y.z value"))
    kit_version_cfg = config.get("kit_version")
    if ctx.profile == "installed":
        try:
            selected_kit_version = provenance.retained_manifest(ctx.config_path.parent).get("kit_version")
        except (provenance.MetadataError, OSError):
            selected_kit_version = None
        if selected_kit_version and kit_version_cfg != selected_kit_version:
            findings.append(ConfigFinding("kit_version", "error", "NS-CFG-KIT-VERSION", "operator",
                                           "config kit_version must match the selected installed release"))
    if kit_version_cfg is not None and not isinstance(kit_version_cfg, str):
        findings.append(ConfigFinding("kit_version", "error", "NS-CFG-KIT-VERSION", "operator",
                                       "kit_version must be a string"))

    for section in REQUIRED_CONFIG_SECTIONS:
        if not isinstance(config.get(section), dict):
            findings.append(ConfigFinding(section, "error", "NS-CFG-SECTION-MISSING", "operator",
                                           f"add a valid `{section}:` mapping section"))

    project = config.get("project") if isinstance(config.get("project"), dict) else {}
    if ctx.profile == "installed":
        # Canonical applies its own explicit source-template rule instead:
        # config.yaml in the canonical checkout is the starter template that
        # every install copies and fills in, not a host project config, so an
        # empty project.name/language there is correct, not a placeholder
        # residue. Only a real `installed` project is held to this rule.
        name = project.get("name")
        if _is_placeholder_name(name):
            findings.append(ConfigFinding("project.name", "error", "NS-CFG-IDENTITY-PLACEHOLDER", "operator",
                                           "set project.name to this project's real name"))
        language = project.get("language")
        if not isinstance(language, list) or not language or not all(
            isinstance(item, str) and item.strip() for item in language
        ):
            findings.append(ConfigFinding("project.language", "error", "NS-CFG-IDENTITY-LANGUAGE", "operator",
                                           "set project.language to a non-empty list"))
    else:
        findings.append(ConfigFinding("project", "not_applicable", "NS-CFG-OK", "validator",
                                       "canonical source-template profile: identity fields are intentionally blank"))

    commands = config.get("commands") if isinstance(config.get("commands"), dict) else {}
    stacks = config.get("stacks") if isinstance(config.get("stacks"), dict) else {}
    domain = config.get("domain") if isinstance(config.get("domain"), dict) else {}
    runner = config.get("runner") if isinstance(config.get("runner"), dict) else {}
    effective_domain = domain.get("effective") or domain.get("type") or runner.get("domain") or "code"
    if effective_domain not in EFFECTIVE_DOMAINS:
        findings.append(ConfigFinding("runner.domain", "error", "NS-CFG-DOMAIN", "operator",
                                       "set the effective domain to code, research, or analysis"))

    if ctx.profile == "installed" and effective_domain == "code":
        flat_test = str(commands.get("test", "") or "").strip()
        for key, status, code, action in _test_suites_findings(commands, stacks):  # SPEC-NS-KIT-348
            findings.append(ConfigFinding(key, status, code, "operator" if status == "error" else "project-maintainer", action))
        stack_tests_ok = bool(stacks) and all(
            isinstance(v, dict) and str(v.get("commands", {}).get("test", "") or "").strip()
            for v in stacks.values()
        )
        declared = commands.get("test_not_applicable")
        declared_reason = declared.strip() if isinstance(declared, str) else ""
        if not flat_test and not (stacks and stack_tests_ok) and declared_reason:
            findings.append(ConfigFinding("commands.test", "pass", "NS-CFG-OK", "validator", ""))
            findings.append(ConfigFinding(
                "commands.test_not_applicable", "warning", "NS-CFG-TEST-NOT-APPLICABLE",
                "project-maintainer", f"no test command by declaration: {declared_reason}"))
        elif not flat_test and not (stacks and stack_tests_ok):
            findings.append(ConfigFinding("commands.test", "error", "NS-CFG-TEST-MISSING", "operator",
                                           "configure commands.test or every stack's test command"))
        else:
            findings.append(ConfigFinding("commands.test", "pass", "NS-CFG-OK", "validator", ""))

        for key in ("build",):
            if not str(commands.get(key, "") or "").strip():
                findings.append(ConfigFinding(f"commands.{key}", "not_applicable", "NS-CFG-OK", "validator", ""))
        for key in ("lint", "type_check"):
            if not str(commands.get(key, "") or "").strip():
                findings.append(ConfigFinding(f"commands.{key}", "warning", "NS-CFG-COMMAND-OPTIONAL-EMPTY",
                                               "project-maintainer", f"consider configuring commands.{key}"))
        for key in ("format", "format_fix"):
            if not str(commands.get(key, "") or "").strip():
                findings.append(ConfigFinding(f"commands.{key}", "not_applicable", "NS-CFG-OK", "validator", ""))

        # host installs must not retain eval-project/kit-bootstrap fixtures
        flat_test_l = flat_test.lower()
        if any(marker in flat_test_l for marker in ("_eval-project", "eval-project")):
            findings.append(ConfigFinding("commands.test", "error", "NS-CFG-EVAL-PROJECT-RESIDUE", "operator",
                                           "point commands.test at this project, not the kit's eval fixture"))
    elif ctx.profile == "installed" and effective_domain in {"research", "analysis"}:
        for key in ("build", "test", "lint", "type_check", "format", "format_fix"):
            if not str(commands.get(key, "") or "").strip():
                findings.append(ConfigFinding(f"commands.{key}", "not_applicable", "NS-CFG-OK",
                                               "validator", ""))

    if "test_runner" in commands and commands["test_runner"] not in TEST_RUNNER_KINDS:
        findings.append(ConfigFinding("commands.test_runner", "error", "NS-CFG-TEST-RUNNER", "operator",
                                       "unsupported_runner_kind: set commands.test_runner to one of "
                                       + ", ".join(TEST_RUNNER_KINDS)
                                       + " (unittest and cargo have no per-test ledger parser)"))
    ledger_settings = config.get("test_status_ledger") if isinstance(config.get("test_status_ledger"), dict) else {}
    ledger_identity = ledger_settings.get("identity") if isinstance(ledger_settings.get("identity"), dict) else {}
    if "runner_kind" in ledger_identity and (
            ledger_identity["runner_kind"] not in TEST_RUNNER_KINDS
            or ("test_runner" in commands and commands["test_runner"] != ledger_identity["runner_kind"])):
        findings.append(ConfigFinding("test_status_ledger.identity.runner_kind", "error", "NS-CFG-TEST-RUNNER", "operator",
                                       "unsupported_runner_kind: test_status_ledger.identity.runner_kind must be one of "
                                       + ", ".join(TEST_RUNNER_KINDS) + " and agree with commands.test_runner"))

    mode = runner.get("mode")
    if mode is not None and mode not in RUNNER_MODES:
        findings.append(ConfigFinding("runner.mode", "error", "NS-CFG-RUNNER-MODE", "operator",
                                       f"set runner.mode to one of: {', '.join(sorted(RUNNER_MODES))}"))
    elif mode == "orchestrator":
        for field_name in ("model", "harness"):
            if not str(runner.get(field_name, "") or "").strip():
                findings.append(ConfigFinding(f"runner.{field_name}", "error", "NS-CFG-RUNNER-ORCHESTRATOR-FIELD",
                                               "operator", f"set runner.{field_name} for orchestrator mode"))

    review = config.get("review") if isinstance(config.get("review"), dict) else {}
    review_mode = review.get("mode", "self")
    if review_mode not in REVIEW_MODES:
        findings.append(ConfigFinding("review.mode", "error", "NS-CFG-REVIEW-MODE", "operator",
                                       "set review.mode to self, subagent, or hybrid"))
    personas = review.get("enabled", list(REVIEW_PERSONAS))
    if not isinstance(personas, list) or any(item not in REVIEW_PERSONAS for item in personas):
        findings.append(ConfigFinding("review.enabled", "error", "NS-CFG-REVIEW-PERSONAS", "operator",
                                       "use only documented review personas"))

    if 'persona_rethink_after_round' in review or 'finding_class_rules' in review:
        try:
            from persona_review import validate_persona_policy
            validate_persona_policy(rethink_after_round=review.get('persona_rethink_after_round', 2),
                                    class_rules=review.get('finding_class_rules', {}))
        except (ImportError, ValueError, TypeError):
            findings.append(ConfigFinding('review.persona_rethink_after_round', 'error',
                'NS-CFG-PERSONA-CONVERGENCE', 'operator',
                'use the fixed two-round persona limit and bounded literal finding_class_rules; install the whole managed helper'))

    state = config.get("nightshift_state") if isinstance(config.get("nightshift_state"), dict) else {}
    for state_key, permitted in (("telemetry", {"tracked", "state-dir"}),
                                 ("in_progress_publication", {"commit", "status-store"})):
        option = state.get(state_key, "tracked" if state_key == "telemetry" else "commit")
        if not isinstance(option, str) or option not in permitted:
            findings.append(ConfigFinding("nightshift_state." + state_key, "error", "NS-CFG-STATE-MODE",
                                           "operator", "use " + " or ".join(sorted(permitted))))
    state_policy = state.get("policy", "commit-backed")
    if state_policy not in {"commit-backed", "private-local"}:
        findings.append(ConfigFinding("nightshift_state.policy", "error", "NS-CFG-STATE-POLICY",
                                       "operator", "use commit-backed or private-local"))
    private_paths = state.get("private_paths", [".nightshift"])
    if state_policy == "private-local":
        if not isinstance(private_paths, list) or not private_paths:
            findings.append(ConfigFinding("nightshift_state.private_paths", "error", "NS-CFG-PRIVATE-PATH",
                                           "operator", "declare contained ignored private paths"))
        else:
            for raw_path in private_paths:
                candidate = Path(raw_path) if isinstance(raw_path, str) else Path("..")
                if candidate.is_absolute() or ".." in candidate.parts:
                    findings.append(ConfigFinding("nightshift_state.private_paths", "error", "NS-CFG-PRIVATE-PATH",
                                                   "operator", "private paths must stay repository-relative"))
                    break
                repo = ctx.config_path.parent
                ignored_code, _ = _git_run(repo, "check-ignore", "-q", "--", candidate.as_posix())
                tracked_code, _ = _git_run(repo, "ls-files", "--error-unmatch", "--", candidate.as_posix())
                if ignored_code != 0 or tracked_code == 0:
                    findings.append(ConfigFinding("nightshift_state.private_paths", "error",
                                                   "NS-CFG-PRIVATE-PATH", "operator",
                                                   "private-local paths must be ignored and untracked"))
                    break
    else:
        findings.append(ConfigFinding("nightshift_state.private_paths", "not_applicable", "NS-CFG-OK",
                                       "validator", ""))

    release_policy = config.get("release_policy") if isinstance(config.get("release_policy"), dict) else {}
    if release_policy.get("committed_kit", "allow") not in {"allow", "opt_out"}:
        findings.append(ConfigFinding("release_policy.committed_kit", "error", "NS-CFG-RELEASE-POLICY",
                                       "operator", "use allow or opt_out"))

    # SPEC-356 R3: release_policy.sync_files (include/exclude glob lists).
    # Structural faults (wrong shapes) are errors — they are unambiguous
    # regardless of what any particular install currently has installed.
    # Glob *membership* is a warning only: an install's managed name list
    # comes from its own release-marker.json, a snapshot of the release it
    # last received, so a legitimately managed file added since that release
    # must never deny admission over a stale marker.
    sync_files = release_policy.get("sync_files")
    if sync_files is not None:
        if not isinstance(sync_files, dict):
            findings.append(ConfigFinding("release_policy.sync_files", "error", "NS-CFG-RELEASE-POLICY-SYNC-FILES",
                                           "operator", "sync_files must be a mapping"))
        else:
            structural_error = False
            globs: list[str] = []
            for list_key in ("include", "exclude"):
                value = sync_files.get(list_key)
                if value is None:
                    continue
                if not isinstance(value, list):
                    structural_error = True
                    continue
                for item in value:
                    if not isinstance(item, str):
                        structural_error = True
                    else:
                        globs.append(item)
            if structural_error:
                findings.append(ConfigFinding("release_policy.sync_files", "error", "NS-CFG-RELEASE-POLICY-SYNC-FILES",
                                               "operator", "sync_files include/exclude must be lists of strings"))
            elif globs:
                try:
                    managed_names = {
                        str(entry.get("path"))
                        for entry in provenance.retained_manifest(ctx.config_path.parent).get("files", [])
                    }
                    resolvable = True
                except (provenance.MetadataError, OSError, ValueError, KeyError):
                    managed_names = set()
                    resolvable = False
                unmatched = (
                    not resolvable
                    or any(not any(fnmatch.fnmatch(name, glob) for name in managed_names) for glob in globs)
                )
                if unmatched:
                    findings.append(ConfigFinding(
                        "release_policy.sync_files", "warning", "NS-CFG-RELEASE-POLICY-SYNC-FILES",
                        "operator",
                        "a sync_files glob does not match this install's currently managed files "
                        "(or the managed name list could not be resolved) — verify it is intentional",
                    ))

    main_branch = (config.get("git") or {}).get("main_branch") if isinstance(config.get("git"), dict) else None
    if not isinstance(main_branch, str) or not main_branch.strip():
        findings.append(ConfigFinding("git.main_branch", "error", "NS-CFG-MAIN-BRANCH", "operator",
                                       "set a non-empty main branch"))

    circuit_breaker = config.get("circuit_breaker") if isinstance(config.get("circuit_breaker"), dict) else {}
    parallel_admission = config.get("parallel_admission") if isinstance(config.get("parallel_admission"), dict) else {}
    limit = parallel_admission.get("worker_limit", 1)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        if _parallel_limit_is_fail_closed(config):
            findings.append(ConfigFinding("parallel_admission.limit", "warning", "NS-CFG-PARALLEL-LIMIT",
                                           "operator", "parallel limit invalid; execution is fail-closed sequential"))
        else:
            findings.append(ConfigFinding("parallel_admission.limit", "error", "NS-CFG-PARALLEL-LIMIT",
                                           "operator", "invalid parallel limit lacks a proven sequential fallback"))
    for key, value in circuit_breaker.items():
        if key.startswith("max_") or key.endswith("_min") or key.endswith("_multiplier"):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                findings.append(ConfigFinding(f"circuit_breaker.{key}", "error", "NS-CFG-CIRCUIT-RANGE",
                                               "operator", "set a positive numeric threshold"))

    for stack_name, stack in stacks.items():
        if not isinstance(stack, dict):
            findings.append(ConfigFinding(f"stacks.{stack_name}", "error", "NS-CFG-STACK", "operator",
                                           "stack definitions must be mappings"))
            continue
        requires = stack.get("env", {}).get("requires", []) if isinstance(stack.get("env"), dict) else []
        if not isinstance(requires, list) or any(not isinstance(item, str) or not item.strip() for item in requires):
            findings.append(ConfigFinding(f"stacks.{stack_name}.env.requires", "error", "NS-CFG-ENV-REQUIRES",
                                           "operator", "env.requires must contain binary names"))
        else:
            for capability in requires:
                if shutil.which(capability) is None:
                    findings.append(ConfigFinding(f"stacks.{stack_name}.env.requires.{capability}", "error",
                                                   "NS-CFG-ENV-MISSING", "operator",
                                                   "install the required selected-profile capability"))

    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    if watcher.get("enabled", False):
        if watcher.get("available", True) is False:
            findings.append(ConfigFinding("watcher.available", "warning", "NS-CFG-OPTIONAL-UNAVAILABLE",
                                           "project-maintainer", "restore the optional watcher when useful"))
    else:
        findings.append(ConfigFinding("watcher.enabled", "not_applicable", "NS-CFG-OK", "validator", ""))

    metrics = config.get("metrics") if isinstance(config.get("metrics"), dict) else {}
    if metrics.get("enabled", True) is False:
        findings.append(ConfigFinding("metrics.enabled", "not_applicable", "NS-CFG-OK", "validator", ""))

    if "worktrees" not in (config.get("git") or {}):
        findings.append(ConfigFinding("git.worktrees", "pass", "NS-CFG-DEFAULT", "validator",
                                       "effective default is auto"))

    devkb = config.get("devkb") if isinstance(config.get("devkb"), dict) else {}
    devkb_path = devkb.get("path")
    if isinstance(devkb_path, str) and devkb_path:
        pass  # explicitly declared external field: absolute is allowed, never echoed

    for key in sorted(set(config) - KNOWN_TOP_LEVEL_KEYS):
        findings.append(ConfigFinding(key, "warning", "NS-CFG-UNKNOWN-KEY", "project-maintainer",
                                       "review the unrecognized configuration key"))

    return findings, config, config_sha


def check_config_invariants(ctx: ValidationContext, findings: list[ConfigFinding]) -> None:
    def worst(subset: list[ConfigFinding]) -> str:
        order = {"error": 3, "unknown": 2, "warning": 1, "not_applicable": 0, "pass": 0}
        if not subset:
            return "pass"
        return max(subset, key=lambda f: order.get(f.status, 0)).status

    def to_status(sev: str) -> tuple[str, str]:
        return {"error": ("fail", "fail"), "warning": ("warning", "warning"),
                "unknown": ("unknown", "unknown"), "pass": ("pass", "pass"),
                "not_applicable": ("not_applicable", "not_applicable")}[sev]

    def emit(inv_id: str, subset_keys: tuple[str, ...], required: bool = True) -> None:
        subset = [f for f in findings if f.key in subset_keys or f.key.split(".")[0] in subset_keys]
        sev = worst(subset)
        status, severity = to_status(sev)
        inv = Invariant(inv_id, "config", required=required)
        offenders = [f"{f.key}:{f.code}" for f in subset if f.status in ("error", "unknown")]
        inv.set(
            status, severity=severity,
            expected="no-required-config-errors", observed=f"{len(subset)}-findings-checked",
            evidence=offenders[:10],
            owner="operator" if status == "fail" else "validator",
            remediation_code=(subset[0].code if subset and subset[0].status in ("error", "unknown") else "NS-REM-NONE"),
        )
        ctx.add(inv)

    emit("CFG.PARSE_VERSION", ("<root>", "schema_version", "kit_version"))
    emit("CFG.IDENTITY", ("project",))
    emit("CFG.COMMAND_DOMAIN", ("commands", "stacks"))
    emit("CFG.RUNNER_POLICY", CFG_RUNNER_POLICY_SECTIONS)
    emit("CFG.PATH_PRIVACY", ("path", "observability"))


# ---------------------------------------------------------------------------
# Integration invariants
# ---------------------------------------------------------------------------

def check_int_git(ctx: ValidationContext) -> None:
    inv = Invariant("INT.GIT", "integration", required=True)
    code, _ = _git_run(ctx.install, "rev-parse", "--show-toplevel")
    hooks_dir = _git_path(ctx.install, "hooks")
    if code != 0 or hooks_dir is None:
        inv.set(
            "fail", observed="git-unresolved", expected="git-resolved",
            owner="operator", remediation_code="NS-REM-GIT-UNRESOLVED",
        )
    else:
        inv.set("pass", observed="resolved", expected="resolved", owner="validator", remediation_code="NS-REM-NONE")
    ctx.add(inv)


def check_int_directories(ctx: ValidationContext) -> None:
    inv = Invariant("INT.DIRECTORIES", "integration", required=True)
    required_dirs = ["specs", "reports", "metrics"] if ctx.profile == "installed" else ["specs", "reports"]
    missing = [d for d in required_dirs if not (ctx.install / d).is_dir()]
    if missing:
        inv.set(
            "warning", observed=missing, expected="present-or-safely-usable",
            owner="operator", remediation_code="NS-REM-DIR-MISSING",
            detail="directories are created on first use by the owning path, not by this read-only gate",
        )
    else:
        inv.set("pass", observed="present", expected="present", owner="validator", remediation_code="NS-REM-NONE")
    ctx.add(inv)


def check_int_hooks(ctx: ValidationContext) -> None:
    inv = Invariant("INT.HOOKS", "integration", required=(ctx.profile == "installed"))
    if ctx.profile != "installed":
        inv.set("not_applicable", observed="canonical-profile", expected="n/a", owner="validator",
                 remediation_code="NS-REM-NONE")
        ctx.add(inv)
        return
    hooks_dir = _git_path(ctx.install, "hooks")
    if hooks_dir is None:
        inv.set("fail", observed="hooks-dir-unresolved", expected="pre-commit-wired",
                 owner="operator", remediation_code="NS-REM-HOOK-MISSING")
        ctx.add(inv)
        return
    code, toplevel = _git_run(ctx.install, "rev-parse", "--show-toplevel")
    if code != 0:
        inv.set("fail", observed="git-unresolved", expected="hooks-under-git-worktree",
                owner="operator", remediation_code="NS-REM-GIT-UNRESOLVED")
        ctx.add(inv)
        return
    try:
        hooks_resolved = hooks_dir.resolve(strict=False)
        toplevel_resolved = Path(toplevel).resolve(strict=True)
        # A linked worktree's own toplevel is never an ancestor of the
        # shared hooks directory, because git hooks live in the *common*
        # git dir, not the per-worktree one (--git-path always resolves
        # against --git-common-dir for hooks). Comparing solely against
        # this worktree's own toplevel is therefore a false negative for
        # every linked worktree, even with an unset core.hooksPath and a
        # hooks dir that is genuinely shared/un-shadowed. When this repo is
        # actually a linked worktree (--git-dir != --git-common-dir), also
        # accept a hooks dir resolved *under the common git dir itself*
        # (deliberately narrow — not the main checkout's whole working
        # tree, which would accept a genuinely foreign/shadowed path that
        # merely happens to live inside the main repo's tree). A foreign
        # path resolves under neither the worktree's own toplevel nor the
        # common git dir, so this does not weaken the invariant's purpose.
        boundary_root = toplevel_resolved
        common_dir = _git_dir_output(ctx.install, "--git-common-dir")
        git_dir = _git_dir_output(ctx.install, "--git-dir")
        if common_dir is not None and git_dir is not None:
            common_dir_resolved = common_dir.resolve(strict=False)
            git_dir_resolved = git_dir.resolve(strict=False)
            is_linked_worktree = common_dir_resolved != git_dir_resolved
            if is_linked_worktree:
                try:
                    hooks_resolved.relative_to(common_dir_resolved)
                    boundary_root = common_dir_resolved
                except ValueError:
                    pass
        hooks_resolved.relative_to(boundary_root)
    except (OSError, ValueError):
        inv.set(
            "fail", observed="foreign-or-escaped", expected="hooks-under-git-worktree",
            owner="operator", remediation_code="NS-REM-HOOK-SHADOWED",
            detail="effective core.hooksPath resolves outside the selected Git worktree",
        )
        ctx.add(inv)
        return
    ancestor = hooks_resolved
    nested_boundary = False
    while ancestor != boundary_root:
        if os.path.lexists(ancestor / ".git"):
            nested_boundary = True
            break
        if ancestor.parent == ancestor:
            break
        ancestor = ancestor.parent
    if nested_boundary:
        inv.set(
            "fail", observed="nested-git-boundary", expected="hooks-owned-by-selected-worktree",
            owner="operator", remediation_code="NS-REM-HOOK-SHADOWED",
            detail="effective core.hooksPath crosses a nested Git repository boundary",
        )
        ctx.add(inv)
        return
    hook = hooks_dir / "pre-commit"
    if not hook.is_file():
        inv.set("fail", observed="missing", expected="present-and-executable",
                 owner="operator", remediation_code="NS-REM-HOOK-MISSING",
                 detail="reinstall through the whole-kit release")
        ctx.add(inv)
        return
    if not (hook.stat().st_mode & 0o111):
        inv.set("fail", observed="not-executable", expected="present-and-executable",
                 owner="operator", remediation_code="NS-REM-HOOK-MODE")
        ctx.add(inv)
        return
    try:
        content = hook.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    invokes_guard = (
        "managed_payload_provenance" in content
        or "guard_staged_install" in content
        or "release-manifest.json" in content
    )
    # An early unconditional `exit 0`/`return`/`true` before the guard marker
    # would false-green; a coarse but effective proof is that no unguarded
    # unconditional-success line appears before the first guard invocation.
    lines = content.splitlines()
    guard_line = next((i for i, ln in enumerate(lines) if "managed_payload_provenance" in ln or "guard_staged_install" in ln), None)
    shadowed = False
    if guard_line is not None:
        for ln in lines[:guard_line]:
            stripped = ln.strip()
            if stripped in ("exit 0", "return 0", "true") or re.match(r"^exit\s+0\s*$", stripped):
                shadowed = True
                break
    if invokes_guard and not shadowed:
        inv.set("pass", observed="wired", expected="wired", owner="validator", remediation_code="NS-REM-NONE")
    else:
        inv.set(
            "fail",
            observed="shadowed-or-disconnected" if shadowed else "not-wired",
            expected="wired-before-unconditional-success",
            owner="operator", remediation_code="NS-REM-HOOK-SHADOWED",
            detail="reinstall through the whole-kit release",
        )
    ctx.add(inv)


def check_int_entrypoints(ctx: ValidationContext) -> None:
    inv = Invariant("INT.ENTRYPOINTS", "integration", required=True)
    missing = entrypoint_inventory_gaps()
    for entry in ENTRYPOINT_INVENTORY:
        path = ctx.install / entry["path"]
        if not path.is_file():
            missing.append(entry["path"])
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            missing.append(entry["path"])
            continue
        if entry["marker"] not in text:
            missing.append(entry["path"])
    if missing:
        inv.set(
            "fail", observed=missing, expected="all-entrypoints-gated",
            owner="canonical-release-maintainer", remediation_code="NS-REM-ENTRYPOINT-GAP",
        )
    else:
        inv.set(
            "pass", observed=f"{len(ENTRYPOINT_INVENTORY)}/{len(ENTRYPOINT_INVENTORY)}",
            expected=f"{len(ENTRYPOINT_INVENTORY)}/{len(ENTRYPOINT_INVENTORY)}",
            owner="validator", remediation_code="NS-REM-NONE",
        )
    ctx.add(inv)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def run_validation(root: Path, profile: str, kind: str, spec_id: str | None) -> tuple[ValidationContext, list[ConfigFinding], dict[str, Any] | None, str | None]:
    if kind not in INVOCATION_KINDS:
        raise ValueError(
            f"invocation_kind {kind!r} is not in the documented vocabulary {INVOCATION_KINDS!r}"
        )
    root = root.absolute()
    install = root / ".nightshift" if profile == "installed" and (root / ".nightshift").is_dir() else root
    config_path = install / "config.yaml"
    ctx = ValidationContext(root=root, install=install, profile=profile, kind=kind, spec_id=spec_id, config_path=config_path)

    check_root_identity(ctx)
    if profile == "canonical":
        check_kit_marker_and_payload_canonical(ctx)
    else:
        check_kit_marker_and_payload_installed(ctx)
    check_kit_closure(ctx)

    findings, config, config_sha = evaluate_config(ctx)
    check_config_invariants(ctx, findings)

    check_int_git(ctx)
    check_int_directories(ctx)
    check_int_hooks(ctx)
    check_int_entrypoints(ctx)

    return ctx, findings, config, config_sha


def _atomic_write_artifact(install: Path, payload: dict[str, Any]) -> tuple[Path | None, str | None, Invariant]:
    inv = Invariant("ART.OUTPUT", "evidence", required=True)
    out_dir = install / "reports" / "_wip" / "install-validation"
    try:
        real_root = install.resolve()
        if SAFE_INVOCATION_ID.fullmatch(str(payload.get("invocation_id", ""))) is None:
            raise ValueError("invalid generated invocation id")
        for candidate in (install / "reports", install / "reports" / "_wip", out_dir):
            if candidate.is_symlink():
                raise ValueError("symlinked artifact directory")
        out_dir.mkdir(parents=True, exist_ok=True)
        if any(candidate.is_symlink() for candidate in (
            install / "reports", install / "reports" / "_wip", out_dir,
        )):
            raise ValueError("symlinked artifact directory")
        resolved_out_dir = out_dir.resolve()
        # Path/symlink-escape guard: resolved output dir must remain under
        # the resolved install root.
        resolved_out_dir.relative_to(real_root)
    except (OSError, ValueError) as exc:
        inv.set("fail", observed=str(exc.__class__.__name__), expected="writable-contained-directory",
                owner="validator", remediation_code="NS-REM-ARTIFACT-DIR")
        return None, None, inv

    invocation_id = payload["invocation_id"]
    dest = out_dir / f"{invocation_id}.json"
    body = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    lock_handle = None
    try:
        if not hasattr(os, "O_NOFOLLOW"):
            raise OSError(errno.ENOTSUP, "no no-follow file-open support")
        lock_fd = os.open(
            out_dir / ARTIFACT_LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            stat.S_IRUSR | stat.S_IWUSR,
        )
        lock_handle = os.fdopen(lock_fd, "a+")
        os.fchmod(lock_handle.fileno(), stat.S_IRUSR | stat.S_IWUSR)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd, tmp_path = tempfile.mkstemp(prefix=".validate_install-", suffix=".tmp", dir=str(out_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_path, dest)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except OSError as exc:
        inv.set("fail", observed=str(exc.__class__.__name__), expected="atomic-write-success",
                owner="validator", remediation_code="NS-REM-ARTIFACT-WRITE")
        return None, None, inv
    finally:
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                lock_handle.close()

    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    inv.set("pass", observed="written", expected="written", owner="validator", remediation_code="NS-REM-NONE",
             evidence=[_rel(install, dest)])
    return dest, digest, inv


def build_artifact(
    ctx: ValidationContext,
    config_sha: str | None,
    *,
    invocation_id: str | None = None,
) -> dict[str, Any]:
    invariants = ctx.invariants
    declared = len(invariants)
    applicable = sum(1 for i in invariants if i.status != "not_applicable")
    checked = sum(1 for i in invariants if i.status in ("pass", "fail", "warning", "unknown"))
    passed = sum(1 for i in invariants if i.status == "pass")
    failed = sum(1 for i in invariants if i.status == "fail")
    warning = sum(1 for i in invariants if i.status == "warning")
    unknown = sum(1 for i in invariants if i.status == "unknown")
    not_applicable = declared - applicable

    required_fail = any(i.required and i.status == "fail" for i in invariants)
    required_unknown = any(i.required and i.status == "unknown" for i in invariants)
    coverage_gap = not (checked == applicable and applicable > 0)

    if required_fail or coverage_gap:
        admission, exit_code = ADMISSION_DENY, 1
    elif required_unknown:
        admission, exit_code = ADMISSION_INDETERMINATE, 2
    else:
        admission, exit_code = ADMISSION_ALLOW, 0

    highest_severity = "pass"
    for status in ("fail", "unknown", "warning"):
        if any(i.status == status for i in invariants):
            highest_severity = status
            break

    try:
        expected_kit_version = release.kit_version(CANONICAL_DIR)
    except (OSError, ValueError):
        expected_kit_version = None

    payload = {
        "schema_version": SCHEMA_VERSION,
        "validator_version": VALIDATOR_VERSION,
        "invocation_id": invocation_id or uuid.uuid4().hex,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_ms": 0,
        "trust_profile": ctx.profile,
        "invocation_kind": ctx.kind,
        "admission": admission,
        "exit_code": exit_code,
        "highest_severity": highest_severity,
        "release": {"kit_version": expected_kit_version},
        "bindings": {
            "config_sha256": config_sha,
            "spec_id_sha256": (
                hashlib.sha256(ctx.spec_id.encode("utf-8")).hexdigest()
                if ctx.spec_id is not None
                else None
            ),
        },
        "coverage": {
            "declared": declared, "applicable": applicable, "checked": checked,
            "passed": passed, "failed": failed, "warning": warning,
            "unknown": unknown, "not_applicable": not_applicable,
        },
        "invariants": [i.to_dict() for i in invariants],
        "privacy": {"redaction_applied": True},
    }
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--profile", choices=("installed", "canonical"), required=True)
    parser.add_argument("--kind", choices=INVOCATION_KINDS, default="normal")
    parser.add_argument("--spec-id", default=None)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the full artifact JSON to stdout")
    args = parser.parse_args(argv)

    start = datetime.now(timezone.utc)
    try:
        ctx, findings, config, config_sha = run_validation(args.root, args.profile, args.kind, args.spec_id)
    except Exception as exc:  # noqa: BLE001 - any internal failure is indeterminate, never a crash
        print(f"INDETERMINATE: validator internal error ({exc.__class__.__name__})", file=sys.stderr)
        return 2

    # ART.OUTPUT is the last stable invariant. Its pass status is included in
    # the candidate bytes: a successful atomic write makes that statement true,
    # while a failed write produces no artifact and is reported indeterminate.
    invocation_id = uuid.uuid4().hex
    artifact_ref = f"reports/_wip/install-validation/{invocation_id}.json"
    art_inv = Invariant("ART.OUTPUT", "evidence", required=True)
    art_inv.set(
        "pass",
        observed="written",
        expected="written",
        owner="validator",
        remediation_code="NS-REM-NONE",
        evidence=[artifact_ref],
    )
    ctx.add(art_inv)
    artifact = build_artifact(ctx, config_sha, invocation_id=invocation_id)
    artifact["duration_ms"] = int((datetime.now(timezone.utc) - start).total_seconds() * 1000)

    dest, digest, written_inv = _atomic_write_artifact(ctx.install, artifact)
    if dest is None:
        ctx.invariants[-1] = written_inv
        artifact = build_artifact(ctx, config_sha, invocation_id=invocation_id)
        artifact["duration_ms"] = int((datetime.now(timezone.utc) - start).total_seconds() * 1000)

    admission = artifact["admission"]
    exit_code = artifact["exit_code"]
    if dest is None:
        admission, exit_code = ADMISSION_INDETERMINATE, 2

    receipt_ref = None
    receipt_sha256 = None
    if admission == ADMISSION_ALLOW and dest is not None and digest is not None:
        try:
            receipt_ref, receipt_sha256 = provenance.write_integrity_receipt(
                ctx.install,
                spec_id=args.spec_id or "unselected",
                invocation_id=invocation_id,
                admitted_artifact_sha256=digest,
            )
        except Exception:  # noqa: BLE001 - receipt failure is fail-closed
            admission, exit_code = ADMISSION_INDETERMINATE, 2

    label = {"allow": "ALLOW", "deny": "DENY", "indeterminate": "INDETERMINATE"}[admission]
    cov = artifact["coverage"]
    rel_dest = _rel(ctx.install, dest) if dest else "<unwritten>"
    print(f"{label} checked={cov['checked']}/{cov['applicable']} failed={cov['failed']} warning={cov['warning']} unknown={cov['unknown']} artifact={rel_dest} sha256={digest or 'n/a'} receipt={receipt_ref or 'n/a'} receipt_sha256={receipt_sha256 or 'n/a'}")
    rows = [i for i in artifact["invariants"] if i["status"] in ("fail", "warning", "unknown")][:5]
    for row in rows:
        print(f"  - {row['id']} [{row['status']}] owner={row['owner']} remedy={row['remediation_code']}")
    if args.json:
        print(json.dumps(artifact, indent=2, sort_keys=True, ensure_ascii=False))

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
