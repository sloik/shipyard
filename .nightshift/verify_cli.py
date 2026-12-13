"""Optional project verification commands and schema1 prove receipts (SPEC289).

No shell execution or unsandboxed fallback. Declared receipt fields are claims;
acceptance additionally reads retained source-of-truth bytes after cleanup.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping

SUBCOMMANDS = frozenset({'doctor', 'drive', 'inspect', 'prove'})
VERIFIER_COMMANDS = frozenset({'doctor', 'prove'})
STEP_KINDS = frozenset({'launch', 'doctor', 'action', 'readback', 'cleanup'})
SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
SHELLS = frozenset({'sh', 'bash', 'zsh', 'dash', 'fish', 'cmd', 'powershell', 'pwsh'})


class VerifyRefusal(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise VerifyRefusal(code)


def _text(value):
    return type(value) is str and bool(value.strip()) and '\x00' not in value


def _relative(value):
    return (_text(value) and not PurePosixPath(value).is_absolute()
            and '..' not in PurePosixPath(value).parts and '\\' not in value
            and str(PurePosixPath(value)) == value and value != '.')


def _keys(value, required, optional=()):
    return isinstance(value, dict) and required <= value.keys() <= required | set(optional)


def parse_verifier(config: Mapping) -> dict | None:
    """Absent/null is disabled. Unknown keys/types/commands fail closed."""
    value = config.get('verifier')
    if value is None:
        return None
    _require(isinstance(value, dict), 'verify_config_shape')
    if 'first_time_user' in value:
        from first_time_user import load_binding, FirstUserRefusal
        try:
            load_binding(config)
        except FirstUserRefusal as error:
            raise VerifyRefusal(error.code) from error
        # This optional role grants no deterministic verifier command authority.
        value = {key: item for key, item in value.items() if key != 'first_time_user'}
        if not value:
            return None
    if 'judge' in value:
        from eval.advisory_judge import load_binding, JudgeConfigurationError
        try:
            load_binding(config)
        except JudgeConfigurationError as error:
            raise VerifyRefusal(error.code) from error
        # Judge metadata grants no project-command or retained-receipt authority.
        # A judge-only block leaves the deterministic verifier disabled.
        value = {key: item for key, item in value.items() if key != 'judge'}
        if not value:
            return None
    _require(_keys(value, {'identity', 'subcommands', 'verifier_allowlist', 'sources'}), 'verify_config_shape')
    identity = value['identity']
    _require(_keys(identity, {'kind', 'name'}) and type(identity['kind']) is str and identity['kind'] in {'cli', 'skill'}
             and _relative(identity['name']), 'verify_identity_invalid')
    commands = value['subcommands']
    _require(isinstance(commands, dict) and bool(commands), 'verify_commands_invalid')
    _require(all(type(name) is str and name in SUBCOMMANDS for name in commands), 'verify_unknown_subcommand')
    for argv in commands.values():
        _require(type(argv) is list and bool(argv) and all(_text(arg) for arg in argv), 'verify_argv_invalid')
        _require(_relative(argv[0]) and '/' in argv[0] and PurePosixPath(argv[0]).name not in SHELLS,
                 'verify_executable_invalid')
        _require(not any(arg in {'-c', '--command', '-Command', '-EncodedCommand'} for arg in argv[1:]), 'verify_shell_refused')
    allow = value['verifier_allowlist']
    _require(type(allow) is list and all(type(item) is str and item in VERIFIER_COMMANDS and item in commands for item in allow)
             and len(allow) == len(set(allow)), 'verify_allowlist_invalid')
    sources = value['sources']
    _require(isinstance(sources, dict) and all(_text(key) and _relative(path) for key, path in sources.items()), 'verify_sources_invalid')
    _require('prove' not in commands or bool(sources), 'verify_sources_required')
    return json.loads(json.dumps(value))


def resolve_command(contract: dict | None, command: str) -> tuple[str, ...]:
    _require(contract is not None, 'verify_disabled')
    contract = parse_verifier({'verifier': contract})
    _require(type(command) is str and command in VERIFIER_COMMANDS, 'verify_command_refused')
    _require(command in contract['verifier_allowlist'] and command in contract['subcommands'], 'verify_not_allowlisted')
    return tuple(contract['subcommands'][command])


def _file(root: Path, relative: str) -> Path:
    _require(_relative(relative), 'verify_artifact_path_invalid')
    root = root.resolve()
    path = root / relative
    # No symlink in any component, even one which currently resolves inside root.
    _require(all(not ancestor.is_symlink() for ancestor in [path, *path.parents] if ancestor != root.parent), 'verify_artifact_symlink')
    _require(path.resolve().is_relative_to(root) and path.is_file(), 'verify_artifact_missing')
    return path


def load_receipt(path: Path) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            _require(key not in result, 'verify_receipt_duplicate_key')
            result[key] = value
        return result
    try:
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(VerifyRefusal('verify_receipt_nonfinite')))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise VerifyRefusal('verify_receipt_unreadable') from error


def validate_receipt(receipt: dict, *, expected_head: str, coordinate: str,
                     contract: dict, evidence_root: Path) -> dict:
    """Validate claims against retained bytes; never infer execution authenticity.

    project-candidate receipts bind the pre-evidence implementation commit pinned
    by the parent. verifier-surface receipts bind only the sanitized synthetic
    head. Caller must select one coordinate; they are never interchangeable.
    """
    contract = parse_verifier({'verifier': contract})
    _require(contract is not None and 'prove' in contract['verifier_allowlist'], 'verify_not_allowlisted')
    _require(type(expected_head) is str and SHA.fullmatch(expected_head), 'verify_expected_head_invalid')
    _require(coordinate in {'project-candidate', 'verifier-surface'}, 'verify_coordinate_invalid')
    _require(_keys(receipt, {'schema_version', 'head_sha', 'head_coordinate', 'exit_status',
                            'evidence_survived_cleanup', 'steps', 'skipped_steps'}), 'verify_receipt_shape')
    _require(type(receipt['schema_version']) is int and receipt['schema_version'] == 1, 'verify_receipt_schema')
    _require(receipt['head_coordinate'] == coordinate, 'verify_coordinate_mismatch')
    _require(receipt['head_sha'] == expected_head, 'verify_stale_head')
    _require(type(receipt['exit_status']) is int and receipt['exit_status'] == 0, 'verify_exit_nonzero')
    _require(receipt['evidence_survived_cleanup'] is True, 'verify_cleanup_not_survived')
    _require(type(receipt['skipped_steps']) is list and not receipt['skipped_steps'], 'verify_incomplete_journey')
    steps = receipt['steps']
    _require(type(steps) is list and bool(steps), 'verify_steps_invalid')
    kinds = []
    artifact_hashes = {}
    for step in steps:
        _require(_keys(step, {'kind', 'action', 'result'}, {'readback'}), 'verify_step_shape')
        kind = step['kind']
        _require(type(kind) is str and kind in STEP_KINDS, 'verify_step_kind_unknown')
        _require(_text(step['action']) and _text(step['result']), 'verify_step_text_invalid')
        kinds.append(kind)
        if kind == 'readback':
            readback = step.get('readback')
            _require(_keys(readback, {'source', 'source_id', 'sha256'}), 'verify_readback_shape')
            _require(readback['source'] == 'retained-state-file', 'verify_readback_not_source_of_truth')
            source = readback['source_id']
            _require(type(source) is str and source in contract['sources'], 'verify_readback_source_unknown')
            digest = readback['sha256']
            _require(type(digest) is str and DIGEST.fullmatch(digest), 'verify_readback_digest_invalid')
            target = _file(evidence_root, contract['sources'][source])
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
            _require(actual == digest, 'verify_readback_bytes_changed')
            artifact_hashes[source] = actual
        else:
            _require('readback' not in step, 'verify_readback_misplaced')
    _require(kinds[0] == 'launch' and kinds[-1] == 'cleanup' and 'doctor' in kinds
             and 'action' in kinds and 'readback' in kinds, 'verify_journey_incomplete')
    _require(kinds.index('doctor') < kinds.index('action') < kinds.index('readback') < len(kinds)-1,
             'verify_journey_order')
    return {'head_sha': expected_head, 'head_coordinate': coordinate, 'artifact_sha256': artifact_hashes}


def isolation_command(repository: Path, data: Path, argv: tuple[str, ...], *, platform=None) -> list[str]:
    """Closed host adapters; no generic shell or unsafe degraded execution."""
    platform = sys.platform if platform is None else platform
    repository, data = repository.resolve(), data.resolve()
    _require(repository != data and not repository.is_relative_to(data) and not data.is_relative_to(repository), 'verify_isolation_overlap')
    _require(_relative(argv[0]), 'verify_executable_invalid')
    executable = _file(repository, argv[0])
    _require(os.access(executable, os.X_OK), 'verify_executable_not_executable')
    if platform == 'darwin':
        sandbox = shutil.which('sandbox-exec')
        _require(sandbox is not None, 'verify_isolation_unavailable')
        # JSON escaping is valid for Seatbelt string literals; no shell involved.
        profile = '(version 1)(deny default)(allow process-exec)(allow process-fork)(allow process-info*)(allow signal (target same-sandbox))(allow sysctl-read)(allow file-read* (literal "/") (subpath "/usr") (subpath "/bin") (subpath "/System") (subpath "/Library/Developer") (subpath "/Library/Frameworks/Python.framework") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random") (subpath ' + json.dumps(str(repository)) + ') (subpath ' + json.dumps(str(data)) + '))(allow file-write* (subpath ' + json.dumps(str(data)) + '))'
        # realpath() for the already allowed developer runtimes traverses this
        # parent. Metadata does not authorize listing or reading its contents.
        profile += '(allow file-read-metadata (literal "/Library"))'
        return [sandbox, '-p', profile, str(executable), *argv[1:]]
    if platform.startswith('linux'):
        bwrap = shutil.which('bwrap')
        _require(bwrap is not None, 'verify_isolation_unavailable')
        result = [bwrap, '--unshare-all', '--die-with-parent', '--new-session', '--proc', '/proc', '--dev', '/dev']
        for path in ('/usr', '/bin', '/lib', '/lib64'):
            if Path(path).exists():
                result += ['--ro-bind', path, path]
        return [*result, '--ro-bind', str(repository), str(repository), '--bind', str(data), str(data),
                '--chdir', str(repository), str(executable), *argv[1:]]
    raise VerifyRefusal('verify_isolation_unavailable')


def observe_checkout_head(repository: Path, expected_head: str) -> str:
    """Read actual source identity without invoking project hooks or fsmonitor."""
    environment = {'PATH': '/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_CONFIG_GLOBAL': os.devnull, 'LANG': 'C.UTF-8'}
    git = ['git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
           '-c', 'core.hooksPath=' + os.devnull, '-C', str(repository.resolve())]
    try:
        head = subprocess.check_output([*git, 'rev-parse', '--verify', 'HEAD^{commit}'],
            env=environment, stderr=subprocess.PIPE, text=True).strip()
        _require(head == expected_head, 'verify_stale_head')
        dirty = subprocess.check_output([*git, 'status', '--porcelain', '--untracked-files=all'],
            env=environment, stderr=subprocess.PIPE, text=True).strip()
        _require(not dirty, 'verify_surface_dirty')
        return head
    except (OSError, subprocess.SubprocessError) as error:
        raise VerifyRefusal('verify_source_unavailable') from error


def run_command(contract: dict | None, command: str, *, repository: Path, evidence_root: Path,
                head_sha: str, coordinate: str, timeout: float = 120,
                dispatch_plan: Mapping | None = None, source_review: Mapping | None = None) -> dict:
    """Run exactly one configured command; caller owns the isolated retained data.

    evidence_root must be new, outside repository. Doctor gets a disposable data
    root; prove preserves this root for independent post-cleanup receipt admission.
    """
    argv = resolve_command(contract, command)
    _require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0, 'verify_timeout_invalid')
    _require(type(head_sha) is str and SHA.fullmatch(head_sha), 'verify_expected_head_invalid')
    _require(coordinate in {'project-candidate', 'verifier-surface'}, 'verify_coordinate_invalid')
    def source_gate():
        if coordinate == 'verifier-surface':
            from source_compliance import launch, SourceReviewRefusal
            try:
                if dispatch_plan is None:
                    raise SourceReviewRefusal('source_review_required_before_native')
                return launch(dispatch_plan, source_review, arm='head', command=command, root=repository, project_verifier=True)
            except (ValueError, OSError) as error:
                raise VerifyRefusal(str(error).split(':', 1)[0]) from error
        return None
    source_gate()
    observe_checkout_head(repository, head_sha)
    _require(not evidence_root.exists(), 'verify_evidence_root_exists')
    evidence_root.mkdir(parents=True, mode=0o700)
    try:
        invocation = isolation_command(repository, evidence_root, argv)
        environment = {'PATH': '/usr/bin:/bin', 'HOME': str(evidence_root), 'TMPDIR': str(evidence_root),
                       'NIGHTSHIFT_VERIFY_DATA': str(evidence_root), 'NIGHTSHIFT_VERIFY_HEAD': head_sha,
                       'NIGHTSHIFT_VERIFY_COORDINATE': coordinate, 'LANG': 'C.UTF-8'}
        phase = source_gate()
        process = subprocess.Popen(invocation, cwd=repository, env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        try:
            process.communicate(timeout=timeout)
        finally:
            # Kill only this invocation's process group, including timeout/error
            # descendants; never signal by executable name or a shared owner PID.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        _require(process.returncode == 0, 'verify_process_failed')
        if command == 'doctor':
            return {'command': command, 'exit_status': 0, **({'source_review_launch': phase} if phase else {})}
        receipt_path = evidence_root / 'prove-receipt.json'
        # Receipt must be emitted as its named retained artifact, not parsed from
        # a success string or response body.
        receipt = load_receipt(receipt_path)
        admission = validate_receipt(receipt, expected_head=head_sha, coordinate=coordinate,
                                     contract=contract, evidence_root=evidence_root)
        return {'command': command, 'receipt': str(receipt_path), 'admission': admission,
            **({'source_review_launch': phase} if phase else {})}
    except subprocess.TimeoutExpired as error:
        raise VerifyRefusal('verify_process_timeout') from error
    except OSError as error:
        raise VerifyRefusal('verify_process_unavailable') from error
    finally:
        if command == 'doctor':
            shutil.rmtree(evidence_root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=sorted(VERIFIER_COMMANDS))
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--repository', type=Path, required=True)
    parser.add_argument('--evidence-root', type=Path, required=True)
    parser.add_argument('--head', required=True)
    parser.add_argument('--coordinate', choices=['project-candidate', 'verifier-surface'], required=True)
    for flag in ('--plan', '--source-review'):
        parser.add_argument(flag, type=Path)
        parser.add_argument(flag+'-sha256')
    args = parser.parse_args(argv)
    from config_migrations import validate_config_structure
    try:
        contract = parse_verifier(validate_config_structure(args.config.read_text()))
        from source_compliance import load_reference, SourceReviewRefusal
        try:
            plan = load_reference({'path': str(args.plan), 'sha256': args.plan_sha256}) if args.plan else None
            review = load_reference({'path': str(args.source_review), 'sha256': args.source_review_sha256}) if args.source_review else None
        except (ValueError, OSError) as error:
            raise VerifyRefusal(str(error).split(':', 1)[0]) from error
        result = run_command(contract, args.command, repository=args.repository, evidence_root=args.evidence_root,
                             head_sha=args.head, coordinate=args.coordinate, dispatch_plan=plan, source_review=review)
    except VerifyRefusal as error:
        print(json.dumps({'outcome': 'refused', 'reason': error.code}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


@dataclass(frozen=True)
class ReceiptSourceContext:
    """Parent's actual Git coordinates for an evidence-only temporary snapshot."""
    repository: Path
    revision: str
    spec_path: str
    index_entries: Mapping | None = None


