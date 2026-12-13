"""Stateless native-output interpretation and sealed ledger record codec.

Observations and hashes confer no execution, enrollment or lifecycle authority.
Diagnostic file reads require an explicit evidence root. No verifier imports.
"""
from __future__ import annotations
import copy
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def source_digest() -> str:
    source = Path(__file__)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('native evidence codec source is linked')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != _LOADED_SOURCE_SHA256:
        raise ValueError('native evidence codec source changed after import')
    return digest


GIT_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40,64}")


_PYTEST_COUNT_RE = re.compile(r"(\d+) (passed|failed|skipped|errors?)\b")


_UNITTEST_SKIP_RE = re.compile(r"skipped=(\d+)")


_XCODE_EXECUTED_RE = re.compile(
    r"Executed (\d+) tests?, with (?:(\d+) tests? skipped and )?\d+ failures? "
    r"\(\d+ unexpected\) in [0-9.]+ \(([0-9.]+)\) seconds"
)


_NS_PHASE_RE = re.compile(r"^NS-PHASE (\w+)=([0-9]+(?:\.[0-9]+)?)\s*$", re.M)


_IOS_PHASE_KEYS = ("simulator_create_s", "simulator_boot_s", "build_for_testing_s", "test_execution_s")


def parse_suite_output(output: str, *, xcode: bool = False) -> dict[str, Any]:
    """Best-effort executed/skipped counts and iOS phases; unknown stays `unavailable`."""
    result: dict[str, Any] = {"executed_tests": "unavailable", "skipped_tests": "unavailable"}
    phases: dict[str, Any] = {}
    executed = _XCODE_EXECUTED_RE.findall(output)
    if executed:
        count, skipped, wall = executed[-1]
        result["executed_tests"], result["skipped_tests"] = int(count), int(skipped or 0)
        phases["test_execution_s"] = float(wall)
    else:
        summary = [ln for ln in output.splitlines() if _PYTEST_COUNT_RE.search(ln) and " in " in ln]
        ran = _UNITTEST_RAN_RE.findall(output)
        if summary:
            counts: dict[str, int] = {}
            for number, word in _PYTEST_COUNT_RE.findall(summary[-1]):
                counts["error" if word.startswith("error") else word] = int(number)
            result["executed_tests"] = (
                counts.get("passed", 0) + counts.get("failed", 0) + counts.get("error", 0)
            )
            result["skipped_tests"] = counts.get("skipped", 0)
        elif ran:
            result["executed_tests"] = int(ran[-1])
            skipped = _UNITTEST_SKIP_RE.findall(output)
            result["skipped_tests"] = int(skipped[-1]) if skipped else 0
    for name, value in _NS_PHASE_RE.findall(output):
        phases[name] = float(value)
    if xcode:
        result["ios_phases"] = {k: v for k, v in phases.items() if k in _IOS_PHASE_KEYS}
    return result


LEDGER_SCHEMA_VERSION = 1


STATUSES = ("pass", "fail", "flaky", "unavailable")


NON_PASS = ("fail", "flaky", "unavailable")


DEFAULT_ENTRY_EXPIRY_DAYS = 30


DEFAULT_RECEIPT_TTL_DAYS = 7


LABELS = ("executed", "reused")


