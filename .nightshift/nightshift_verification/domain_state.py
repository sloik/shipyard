"""Native execution provenance, using exact ports from the durable authority.

Owns only its native table and guards. Lifecycle state and repository ownership
stay in StatusStore; public restoration accepts that concrete authority only.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from .native_ledger import _check_ledger_owner
from .native_evidence import verify_record
import hashlib
import json
import re


@dataclass(frozen=True)
class Port:
    require_repository: Callable
    connect: Callable
    clock: Callable
    error_type: type[Exception]


def record(port, repository: Path, record: dict[str, Any], *, owner, producer=None) -> dict[str, Any]:
    """Persist only an actually captured live-owner receipt, never a status.

    This table shares the existing repository-bound authority. An exported
    JSON artifact is not this authority and cannot enroll itself here.
    """
    import hmac
    from nightshift_verification.domain_runs import _errors
    port.require_repository(repository)
    _check_ledger_owner(owner, repository)
    if not isinstance(record, dict):
        raise port.error_type('domain execution receipt is invalid')
    # Freeze caller data before checking its live enrollment and bytes.
    frozen = json.loads(json.dumps(record, sort_keys=True, allow_nan=False))
    digest = frozen.get('receipt_digest')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise port.error_type('domain execution receipt is invalid')
    expected = hmac.new(owner.key, digest.encode(), hashlib.sha256).hexdigest()
    if (not hmac.compare_digest(owner.domain_receipts.get(digest, ''), expected)
            or frozen.get('originating_run') != owner.run_id
            or _errors(frozen, frozen.get('identity', {}), producer=producer)):
        raise port.error_type('domain execution requires its actual native owner')
    encoded = json.dumps(frozen, sort_keys=True, separators=(',', ':'), allow_nan=False)
    with closing(port.connect()) as conn:
        with conn:
            old = conn.execute('SELECT record_json FROM domain_executions WHERE receipt_digest=?', (digest,)).fetchone()
            if old is not None and old['record_json'] != encoded:
                raise port.error_type('domain execution receipt conflicts with persisted evidence')
            conn.execute('INSERT OR IGNORE INTO domain_executions '
                '(receipt_digest, run_id, spec_id, recorded_at, record_json) VALUES (?,?,?,?,?)',
                (digest, owner.run_id, frozen['producer']['spec_id'], port.clock(), encoded))
    result = read(port, repository, digest)
    if result is None:
        raise port.error_type('domain execution durable readback failed')
    return result


def read(port, repository: Path, receipt_digest: str) -> dict[str, Any] | None:
    """Read immutable native provenance from this bound authority only."""
    port.require_repository(repository)
    if not isinstance(receipt_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', receipt_digest):
        raise port.error_type('domain execution receipt is invalid')
    with closing(port.connect()) as conn:
        row = conn.execute('SELECT * FROM domain_executions WHERE receipt_digest=?', (receipt_digest,)).fetchone()
    if row is None:
        return None
    try:
        record = json.loads(row['record_json'])
        if (verify_record(record) or record['receipt_digest'] != receipt_digest
                or record['originating_run'] != row['run_id']
                or record['producer']['spec_id'] != row['spec_id']):
            raise ValueError('domain execution record mismatch')
    except (KeyError, ValueError, TypeError) as error:
        raise port.error_type('persisted domain execution is corrupt') from error
    return {'receipt_digest': receipt_digest, 'recorded_at': row['recorded_at'], 'record': record}


def candidates(port, repository: Path, *, run_id: str) -> list[str]:
    """Bounded deterministic index hints, with no grant of execution authority."""
    port.require_repository(repository)
    if not isinstance(run_id, str) or not run_id:
        raise port.error_type('domain execution run is invalid')
    with closing(port.connect()) as conn:
        rows = conn.execute('SELECT receipt_digest FROM domain_executions WHERE run_id=? '
                            'ORDER BY recorded_at DESC, receipt_digest LIMIT 128', (run_id,)).fetchall()
    return [row['receipt_digest'] for row in rows]
