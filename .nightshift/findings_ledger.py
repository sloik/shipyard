"""SPEC284: one append-only finding/disposition log in the existing metrics area.

Recorded identities are supplied by the controller; this is an equality and
provenance guard, not authentication of arbitrary CLI callers. It never grants
lifecycle, merge or release authority. Missing legacy data stays distinguishable
from an observed ledger. Reports use latest finding state, not event-row counts.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sys
import unicodedata
from typing import Mapping

FILENAME = "findings-ledger.jsonl"
DISPOSITIONS = frozenset({"fixed", "wrong", "intentional", "immaterial", "open"})
RESULTS = frozenset({"pass", "fail", "invalid", "dispute"})
SEVERITIES = {"SUGGESTION": 0, "WARNING": 1, "CRITICAL": 2}
EVENTS = frozenset({"finding", "round_result", "owner_signoff", "escalation", "post_done_reopen", "persona_round"})


class FindingsError(ValueError):
    pass


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise FindingsError(f"{field}: expected a nonempty string of at most512 characters")
    if any(ord(char) < 32 for char in value):
        raise FindingsError(f"{field}: control characters are not allowed")
    return value


def _identity(value):
    return unicodedata.normalize("NFC", value).strip().casefold()


def _spec(value):
    value = _text(value, "spec")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}", value):
        raise FindingsError("spec must be an identifier, not a path")
    return value


def _source(value):
    value = _text(value, "source")
    if value != "verifier" and not (value.startswith("persona:") and value[8:].strip()):
        raise FindingsError("source: expected verifier or persona:<name>")
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def validate_record(raw: Mapping) -> dict:
    """Normalize one event without reading or writing a ledger."""
    if not isinstance(raw, Mapping):
        raise FindingsError("ledger row must be an object")
    row = dict(raw)
    if any(not isinstance(key, str) for key in row):
        raise FindingsError("ledger field names must be strings")
    row.setdefault("schema_version", 1)
    row.setdefault("event", "finding")
    if type(row["schema_version"]) is not int or row["schema_version"] != 1:
        raise FindingsError("unsupported findings schema_version")
    event = _text(row["event"], "event")
    if event not in EVENTS:
        raise FindingsError("unknown findings event")
    for field in ("spec", "actor"):
        _text(row.get(field), field)
    _spec(row["spec"])
    allowed = {"schema_version", "event", "event_id", "spec", "actor", "recorded_at", "head", "run_id"}
    if "head" in row:
        _text(row["head"], "head")
    if "run_id" in row:
        _text(row["run_id"], "run_id")
    if event in {"finding", "round_result", "persona_round"}:
        allowed |= {"source", "source_identity", "round"}
        row["source"] = _source(row.get("source"))
        row.setdefault("source_identity", row["source"])
        _text(row["source_identity"], "source_identity")
        _text(row.get("head"), "head")
        if type(row.get("round")) is not int or row["round"] < 1:
            raise FindingsError("round: expected a positive integer")
    if event == "finding":
        allowed |= {"finding_id", "severity", "class", "disposition", "source_occurrence"}
        if "source_occurrence" in row:
            from insight_harvest import occurrence
            if occurrence(row["source_occurrence"]) is None or row["source_occurrence"].get("origin")!="review_observed_at":raise FindingsError("invalid source occurrence")
        _text(row.get("finding_id"), "finding_id")
        severity = _text(row.get("severity"), "severity")
        disposition = _text(row.get("disposition"), "disposition")
        if severity not in SEVERITIES:
            raise FindingsError("unknown finding severity")
        if disposition not in DISPOSITIONS:
            raise FindingsError("unknown finding disposition")
        row.setdefault("class", "unclassified")
        _text(row["class"], "class")
        # Even the initial open snapshot is recorded by its controller. The
        # reviewer raises a finding in its report; it does not disposition it.
        if _identity(row["actor"]) == _identity(row["source_identity"]):
            raise FindingsError(f"self-disposition refused: {row['finding_id']}")
    elif event == "round_result":
        allowed.add("result")
        if _text(row.get("result"), "result") not in RESULTS:
            raise FindingsError("unknown review round result")
    elif event == "persona_round":
        allowed |= {"review_mode", "result", "action", "suppressed_repeats", "observations",
                    "class_coverage_sha256", "review_base", "request_sha256", "route"}
        if (not row['source'].startswith('persona:') or 'run_id' not in row
                or row.get('review_mode') not in ('full', 'diff')
                or row.get('result') not in ('pass', 'fail', 'invalid')
                or row.get('action') not in ('accept', 'patch', 'rethink', 'full_clearance', 'stalled')
                or type(row.get('suppressed_repeats')) is not int or row['suppressed_repeats'] < 0
                or not isinstance(row.get('observations'), list) or len(row['observations']) > 256):
            raise FindingsError('invalid persona round provenance')
        for field in ('class_coverage_sha256', 'request_sha256'):
            if not isinstance(row.get(field), str) or not re.fullmatch(r'[0-9a-f]{64}', row[field]):
                raise FindingsError('invalid persona round digest')
        if not isinstance(row.get('review_base'), str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', row['review_base']):
            raise FindingsError('invalid persona review base')
        for item in row['observations']:
            if (not isinstance(item, dict) or set(item) != {'finding_id', 'class', 'location_digest', 'code_sha256', 'severity'}
                    or not isinstance(item.get('severity'), str) or item['severity'] not in SEVERITIES):
                raise FindingsError('invalid persona observation')
            for field in ('finding_id', 'class'):
                _text(item.get(field), field)
            if item['class'] == 'unclassified':
                raise FindingsError('persona finding requires a class')
            for field in ('location_digest', 'code_sha256'):
                if not isinstance(item.get(field), str) or not re.fullmatch(r'[0-9a-f]{64}', item[field]):
                    raise FindingsError('invalid persona observation digest')
        if ((row['review_mode'] == 'diff' and row['round'] == 1)
                or (row['action'] == 'accept' and (row['review_mode'] != 'full' or row['result'] != 'pass'))
                or (row['action'] == 'full_clearance' and (row['review_mode'] != 'diff' or row['result'] != 'pass'))
                or (row['action'] == 'patch' and (row['round'] >= 2 or row['result'] != 'fail'))
                or (row['action'] == 'rethink' and (row['round'] < 2 or row['result'] != 'fail' or row.get('route') != 'fresh_specialist'))
                or ('route' in row and row['action'] != 'rethink')
                or (row['round'] > 5) != (row['action'] == 'stalled')):
            raise FindingsError('invalid persona round action')
    elif event == "post_done_reopen":
        allowed.add("prior_done_ref")
        _text(row.get("prior_done_ref"), "prior_done_ref")
    if event in {"owner_signoff", "escalation", "post_done_reopen"} and "event_id" not in row:
        raise FindingsError("human/reopen observations require a stable event_id for replay deduplication")
    if set(row) - allowed:
        raise FindingsError("unknown finding fields: " + ", ".join(sorted(set(row) - allowed)))
    if "recorded_at" in row:
        try:
            stamp = datetime.fromisoformat(_text(row["recorded_at"], "recorded_at").replace("Z", "+00:00"))
        except ValueError as exc:
            raise FindingsError("invalid recorded_at timestamp") from exc
        if stamp.tzinfo is None:
            raise FindingsError("recorded_at must include a timezone")
    if "event_id" not in row:
        body = {key: value for key, value in row.items() if key != "recorded_at"}
        row["event_id"] = hashlib.sha256(_json(body).encode()).hexdigest()
    _text(row["event_id"], "event_id")
    return row


def _same_event(a, b):
    return {k: v for k, v in a.items() if k != "recorded_at"} == {
        k: v for k, v in b.items() if k != "recorded_at"}


def _fold(rows):
    latest, rounds, events, persona_rounds = {}, {}, {}, {}
    for row in rows:
        previous_event = events.get(row["event_id"])
        if previous_event:
            if not _same_event(previous_event, row):
                raise FindingsError("conflicting event_id: " + row["event_id"])
            continue
        events[row["event_id"]] = row
        if row["event"] == "finding":
            key = (row["spec"], row["finding_id"])
            previous = latest.get(key)
            if previous:
                if any(row[field] != previous[field] for field in ("source", "source_identity")):
                    raise FindingsError("finding origin changed: " + row["finding_id"])
                if row["round"] < previous["round"]:
                    raise FindingsError("finding round regressed: " + row["finding_id"])
                if row["round"] == previous["round"] and row["head"] != previous["head"]:
                    raise FindingsError("finding head changed within a round: " + row["finding_id"])
                if SEVERITIES[row["severity"]] < SEVERITIES[previous["severity"]]:
                    raise FindingsError("finding severity downgrade refused: " + row["finding_id"])
            latest[key] = row
        elif row["event"] == "round_result":
            key = (row["spec"], row.get("run_id"), row["source"], row["round"])
            if key in rounds and any(row[k] != rounds[key][k] for k in ("head", "result", "source_identity")):
                raise FindingsError("conflicting review round result")
            rounds[key] = row
        elif row['event'] == 'persona_round':
            key = (row['spec'], row['run_id'], row['source'], row['round'], row['review_mode'])
            if key in persona_rounds and not _same_event(row, persona_rounds[key]):
                raise FindingsError('conflicting persona review round')
            persona_rounds[key] = row
    return {"latest": latest, "rounds": rounds, "events": events}


def _decode(text):
    if text and not text.endswith("\n"):
        raise FindingsError("unterminated findings ledger row; retain and repair the torn append")
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        try:
            rows.append(validate_record(json.loads(line)))
        except (ValueError, TypeError) as exc:
            raise FindingsError(f"findings ledger line {number}: {exc}") from exc
    _fold(rows)
    return rows


@contextmanager
def _locked(path: Path, *, write=False):
    path = Path(path)
    if path.is_symlink():
        raise FindingsError("findings ledger must not be a symlink")
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        flags = ((os.O_RDWR | os.O_CREAT | os.O_APPEND) if write else os.O_RDONLY)
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileNotFoundError:
        if write:
            raise
        yield None
        return
    with os.fdopen(fd, "a+" if write else "r", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            handle.seek(0)
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load(path: Path) -> list[dict]:
    with _locked(Path(path)) as handle:
        return [] if handle is None else _read(handle)


def _read(handle):
    try:
        return _decode(handle.read())
    except UnicodeError as exc:
        raise FindingsError("findings ledger is not valid UTF-8; retain original bytes") from exc


def append(path: Path, raw: Mapping) -> dict:
    return append_many(path, [raw])[0]


def _append_locked(handle, rows, incoming):
    known = {row["event_id"]: row for row in rows}
    additions, result = [], []
    for row in incoming:
        previous = known.get(row["event_id"])
        if previous:
            if not _same_event(previous, row):
                raise FindingsError("conflicting event_id: " + row["event_id"])
            result.append(previous)
            continue
        row.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
        additions.append(row)
        known[row["event_id"]] = row
        result.append(row)
    _fold([*rows, *additions])
    if additions:
        handle.write("".join(_json(row) + "\n" for row in additions))
        handle.flush()
        os.fsync(handle.fileno())
    return result


def append_many(path: Path, records) -> list[dict]:
    """Validate the complete import before a serialized append; no schema-error prefix."""
    incoming = [validate_record(raw) for raw in records]
    with _locked(Path(path), write=True) as handle:
        return _append_locked(handle, _read(handle), incoming)


def append_derived(path: Path, build) -> list[dict]:
    """Derive a controller event against the same locked prefix that is appended.

    The callback is parent code, not a report/CLI-provided program. The existing
    ledger remains the only store/lock and retains its torn-write limitations.
    """
    with _locked(Path(path), write=True) as handle:
        rows = _read(handle)
        incoming = [validate_record(raw) for raw in build(tuple(rows))]
        return _append_locked(handle, rows, incoming)


def record_review(path: Path, data: Mapping, *, spec: str, head: str, round_number: int,
                  source: str, source_identity: str, actor: str, result: str, run_id: str | None = None):
    """Controller imports explicit stable IDs; never invent identities from prose."""
    if not isinstance(data, Mapping) or data.get("spec_id") != spec:
        raise FindingsError("review report spec identity mismatch")
    issues = data.get("issues")
    if not isinstance(issues, list):
        raise FindingsError("review report issues must be a list")
    if _text(data.get("final_assessment"), "final_assessment") not in {"pass", "pass_with_warnings", "fail"}:
        raise FindingsError("review report final_assessment is required")
    if result == "pass" and data["final_assessment"] == "fail":
        raise FindingsError("failed review cannot supply a pass round result")
    common = {"spec": spec, "head": head, "round": round_number, "source": source,
              "source_identity": source_identity, "actor": actor}
    if run_id is not None:
        common["run_id"] = _text(run_id, "run_id")
    rows = []
    seen = set()
    if 'observed_at' in data:
        from insight_harvest import occurrence
        original={'schema_version':1,'origin':'review_observed_at','occurred_at':data['observed_at'],
            'source_sha256':hashlib.sha256(_json(dict(data)).encode()).hexdigest()}
        if occurrence(original) is None:raise FindingsError('invalid original report observed_at')
        common['source_occurrence']=original
    for issue in issues:
        if not isinstance(issue, Mapping):
            raise FindingsError("review issue must be an object")
        finding_id = _text(issue.get("finding_id"), "finding_id")
        if finding_id in seen:
            raise FindingsError("duplicate finding_id in review: " + finding_id)
        seen.add(finding_id)
        finding_class = issue.get("finding_class")
        if source.startswith('persona:') and (not isinstance(finding_class, str)
                or not finding_class.strip() or finding_class == 'unclassified'):
            raise FindingsError('persona finding requires a class')
        rows.append({**common, "event": "finding", "finding_id": finding_id,
                     "severity": issue.get("severity"),
                     "class": "unclassified" if finding_class is None else finding_class,
                     "disposition": "open"})
    rows.append({**{k:v for k,v in common.items() if k!="source_occurrence"}, "event": "round_result", "result": result})
    return append_many(path, rows)


def open_required(rows, spec):
    return sorted(row["finding_id"] for row in _fold(rows)["latest"].values()
                  if row["spec"] == spec and row["severity"] in {"CRITICAL", "WARNING"}
                  and row["disposition"] == "open")


def _require_report_coverage(path, rows, spec):
    # Only an actual kit metrics directory identifies a reports root. Arbitrary
    # standalone ledger files do not trigger scans of unrelated parent paths.
    if Path(path).parent.name != "metrics":
        return
    report_path = Path(path).parent.parent / "reports" / spec / "verification.json"
    if not report_path.exists() and not report_path.is_symlink():
        return  # legacy/no report; existing report/delivery gates remain separate
    if report_path.is_symlink():
        raise FindingsError("finding coverage report must not be a symlink")
    try:
        data = json.loads(report_path.read_text())
    except (OSError, ValueError) as exc:
        raise FindingsError("finding coverage report is unreadable") from exc
    if not isinstance(data, Mapping) or data.get("spec_id") != spec or not isinstance(data.get("issues"), list):
        raise FindingsError("finding coverage report identity or issues malformed")
    latest = _fold(rows)["latest"]
    for issue in data["issues"]:
        if not isinstance(issue, Mapping):
            raise FindingsError("finding coverage report severity malformed")
        if _text(issue.get("severity"), "report severity") not in SEVERITIES:
            raise FindingsError("finding coverage report severity malformed")
        if issue["severity"] == "SUGGESTION":
            continue
        finding_id = _text(issue.get("finding_id"), "required report finding_id")
        observed = latest.get((spec, finding_id))
        if (observed is None or observed["disposition"] == "open"
                or SEVERITIES[observed["severity"]] < SEVERITIES[issue["severity"]]):
            raise FindingsError("required report finding lacks disposition: " + finding_id)


def require_persona_clear(rows, spec):
    """New source-bound persona decisions must finish with full clearance.

    Legacy specs without persona_round observations keep their original path;
    no historical rounds or passes are invented. A later run can supply a fresh
    full review; earlier run counts remain separate in telemetry.
    """
    latest = {}
    for row in rows:
        if row['spec'] == spec and row['event'] == 'persona_round':
            latest[row['source']] = row
    if any(row['review_mode'] != 'full' or row['result'] != 'pass' or row['action'] != 'accept'
           for row in latest.values()):
        raise FindingsError('persona review requires full clearance before terminalization')


def require_terminal_clear(path: Path, spec: str, *, terminal_status="done"):
    _spec(spec)
    rows = load(path)
    missing = open_required(rows, spec)
    if missing:
        raise FindingsError("open findings require disposition: " + ", ".join(missing))
    _require_report_coverage(path, rows, spec)
    if terminal_status == "done":
        require_persona_clear(rows, spec)


@contextmanager
def terminal_guard(path: Path, spec: str, *, terminal_status="done"):
    """Serialize actual terminal persistence with append, including first create.

    Hold this context through the owner's terminal write. Inspection/rendering
    uses require_terminal_clear instead and does not create legacy files.
    """
    _spec(spec)
    with _locked(Path(path), write=True) as handle:
        rows = _read(handle)
        missing = open_required(rows, spec)
        if missing:
            raise FindingsError("open findings require disposition: " + ", ".join(missing))
        _require_report_coverage(path, rows, spec)
        if terminal_status == "done":
            require_persona_clear(rows, spec)
        yield rows


def persona_projection(rows, spec):
    """Separate run-scoped full-clearance counts; diff observations cannot pass."""
    events = [row for row in rows if row['spec'] == spec and row['event'] == 'persona_round']
    output = {}
    for source, run_id in sorted({(row['source'], row['run_id']) for row in events}):
        observed = [row for row in events if row['source'] == source and row['run_id'] == run_id]
        accepted = [row['round'] for row in observed if row['review_mode'] == 'full'
                    and row['result'] == 'pass' and row['action'] == 'accept']
        first = min(accepted, default=None)
        rounds = {row['round'] for row in observed}
        contiguous = first is not None and set(range(1, first + 1)).issubset(rounds)
        output.setdefault(source[8:], {})[run_id] = first if contiguous else None
    return output


def report(rows) -> dict:
    state = _fold([validate_record(row) for row in rows])
    findings = list(state["latest"].values())
    closed = [row for row in findings if row["source"] == "verifier" and row["disposition"] != "open"]
    fixed = sum(row["disposition"] == "fixed" for row in closed)
    specs = sorted({row["spec"] for row in state["events"].values()})
    per_spec = {}
    for spec in specs:
        selected = [row for row in findings if row["spec"] == spec]
        rounds = [row for row in state["rounds"].values() if row["spec"] == spec]
        passed = {}
        for source in sorted({row["source"] for row in rounds} | {row["source"] for row in selected}):
            observed = {row["round"]: row["result"] for row in rounds if row["source"] == source}
            first = min((r for r, result in observed.items() if result == "pass"), default=None)
            contiguous = first is not None and sum(r <= first for r in observed) == first
            passed[source] = first if contiguous else None
        events = [row for row in state["events"].values() if row["spec"] == spec]
        per_spec[spec] = {"findings": len(selected),
                          "open": sum(row["disposition"] == "open" for row in selected),
                          "unclassified": sum(row["class"] == "unclassified" for row in selected),
                          "rounds_to_pass": {"verifier": passed.get("verifier"),
                              "personas": {source[8:]: value for source, value in passed.items() if source.startswith("persona:")}},
                          "human_touches": sum(row["event"] in {"owner_signoff", "escalation"} for row in events),
                          "post_done_reopen": any(row["event"] == "post_done_reopen" for row in events)}
        persona_rows = [row for row in events if row['event'] == 'persona_round']
        if persona_rows:
            per_spec[spec]['persona_rounds_to_pass'] = persona_projection(events, spec)
            per_spec[spec]['persona_suppressed_repeats'] = sum(row['suppressed_repeats'] for row in persona_rows)
    return {"schema_version": 1, "observation_scope": "recorded_events_only",
            "verifier_precision": {"fixed": fixed, "non_open": len(closed),
                                   "value": fixed / len(closed) if closed else None},
            "open": sum(row["disposition"] == "open" for row in findings),
            "unclassified": sum(row["class"] == "unclassified" for row in findings), "specs": per_spec}


def projection_from_rows(rows, spec: str) -> dict:
    """Project an already locked snapshot without reacquiring its file lock."""
    summary = report(rows)
    row = summary["specs"].get(spec)
    if row is None:
        return {}
    projected = {"findings": {"schema_version": 1, "observation_scope": summary["observation_scope"],
                         **{key: row[key] for key in ("findings", "open", "unclassified", "rounds_to_pass")}},
            "human_touches": row["human_touches"], "post_done_reopen": row["post_done_reopen"]}
    personas = persona_projection(rows, spec)
    if personas:
        projected['persona_rounds_to_pass'] = personas
        projected['persona_suppressed_repeats'] = row['persona_suppressed_repeats']
    return projected


def metrics_projection(path: Path, spec: str) -> dict:
    if not Path(path).exists() and not Path(path).is_symlink():
        return {}
    return projection_from_rows(load(path), spec)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=Path(__file__).resolve().parent / "metrics" / FILENAME)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("report")
    sub.add_parser("validate")
    write = sub.add_parser("append")
    write.add_argument("--record", type=Path, required=True)
    gate = sub.add_parser("terminal-check")
    gate.add_argument("--spec", required=True)
    review = sub.add_parser("record-review")
    review.add_argument("--report", type=Path, required=True)
    review.add_argument("--spec", required=True)
    review.add_argument("--head", required=True)
    review.add_argument("--round", type=int, required=True)
    review.add_argument("--source", required=True)
    review.add_argument("--source-identity", required=True)
    review.add_argument("--actor", required=True)
    review.add_argument("--result", choices=sorted(RESULTS), required=True)
    review.add_argument("--run-id", default=None)
    args = parser.parse_args(argv)
    try:
        if args.command == "append":
            result = append(args.ledger, json.loads(args.record.read_text()))
        elif args.command == "record-review":
            result = record_review(args.ledger, json.loads(args.report.read_text()), spec=args.spec,
                                   head=args.head, round_number=args.round, source=args.source,
                                   source_identity=args.source_identity, actor=args.actor, result=args.result,
                                   run_id=args.run_id)
        elif args.command == "report":
            result = report(load(args.ledger))
        elif args.command == "terminal-check":
            require_terminal_clear(args.ledger, args.spec)
            result = {"terminal_findings": "clear", "spec": args.spec}
        else:
            result = {"valid": True, "events": len(load(args.ledger))}
    except (OSError, ValueError, TypeError) as exc:
        print(f"findings ledger: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