BUG_LINK_RE = re.compile(r"^(?:BUG|SPEC)-[A-Za-z0-9][A-Za-z0-9-]*$")


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class LedgerError(ValueError):
    """The ledger or a record could not be built or trusted."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def identity_digest(identity: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json(identity))


_NORMALISERS = (
    (re.compile(r"0x[0-9a-fA-F]+"), "<addr>"),
    (re.compile(r"/(?:private/)?(?:var|tmp)/[^\s\"']+"), "<tmp>"),
    (re.compile(r"\bline \d+"), "line <n>"),
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|seconds)\b"), "<dur>"),
)


def failure_signature(kind: str, message: str) -> str:
    """Stable signature of one failure: type plus normalised first message line."""
    first = next((line.strip() for line in (message or "").splitlines() if line.strip()), "")
    for pattern, replacement in _NORMALISERS:
        first = pattern.sub(replacement, first)
    return sha256_hex(f"{kind.strip()}\0{first}".encode("utf-8"))[:16]


def parse_junit(xml_bytes: bytes) -> tuple[list[dict[str, Any]], int]:
    """Per-test results from JUnit XML, plus the total the report itself claims.

    Skipped tests are `unavailable`, never `pass`. Test IDs are
    ``file::Class::name`` when the report carries ``file``, else
    ``classname::name``.
    """
    root = ET.fromstring(xml_bytes)
    results: list[dict[str, Any]] = []
    for case in root.iter("testcase"):
        classname = case.get("classname", "")
        name = case.get("name", "")
        path = case.get("file")
        klass = classname.rsplit(".", 1)[-1] if classname else ""
        test_id = "::".join(part for part in (path or classname, klass if path else "", name) if part)
        item: dict[str, Any] = {"id": test_id, "duration_s": float(case.get("time") or 0.0)}
        failure = next((child for child in case if child.tag in ("failure", "error")), None)
        if failure is not None:
            item["status"] = "fail"
            item["signature"] = failure_signature(
                failure.get("type") or failure.tag, failure.get("message") or (failure.text or "")
            )
        elif any(child.tag == "skipped" for child in case):
            item["status"] = "unavailable"
        else:
            item["status"] = "pass"
        results.append(item)
    claimed = 0
    for suite in ([root] if root.tag == "testsuite" else root.iter("testsuite")):
        claimed += int(suite.get("tests") or 0)
    return results, claimed


def _receipt_digest(record: Mapping[str, Any]) -> str:
    return sha256_hex(canonical_json({k: v for k, v in record.items() if k != "receipt_digest"}))


def build_record(
    identity: Mapping[str, Any],
    results: Iterable[Mapping[str, Any]],
    *,
    run_id: str,
    commit: str,
    native_result: Mapping[str, Any],
    evidence_digest: str,
    now: datetime,
    wrapper_output: Mapping[str, Any] | None = None,
    bug_links: Mapping[str, str] | None = None,
    previous: Mapping[str, Any] | None = None,
    reported_total: int | None = None,
    label: str = "executed",
    entry_expiry_days: int = DEFAULT_ENTRY_EXPIRY_DAYS,
    receipt_ttl_days: int = DEFAULT_RECEIPT_TTL_DAYS,
) -> dict[str, Any]:
    """Build a sealed ledger record. Every non-pass entry must link a BUG spec (R2)."""
    if label not in LABELS:
        raise LedgerError(f"unknown label {label!r}")
    links = dict(bug_links or {})
    prior_entries = (previous or {}).get("tests") if isinstance(previous, Mapping) else None
    tests: dict[str, dict[str, Any]] = {}
    for item in results:
        test_id, status = item.get("id"), item.get("status")
        if not isinstance(test_id, str) or not test_id or status not in STATUSES:
            raise LedgerError(f"invalid result entry: {item!r}")
        if test_id in tests:
            raise LedgerError(f"duplicate test id {test_id!r}")
        entry: dict[str, Any] = {
            "status": status,
            "duration_s": round(float(item.get("duration_s") or 0.0), 3),
        }
        if "signature" in item:
            entry["signature"] = str(item["signature"])
        if status in NON_PASS:
            old = prior_entries.get(test_id) if isinstance(prior_entries, Mapping) else None
            carried = (
                isinstance(old, Mapping) and old.get("status") == status
                and old.get("signature") == entry.get("signature")
            )
            bug = links.get(test_id) or (old.get("bug") if carried else None)
            if not isinstance(bug, str) or not BUG_LINK_RE.fullmatch(bug):
                raise LedgerError(f"non-pass entry {test_id!r} needs a BUG spec link")
            first_seen = old.get("first_seen") if carried else None
            first_seen = first_seen if _parse_iso(first_seen) else _iso(now)
            expires = old.get("expires_at") if carried and _parse_iso(old.get("expires_at")) else (
                _iso(_parse_iso(first_seen) + timedelta(days=entry_expiry_days))  # type: ignore[operator]
            )
            entry.update({"bug": bug, "first_seen": first_seen, "expires_at": expires})
        tests[test_id] = entry
    executed = sorted(i for i, e in tests.items() if e["status"] != "unavailable")
    counts = {status: sum(1 for e in tests.values() if e["status"] == status) for status in STATUSES}
    counts["executed"] = len(executed)
    # R7: totals never imply a pass. Coverage is full only when the run accounted for
    # exactly the tests it claims and none was skipped, timed out or not executed.
    full = (
        bool(tests)
        and counts["unavailable"] == 0
        and (reported_total is None or reported_total == len(tests))
        and identity.get("selection") == "full"
    )
    record: dict[str, Any] = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "label": label,
        "created": _iso(now),
        "expires_at": _iso(now + timedelta(days=receipt_ttl_days)),
        "commit": commit,
        "identity": copy.deepcopy(dict(identity)),
        "identity_digest": identity_digest(identity),
        "coverage": "full" if full else "partial",
        "executed_ids": executed,
        "counts": counts,
        "native_result": dict(native_result),
        "wrapper_output": dict(wrapper_output or {}),
        "evidence_digest": evidence_digest,
        "originating_run": run_id,
        "tests": dict(sorted(tests.items())),
    }
    record["receipt_digest"] = _receipt_digest(record)
    return record


def verify_record(record: Any) -> list[str]:
    """Structural and integrity errors; an empty list means the receipt is trusted."""
    if not isinstance(record, dict):
        return ["record is not an object"]
    errors: list[str] = []
    if record.get("schema_version") != LEDGER_SCHEMA_VERSION:
        errors.append("unsupported schema_version")
    if record.get("label") not in LABELS:
        errors.append("label must be executed or reused")
    for key in ("identity", "tests", "native_result", "counts"):
        if not isinstance(record.get(key), dict):
            errors.append(f"{key} must be an object")
    if errors:
        return errors
    if not SHA256_RE.fullmatch(str(record.get("receipt_digest", ""))) or record["receipt_digest"] != _receipt_digest(record):
        errors.append("receipt digest does not match record content")
    if record.get("identity_digest") != identity_digest(record["identity"]):
        errors.append("identity digest does not match identity")
    if not SHA256_RE.fullmatch(str(record.get("evidence_digest", ""))):
        errors.append("evidence_digest missing or malformed")
    if not record.get("originating_run"):
        errors.append("originating_run missing")
    if _parse_iso(record.get("created")) is None or _parse_iso(record.get("expires_at")) is None:
        errors.append("created/expires_at missing or malformed")
    for test_id, entry in record["tests"].items():
        if not isinstance(entry, dict) or entry.get("status") not in STATUSES:
            errors.append(f"{test_id}: invalid status")
            continue
        if entry["status"] in NON_PASS:
            if not BUG_LINK_RE.fullmatch(str(entry.get("bug", ""))):
                errors.append(f"{test_id}: non-pass entry has no BUG link")
            if _parse_iso(entry.get("first_seen")) is None or _parse_iso(entry.get("expires_at")) is None:
                errors.append(f"{test_id}: non-pass entry needs age and expiry")
    counts = record["counts"]
    for status in STATUSES:
        if counts.get(status) != sum(1 for e in record["tests"].values() if e.get("status") == status):
            errors.append(f"counts.{status} disagrees with entries")
    if record.get("executed_ids") != sorted(
        i for i, e in record["tests"].items() if e.get("status") != "unavailable"
    ):
        errors.append("executed_ids disagrees with entries")
    if record.get("coverage") == "full" and counts.get("unavailable"):
        errors.append("full coverage cannot contain unavailable tests")
    return errors


class VerdictAssemblyError(ValueError):
    """The verifier-supplied input or a raw sample cannot yield a verdict."""


_PYTEST_FAIL_LINE_RE = re.compile(r"^(?:FAILED|ERROR) (\S+?)(?: - .*)?$", re.M)


_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*$", re.M)


_UNITTEST_RESULT_RE = re.compile(r"^(OK|FAILED) ?(?:\((.*)\))?\s*$", re.M)


_UNITTEST_HEADER_RE = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)(?: .*)?$", re.M)


_XCODE_CASE_RE = re.compile(r"^Test Case '-\[(\S+) (\S+)\]' (passed|failed|skipped)\b", re.M)


_XCODE_SUMMARY_RE = re.compile(
    r"^\s*Executed (\d+) tests?, with (?:(\d+) tests? skipped and )?(\d+) failures?\b", re.M)


_SAMPLE_FORMATS_MESSAGE = (
    "the raw output matches no accepted sample format. Accepted: pytest -q (a summary line such as '3 passed in 0.1s'), "
    "junit XML, python -m unittest ('Ran N tests in Xs' then OK or FAILED (...) with FAIL:/ERROR: headers), "
    "xcodebuild test ('Test Case ... passed|failed' lines and 'Executed N tests, with F failures'). "
    'Any other runner: supply a structured sample {"executed": true, "failing": [names], "failed": n, '
    '"passed": n, "skipped": n} with failed == len(failing)'
)


def _parse_pytest_text(text: str, summary: list[str]) -> dict[str, Any]:
    # Pytest captures child runner output inside failure diagnostics. Only the
    # final outer short-summary section owns top-level failure membership.
    headers = list(re.finditer(r"^=+ short test summary info =+\s*$", text, re.M))
    outer = text[headers[-1].end():] if headers else text
    outer_summaries = [ln for ln in outer.splitlines() if _PYTEST_COUNT_RE.search(ln) and " in " in ln]
    counts: dict[str, int] = {}
    for number, word in _PYTEST_COUNT_RE.findall(summary[-1]):
        counts["error" if word.startswith("error") else word] = int(number)
    if headers and not outer_summaries:
        raise VerdictAssemblyError("missing final top-level summary after outer short-summary header")
    if len(outer_summaries) > 1:
        raise VerdictAssemblyError("conflicting or unbounded top-level summaries; supply one native invocation")
    expected = counts.get("failed", 0) + counts.get("error", 0)
    names = sorted(set(_PYTEST_FAIL_LINE_RE.findall(outer)))
    failing = names if expected else []
    if expected and not failing:
        raise VerdictAssemblyError(f"summary reports {expected} failing but no FAILED/ERROR names were found (use -rfE)")
    if expected != len(failing):
        raise VerdictAssemblyError(f"summary reports {expected} failing but only {len(failing)} top-level names were found")
    if headers and not expected and names:
        raise VerdictAssemblyError("top-level FAILED/ERROR names conflict with passing summary")
    nested = text[:headers[-1].start()] if headers else text if not expected else ""
    return {
        "executed": True, "failing": failing, "failed": expected,
        "passed": counts.get("passed", 0), "skipped": counts.get("skipped", 0),
        "nested_diagnostics": sorted(set(_PYTEST_FAIL_LINE_RE.findall(nested))),
    }


def _parse_unittest_text(text: str) -> dict[str, Any]:
    ran = int(_UNITTEST_RAN_RE.findall(text)[-1])
    result = _UNITTEST_RESULT_RE.findall(text)
    if not result:
        raise VerdictAssemblyError("unittest output has a 'Ran N tests' line but no OK / FAILED (...) result line")
    if len(result) != 1 or len(_UNITTEST_RAN_RE.findall(text)) != 1:
        raise VerdictAssemblyError("multiple unittest summaries leave ambiguous outer membership")
    verdict, detail = result[-1]
    fields = {key.strip(): int(num) for key, num in re.findall(r"([a-z ]+)=(\d+)", detail)}
    headers = _UNITTEST_HEADER_RE.findall(text)
    failing = sorted({
        dotted if dotted.rsplit(".", 1)[-1] == test else f"{dotted}.{test}" for test, dotted in headers
    })
    skipped = fields.get("skipped", 0)
    expected = fields.get("failures", 0) + fields.get("errors", 0) + fields.get("unexpected successes", 0)
    if verdict == "OK" and headers:
        raise VerdictAssemblyError("unittest output says OK but also holds FAIL:/ERROR: headers; refusing to pick one")
    if verdict == "FAILED" and not expected:
        raise VerdictAssemblyError("unittest FAILED line reports no failures= / errors= count")
    if expected and not headers:
        raise VerdictAssemblyError(f"summary reports {expected} failing but no FAIL:/ERROR: names were found")
    if len(failing) + skipped > ran:
        raise VerdictAssemblyError("unittest summary outcomes exceed executed tests")
    if expected > len(headers):
        raise VerdictAssemblyError(f"summary reports {expected} failing but only {len(headers)} FAIL:/ERROR: names were found")
    if expected != len(headers):
        raise VerdictAssemblyError(f"summary reports {expected} failing but {len(headers)} FAIL:/ERROR: headers and {len(failing)} names were found; ambiguous outer membership")
    header_lines = [match.group(0).strip() for match in _UNITTEST_HEADER_RE.finditer(text)]
    repeated = {name for name in headers if headers.count(name) > 1}
    if (len(set(header_lines)) != len(header_lines)
            or any(not re.search(r"\) \([^()\n]+\)\s*$", line)
                   for name, line in zip(headers, header_lines) if name in repeated)):
        raise VerdictAssemblyError("duplicate unittest headers without distinct subtests leave ambiguous outer membership")
    return {
        "executed": True, "failing": failing, "failed": len(failing),
        "passed": max(ran - len(failing) - skipped, 0), "skipped": skipped,
    }


def _parse_xcodebuild_text(text: str) -> dict[str, Any]:
    summaries = _XCODE_SUMMARY_RE.findall(text)
    total, skipped_text, failures = summaries[-1] if summaries else ("0", "", "0")
    if not summaries:
        raise VerdictAssemblyError("xcodebuild output has Test Case lines but no 'Executed N tests, with F failures' summary")
    outcomes: dict[str, str] = {}
    for klass, method, state in _XCODE_CASE_RE.findall(text):
        key = f"{klass}.{method}"
        outcomes[key] = "failed" if "failed" in (state, outcomes.get(key)) else state
    failing = sorted(k for k, v in outcomes.items() if v == "failed")
    if int(failures) and not failing:
        raise VerdictAssemblyError(
            f"summary reports {failures} failures but no failed Test Case names were found (names, never totals alone)")
    if "** TEST FAILED **" in text and not failing:
        raise VerdictAssemblyError("xcodebuild reports TEST FAILED but no failed Test Case names were found")
    if (len(failing) > int(failures)
            or (len(failing) < int(failures)
                and (len(outcomes) != int(total) or len(_XCODE_CASE_RE.findall(text)) != int(total)))):
        raise VerdictAssemblyError(f"summary reports {failures} failing but {len(failing)} Test Case names were found; ambiguous outer membership")
    skipped = int(skipped_text or 0)
    if len(failing) + skipped > int(total):
        raise VerdictAssemblyError("xcodebuild summary outcomes exceed executed tests")
    return {
        "executed": True, "failing": failing, "failed": len(failing),
        "passed": max(int(total) - len(failing) - skipped, 0), "skipped": skipped,
    }


def parse_raw_sample(text: str) -> dict[str, Any]:
    """Parse one raw per-sample output (junit xml, pytest -q, unittest or xcodebuild text) into a verdict sample.

    Detection is by evidence, not order: a text that matches more than one recogniser is refused.
    """
    stripped = text.lstrip()
    if stripped.startswith("<"):
        return _parse_junit(stripped)
    summary = [ln for ln in text.splitlines() if _PYTEST_COUNT_RE.search(ln) and " in " in ln]
    matched = [
        name for name, hit in (
            ("pytest", bool(summary)),
            ("unittest", bool(_UNITTEST_RAN_RE.search(text))),
            ("xcodebuild", bool(_XCODE_SUMMARY_RE.search(text) or _XCODE_CASE_RE.search(text))),
        ) if hit
    ]
    if len(matched) > 1:
        raise VerdictAssemblyError(
            f"the raw output matches more than one sample format ({', '.join(matched)}); supply one runner's output per sample")
    if not matched:
        raise VerdictAssemblyError(_SAMPLE_FORMATS_MESSAGE)
    if matched[0] == "unittest":
        return _parse_unittest_text(text)
    if matched[0] == "xcodebuild":
        return _parse_xcodebuild_text(text)
    return _parse_pytest_text(text, summary)


def _parse_junit(text: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise VerdictAssemblyError(f"junit xml does not parse: {exc}") from exc
    if root.tag not in {"testsuite", "testsuites"}:
        raise VerdictAssemblyError("junit root must be testsuite or testsuites")
    cases: list[Any] = []
    containers: list[tuple[Any, list[Any]]] = []

    def collect(node: Any) -> list[Any]:
        own = [child for child in node if child.tag == "testcase"]
        for child in node:
            if child.tag in {"testsuite", "testsuites"}:
                own.extend(collect(child))
        containers.append((node, own))
        return own

    cases = collect(root)
    if not cases:
        raise VerdictAssemblyError("junit xml holds no testcase elements")
    for node, members in containers:
        observed = {"tests": len(members),
            "failures": sum(case.find("failure") is not None for case in members),
            "errors": sum(case.find("error") is not None for case in members),
            "skipped": sum(case.find("skipped") is not None for case in members)}
        for key, count in observed.items():
            if key in node.attrib:
                try:
                    declared = int(node.get(key))
                except (TypeError, ValueError) as exc:
                    raise VerdictAssemblyError(f"junit {key} summary is not an integer") from exc
                if declared != count:
                    raise VerdictAssemblyError(f"junit {key} summary conflicts with testcase membership")
    failing, skipped = set(), 0
    failure_count = 0
    for case in cases:
        name = f"{case.get('classname')}::{case.get('name')}" if case.get("classname") else str(case.get("name"))
        if sum(case.find(tag) is not None for tag in ("failure", "error", "skipped")) > 1:
            raise VerdictAssemblyError("junit testcase has conflicting outcomes")
        if case.find("failure") is not None or case.find("error") is not None:
            failing.add(name)
            failure_count += 1
        elif case.find("skipped") is not None:
            skipped += 1
    if failure_count != len(failing):
        raise VerdictAssemblyError("junit duplicate failing testcase identities leave ambiguous membership")
    diagnostics = sorted({name for node in root.iter("system-out")
                          for name in _PYTEST_FAIL_LINE_RE.findall("".join(node.itertext()))})
    return {
        "executed": True, "failing": sorted(failing), "failed": failure_count,
        "passed": len(cases) - failure_count - skipped, "skipped": skipped,
        "nested_diagnostics": diagnostics,
    }


SUCCESS_MARKER_RE = re.compile(r"(?:\*\* TEST SUCCEEDED \*\*|Test Suite .* passed|\d+ passed)")


def native_record(exit_code: Any, *, timed_out: bool = False, output: str = "") -> dict[str, Any]:
    """The native exit is whatever was captured; a success marker or later test-case rows never infer exit 0."""
    marker = bool(SUCCESS_MARKER_RE.search(output))
    if timed_out:
        return {"state": "unavailable", "reason": "native_timeout", "exit_code": None, "suite_marker_seen": marker}
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return {"state": "unavailable", "reason": "exit_capture_missing", "exit_code": None,
                "suite_marker_seen": marker}
    return {"state": "captured", "exit_code": exit_code, "suite_marker_seen": marker}


def top_level_summary_counts(output: str) -> dict[str, Any] | None:
    """Count evidence independent of named membership, never a completed sample."""
    if output.lstrip().startswith("<"):
        try:
            root = ET.fromstring(output)
            if root.tag not in {"testsuite", "testsuites"}:
                return None
            return {"runner": "junit", "declared": {k: root.get(k) for k in
                ("tests", "failures", "errors", "skipped") if k in root.attrib}}
        except ET.ParseError:
            return None
    runner_hits = sum((
        any(_PYTEST_COUNT_RE.search(line) and " in " in line for line in output.splitlines()),
        bool(_UNITTEST_RAN_RE.search(output)),
        bool(_XCODE_SUMMARY_RE.search(output) or _XCODE_CASE_RE.search(output)),
    ))
    if runner_hits > 1:
        return None  # conflicting formats do not establish which count is outer
    headers = list(re.finditer(r"^=+ short test summary info =+\s*$", output, re.M))
    outer = output[headers[-1].end():] if headers else output
    summaries = [ln for ln in outer.splitlines() if _PYTEST_COUNT_RE.search(ln) and " in " in ln]
    if len(summaries) == 1:
        return {"runner": "pytest", "counts": {"error" if w.startswith("error") else w: int(n)
            for n, w in _PYTEST_COUNT_RE.findall(summaries[0])}}
    results = _UNITTEST_RESULT_RE.findall(output)
    if len(results) == 1 and len(_UNITTEST_RAN_RE.findall(output)) == 1:
        verdict, detail = results[-1]
        return {"runner": "unittest", "result": verdict,
                "counts": {k.strip(): int(n) for k, n in re.findall(r"([a-z ]+)=(\d+)", detail)}}
    xcode = _XCODE_SUMMARY_RE.findall(output)
    if xcode:
        total, skipped, failed = xcode[-1]
        return {"runner": "xcodebuild", "counts": {"tests": int(total), "skipped": int(skipped or 0), "failed": int(failed)}}
    return None


def suite_process_record(
    output: str, *, arm: str, invocation_identity: str, exit_code: Any,
    timed_out: bool = False, denied: bool = False, diagnostic: Any = None,
    evidence_root: Path | None = None,
) -> dict[str, Any]:
    """Native observation and diagnostic hypothesis never confer acceptance."""
    native = native_record(exit_code, timed_out=bool(timed_out), output=output)
    record: dict[str, Any] = {
        "arm": arm, "invocation_identity": invocation_identity,
        "raw_sha256": hashlib.sha256(output.encode()).hexdigest(),
        "native_exit_code": exit_code, "native": native, "state": "unavailable",
        "summary": None, "top_level_summary": top_level_summary_counts(output), "evidence_gap": None,
        "diagnostic_inventory": {
            "pytest_names": sorted(set(_PYTEST_FAIL_LINE_RE.findall(output))),
            "unittest_headers": [list(row) for row in _UNITTEST_HEADER_RE.findall(output)],
            "xcode_cases": [list(row) for row in _XCODE_CASE_RE.findall(output)],
            "membership": "unassigned; only parsed outer summary establishes failing membership",
        },
        "diagnostic": {"classification": "inconclusive", "evidence": [], "causal_confidence": "not_established"},
    }
    if denied or native["state"] != "captured" or exit_code == 124:
        record["evidence_gap"] = "launch_denied" if denied else native.get("reason", "native_exit_124_unavailable")
        return record
    try:
        summary = parse_raw_sample(output)
    except VerdictAssemblyError as exc:
        record["evidence_gap"] = str(exc)
        return record
    if exit_code == 0 and summary["failed"] or exit_code != 0 and not summary["failed"]:
        record["evidence_gap"] = "native exit conflicts with top-level summary"
        return record
    record.update(state="completed", summary=summary)
    if isinstance(diagnostic, Mapping) and diagnostic.get("classification") in {"implementation", "fixture", "environment"}:
        evidence = diagnostic.get("evidence")
        valid = isinstance(evidence, list) and bool(evidence) and evidence_root is not None
        for item in evidence if isinstance(evidence, list) else []:
            if not isinstance(item, Mapping):
                valid = False
                break
            rel = Path(str(item.get("path", "")))
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                valid = False
                break
            target = (evidence_root / rel).resolve() if evidence_root else rel
            if (not evidence_root or not target.is_relative_to(evidence_root.resolve()) or not target.is_file()
                    or hashlib.sha256(target.read_bytes()).hexdigest() != item.get("sha256")):
                valid = False
                break
        if valid:
            record["diagnostic"] = {"classification": diagnostic["classification"], "evidence": evidence,
                                    "causal_confidence": "supported_hypothesis"}
    return record



class LedgerRefusal(LedgerError):
    """A bounded public reason; private paths/exception contents stay private."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)



def _positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