def validate_live_receipt(reference: str, spec_file: Path, *, candidate_head: str | None = None,
                          source_context: ReceiptSourceContext | None = None) -> dict:
    """Additive normal LE gate. Receipt itself never chooses its accepted head.

    Parent completion binding pins the pre-evidence implementation revision;
    subsequent commits may add only this spec, its reports and cited retained
    evidence files. Any intervening implementation change makes proof stale.
    """
    _require(_relative(reference), 'verify_artifact_path_invalid')
    kit = spec_file.parent.parent
    snapshot_root = spec_file.parent.parent.parent.resolve()
    if source_context is None:
        root = Path(subprocess.check_output(['git', '-C', str(kit), 'rev-parse', '--show-toplevel'], text=True).strip())
        source_spec = str(spec_file.resolve().relative_to(root))
        revision = None
    else:
        _require(type(source_context) is ReceiptSourceContext and _relative(source_context.spec_path), 'verify_source_context_invalid')
        root = source_context.repository.resolve()
        source_spec = source_context.spec_path
        revision = source_context.revision
    from config_migrations import validate_config_structure
    contract = parse_verifier(validate_config_structure((kit / 'config.yaml').read_text()))
    _require(contract is not None, 'verify_disabled')
    candidates = []
    for prefix in (spec_file.parent, kit, root):
        target = prefix / reference
        if target.is_file():
            _require(target.resolve().is_relative_to(snapshot_root) and not target.is_symlink(), 'verify_artifact_path_invalid')
            candidates.append(target.resolve())
    _require(bool(candidates) and len(set(candidates)) == 1, 'verify_receipt_reference_ambiguous')
    target = candidates[0]
    receipt = load_receipt(target)
    _require(candidate_head is not None, 'verify_candidate_binding_missing')
    _require(type(candidate_head) is str and SHA.fullmatch(candidate_head), 'verify_expected_head_invalid')
    head = subprocess.check_output(['git', '-C', str(root), 'rev-parse', '--verify', candidate_head+'^{commit}'], text=True).strip()
    _require(head == candidate_head, 'verify_expected_head_invalid')
    diff_args = ['git', '-C', str(root), 'diff', '--name-only', head]
    if revision is not None:
        _require(type(revision) is str and SHA.fullmatch(revision), 'verify_source_context_invalid')
        diff_args.append(revision)
    if source_context is not None and source_context.index_entries is not None:
        # Compare the captured index's exact blob/mode map with the candidate;
        # never write a tree/index or inspect the caller's moving live index.
        raw = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-rz', head])
        before = {}
        for entry in raw.split(b'\0'):
            if entry:
                metadata, path = entry.split(b'\t', 1)
                mode, kind, digest = metadata.decode().split()
                before[path.decode()] = {'mode': mode, 'sha': digest}
        after = source_context.index_entries
        changed = [path for path in set(before) | set(after) if before.get(path) != after.get(path)]
    else:
        changed = subprocess.check_output([*diff_args, '--'], text=True).splitlines()
    allowed_files = {source_spec, str(target.relative_to(snapshot_root))}
    for relative in contract['sources'].values():
        source = _file(target.parent, relative)
        _require(source.resolve().is_relative_to(snapshot_root), 'verify_artifact_path_invalid')
        allowed_files.add(str(source.relative_to(snapshot_root)))
    reports = str(PurePosixPath(source_spec).parent.parent / 'reports') + '/'
    _require(all(path in allowed_files or path.startswith(reports) for path in changed), 'verify_stale_implementation')
    return validate_receipt(receipt, expected_head=head, coordinate='project-candidate',
                            contract=contract, evidence_root=target.parent)


if __name__ == '__main__':
    raise SystemExit(main())
