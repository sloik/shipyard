"""Parent-owned producer facts, without receipt or lifecycle authority.

Diagnostic observations retain their conservative semantics. Explicit qualified
capture additionally binds bytes, metadata, directory names, negative lookups
and traced descriptor origins. Unknown coverage keeps full package binding.
Only the existing native owner can authenticate a receipt for compatibility.
"""
from __future__ import annotations

import gzip
import ast
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys

KIND = 'parent-strace-observation-v1'
TRACE_SYSCALLS = '%file,%process,getdents64,fstat,read,readv,pread64,preadv,preadv2,write,writev,pwrite64,pwritev,pwritev2,mmap,fchmod,fchown,ftruncate,close,close_range,dup,dup2,dup3,fcntl,lseek,recvmsg,io_uring_setup,io_uring_register,io_uring_enter'
_LOADED_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_OPEN = re.compile(r'^\d+\s+(?:open|openat|openat2)\(.*\)\s+=\s+\d+<([^>]+)>\s*$')


def source_digest():
    path = Path(__file__)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('producer observation source is linked')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != _LOADED_SHA256:
        raise ValueError('producer observation source changed after import')
    return digest


def _file(path):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError('producer observation requires a regular file')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'sha256': digest, 'mode': format(stat.S_IMODE(metadata.st_mode), '04o')}


def _metadata(path):
    value = path.lstat()
    if not (stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode)):
        raise ValueError('unbound producer object type')
    return {key: getattr(value, key) for key in (
        'st_mode', 'st_size', 'st_dev', 'st_ino', 'st_uid', 'st_gid', 'st_nlink',
        'st_atime_ns', 'st_mtime_ns', 'st_ctime_ns', 'st_blocks', 'st_blksize', 'st_rdev')}


def _directory(path):
    entries = sorted((entry.name, stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode))
                     for entry in path.iterdir())
    # Enumerate before observing atime, so this parent observation does not
    # immediately invalidate itself on a filesystem using relatime.
    return {'metadata': _metadata(path), 'entries': [list(row) for row in entries]}


def metadata_snapshot(root):
    """Snapshot the validated managed namespace, never a caller's allowlist."""
    from nightshift_contracts.managed_payload import protocol_files
    root = Path(root).resolve()
    names = protocol_files()
    files, directories = {}, {'.'}
    for name in names:
        path = root / name
        if path.resolve() != path:
            raise ValueError('linked producer snapshot')
        files[name] = {**_file(path), 'metadata': _metadata(path)}
        if files[name]['metadata']['st_nlink'] != 1:
            raise ValueError('producer file has an unbound hardlink alias')
        directories.update(parent.relative_to(root).as_posix()
            for parent in path.parents if parent == root or root in parent.parents)
    return {'files': files, 'directories': {
        name: _directory(root / name) for name in sorted(directories)}}


def closed_namespace_snapshot(root):
    """Whole-input fallback only for a private, complete managed artifact."""
    from .domain_producer import observe
    root = Path(root).absolute()
    package = observe(root)
    metadata = root.stat()
    if (root != root.resolve() or package['origin'] != 'installed'
            or metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise ValueError('closed producer namespace required')
    names = {row['path'] for row in package['files']} | {package['metadata']['path']}
    parents = {'.'}
    for name in names:
        parents.update(parent.as_posix() for parent in Path(name).parents)
    for path in root.rglob('*'):
        name = path.relative_to(root).as_posix()
        if (path.is_symlink() or (path.is_dir() and name not in parents)
                or (not path.is_dir() and name not in names)):
            raise ValueError('unmapped closed producer input')
    result = metadata_snapshot(root)
    marker = package['metadata']['path']
    result['files'][marker] = {**_file(root / marker), 'metadata': _metadata(root / marker)}
    if result['files'][marker]['metadata']['st_nlink'] != 1:
        raise ValueError('linked producer marker')
    return result


def _unsupported(base, *, qualify_dependencies):
    if not qualify_dependencies:
        return base, []
    base = {**base, 'qualify_dependencies': True}
    try:
        snapshot = closed_namespace_snapshot(base['root'])
    except (OSError, ValueError, KeyError, TypeError):
        return base, []
    return {**base, 'status': 'prepared', 'capture_profile': 'closed-whole-namespace-v1',
            'whole_before': snapshot}, []


def _absence(root, name):
    parents = {}
    path = root
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or '..' in parts:
        raise ValueError('unsafe negative producer path')
    for index, part in enumerate(parts):
        parents[path.relative_to(root).as_posix()] = _metadata(path)
        path = path / part
        relative = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {'kind': 'absent', 'first_missing': relative, 'parents': parents}
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('negative lookup traverses a producer link')
        if not stat.S_ISDIR(info.st_mode) and index < len(parts) - 1:
            return {'kind': 'not-directory', 'ancestor': relative,
                    'file': {**_file(path), 'metadata': _metadata(path)}, 'parents': parents}
    raise ValueError('negative producer lookup is now present')


def dependency_facts(root, events, snapshot):
    """Project real path events onto exact metadata, bytes and directory facts."""
    root = Path(root).resolve()
    result = {'files': {}, 'directories': {}, 'absent': {}}
    for name in sorted(set(events['reads']) | set(events['metadata']) | set(events['directories'])):
        if name in snapshot['files']:
            result['files'][name] = snapshot['files'][name]
        elif name in snapshot['directories']:
            row = snapshot['directories'][name]
            result['directories'][name] = (row if name in events['directories']
                                          else {'metadata': row['metadata']})
        else:
            raise ValueError('unmapped producer observation')
    for name in events['absent']:
        fact = _absence(root, name)
        for parent, metadata in fact['parents'].items():
            if snapshot['directories'].get(parent, {}).get('metadata') != metadata:
                raise ValueError('negative lookup parent changed or is unmapped')
        if fact['kind'] == 'not-directory' and snapshot['files'].get(fact['ancestor']) != fact['file']:
            raise ValueError('negative lookup ancestor changed or is unmapped')
        result['absent'][name] = fact
    return result


def prepare(root, output, *, cwd=None, qualify_dependencies=False):
    """Inspect tooling before launch; unsupported hosts keep ordinary execution."""
    root, output = Path(root).resolve(), Path(output).resolve()
    base = {'kind': KIND, 'qualified_for_reuse': False, 'root': str(root),
            'status': 'unavailable', 'reason': 'linux_strace_required'}
    if qualify_dependencies:
        base['qualify_dependencies'] = True
    if platform.system() != 'Linux':
        return _unsupported(base, qualify_dependencies=qualify_dependencies)
    executable = shutil.which('strace')
    if not executable:
        return _unsupported(base, qualify_dependencies=qualify_dependencies)
    try:
        tool = Path(executable).resolve(strict=True)
        observed = _file(tool)
        version = subprocess.run([str(tool), '--version'], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            text=True).stdout.splitlines()[0]
        if version != 'strace -- version 6.8':
            return _unsupported({**base, 'reason': 'unqualified_strace_version'},
                                qualify_dependencies=qualify_dependencies)
        if output == root or output.is_relative_to(root):
            return {**base, 'reason': 'private_trace_output_required'}, []
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        trace = output / 'producer.trace'
        # Exclusive, private output. strace opens this exact caller-owned path.
        descriptor = os.open(trace, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        # Filenames and decoded descriptor paths remain complete at -s0.
        # Buffer payloads are not input identities and must not fill the disk.
        tracing = [str(tool), '-f', '-q', '-yy', '-s', '0', '-e', 'trace=' + TRACE_SYSCALLS]
        for name in ('capability.trace', 'capability.stdout.log', 'capability.stderr.log'):
            descriptor = os.open(output / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
        probe = subprocess.run([*tracing, '-o', str(output / 'capability.trace'), '--',
            sys.executable, '-B', '-c', 'pass'], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=10)
        (output / 'capability.stdout.log').write_bytes(probe.stdout)
        (output / 'capability.stderr.log').write_bytes(probe.stderr)
        if probe.returncode != 0:
            return _unsupported({**base, 'reason': 'native_trace_unavailable',
                    'capability_exit': probe.returncode}, qualify_dependencies=qualify_dependencies)
        context = {**base, 'status': 'prepared', 'reason': 'observation_only',
                   'qualify_dependencies': qualify_dependencies,
                   'initial_cwd': str(Path.cwd() if cwd is None else Path(cwd).resolve()),
                   'tool': {'path': str(tool), 'version': version, **observed},
                   'trace_path': str(trace)}
        if qualify_dependencies:
            context['metadata_before'] = metadata_snapshot(root)
            try:
                # Trace-independent fallback evidence: only an entirely
                # unchanged closed namespace can qualify an incomplete trace.
                context['whole_before'] = closed_namespace_snapshot(root)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return context, [*tracing, '-o', str(trace), '--']
    except (OSError, ValueError, subprocess.SubprocessError, IndexError) as error:
        return {**base, 'reason': 'trace_preparation_failed',
                'error_type': type(error).__name__}, []


def successful_opens(text, root):
    """Extract only decoded successful opens; do not infer a complete closure."""
    root = Path(root).resolve()
    paths = set()
    for line in text.splitlines():
        match = _OPEN.fullmatch(line)
        if not match:
            continue
        value = match[1]
        # Escaped, deleted or ambiguous descriptor paths are not normalized into
        # apparent facts. The retained raw trace remains available for analysis.
        if '\\' in value or value.endswith(' (deleted)'):
            continue
        path = Path(value)
        if path.is_absolute() and path.is_relative_to(root):
            relative = path.relative_to(root)
            if relative.parts and '..' not in relative.parts:
                paths.add(relative.as_posix())
    return sorted(paths)


def _arguments(value):
    """Split strace arguments without splitting quoted strings or structures."""
    result, start, stack, quoted, escaped = [], 0, [], False, False
    pairs = {')': '(', ']': '[', '}': '{', '>': '<'}
    for index, char in enumerate(value):
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '([{<':
            stack.append(char)
        elif char in ')]}>':
            if not stack or stack.pop() != pairs[char]:
                raise ValueError('unbalanced trace arguments')
        elif char == ',' and not stack:
            result.append(value[start:index].strip())
            start = index + 1
    if quoted or stack:
        raise ValueError('truncated trace arguments')
    return [*result, value[start:].strip()]


def path_accesses(text, root, *, initial_cwd, namespace_current=True):
    """Interpret complete path events, not a complete execution dependency set.

    The result is deliberately separate from reuse eligibility. Qualified
    capture additionally requires descriptor origins and stable metadata facts;
    the native owner and current-input comparison remain separate gates.
    Unknown syntax anywhere fails the path-coverage claim; no producer-prefix
    substring heuristic can make an unresolved event safe.
    """
    root = Path(root).absolute()
    cwd, pending, seen, ended, children, resolved_paths = {}, {}, set(), set(), set(), {}
    root_pid = None
    descriptors, unbound_descriptors = {}, set()
    facts = {key: set() for key in ('reads', 'metadata', 'directories', 'absent', 'writes')}
    faults = set()
    if not namespace_current:
        faults.add('namespace_not_observed')
    at_calls = {'openat', 'openat2', 'newfstatat', 'faccessat', 'faccessat2',
                'readlinkat', 'mkdirat', 'unlinkat', 'fchmodat', 'fchownat',
                'utimensat', 'execveat', 'statx'}
    plain_calls = {'open', 'stat', 'lstat', 'access', 'readlink', 'mkdir',
                   'rmdir', 'unlink', 'chmod', 'chown', 'lchown', 'truncate',
                   'chdir', 'execve', 'statfs'}
    mutations = {'mkdirat', 'unlinkat', 'fchmodat', 'fchownat', 'utimensat',
                 'mkdir', 'rmdir', 'unlink', 'chmod', 'chown', 'lchown', 'truncate',
                 'rename', 'renameat', 'renameat2', 'link', 'linkat', 'symlink', 'symlinkat'}
    process_calls = {'wait4', 'waitid', 'exit', 'exit_group', 'fork', 'vfork', 'clone', 'clone3'}

    def string(value):
        # Decode strace's byte escapes, including Python's real newline-named
        # startup probes. A truncated string never becomes a path prefix.
        if not re.fullmatch(r'"(?:[^"\\\x00-\x1f\x80-\uffff]|\\(?:[abtnvfr"\\]|[0-7]{1,3}|x[0-9a-fA-F]{2}))*"', value):
            raise ValueError('unresolved trace string')
        return os.fsdecode(ast.literal_eval('b' + value))

    def descriptor(value):
        match = re.fullmatch(r'(?:AT_FDCWD|\d+)<([^<>\\\x00-\x1f]+)(?:<(?:char|block) \d+:\d+>)?>(\(deleted\))?', value)
        if not match or not match[1].startswith('/') or match[1].endswith(' (deleted)'):
            raise ValueError('unresolved trace descriptor')
        selected = Path(match[1])
        if match[2] and selected.is_relative_to(root):
            faults.add('deleted_producer_descriptor')
        return selected

    def file_descriptor(value, *, failed):
        if re.fullmatch(r'\d+<(?:pipe:\[\d+\]|socket:\[\d+\]|anon_inode:[^>]+)>', value):
            return None
        if failed and re.fullmatch(r'-?\d+', value):
            return None
        return descriptor(value)

    def path(value, pid, base=None):
        name = string(value)
        selected = Path(name)
        if not selected.is_absolute():
            directory = descriptor(base) if base else cwd.get(pid)
            if directory is None:
                raise ValueError('unknown process working directory')
            selected = directory / name
        return Path(os.path.normpath(selected))

    def add(kind, selected):
        # Existing aliases to producer paths are unsafe unless the alias itself
        # is bound. Refuse instead of mistaking an outside spelling for safety.
        if namespace_current:
            if selected not in resolved_paths:
                resolved_paths[selected] = selected.resolve()
            resolved = resolved_paths[selected]
            if resolved.is_relative_to(root) and resolved != selected:
                faults.add('producer_alias')
        if selected.is_relative_to(root):
            facts[kind].add(selected.relative_to(root).as_posix())

    for raw in text.splitlines():
        prefix = re.fullmatch(r'(\d+)\s+(.*)', raw)
        if prefix is None:
            faults.add('unframed_trace_line')
            continue
        pid, body = int(prefix[1]), prefix[2]
        if not seen:
            root_pid = pid
            cwd[pid] = Path(initial_cwd).absolute()
        seen.add(pid)
        if pid in ended:
            faults.add('event_after_termination')
            continue
        if body.startswith('+++ exited with ') or body.startswith('+++ killed by '):
            ended.add(pid)
            continue
        if body.startswith('--- ') and body.endswith(' ---'):
            continue
        if body.endswith('<unfinished ...>'):
            if pid in pending:
                faults.add('overlapping_unfinished_call')
            pending[pid] = body[:-len('<unfinished ...>')]
            continue
        resumed = re.fullmatch(r'<\.\.\. (\w+) resumed>(.*)', body)
        if resumed:
            previous = pending.pop(pid, None)
            if previous is None or not previous.startswith(resumed[1] + '('):
                faults.add('unmatched_resumed_call')
                continue
            body = previous + resumed[2]
        call = re.fullmatch(r'(\w+)\((.*)\)\s+=\s+(.+)', body)
        if not call:
            faults.add('unknown_trace_syntax')
            continue
        name, arguments, returned = call.groups()
        try:
            args = _arguments(arguments)
            failed = returned.startswith('-1 ')
            absent = failed and re.match(r'-1 (?:ENOENT|ENOTDIR)\b', returned)
            if name in {'clone', 'clone3', 'fork', 'vfork'} and re.fullmatch(r'\d+', returned):
                children.add(int(returned))
                if 'CLONE_FS' in arguments:
                    faults.add('shared_cwd_namespace')
                if 'CLONE_FILES' in arguments:
                    faults.add('shared_descriptor_namespace')
                if pid in cwd:
                    cwd.setdefault(int(returned), cwd[pid])
                # A vfork child can execute before the parent's return line.
                # Never overwrite already observed child opens/closes or exec.
                if int(returned) not in seen:
                    descriptors[int(returned)] = dict(descriptors.get(pid, {}))
            if name in process_calls:
                continue
            table = descriptors.setdefault(pid, {})
            if name in {'execve', 'execveat'} and not failed:
                # Conservatively forget inherited descriptor origins at exec;
                # a later read needs a traced open in this image. This also
                # avoids retaining stale CLOEXEC descriptors under a reused fd.
                table.clear()
            if name in {'close', 'close_range', 'dup', 'dup2', 'dup3', 'fcntl', 'recvmsg'}:
                if not failed:
                    if name == 'close':
                        table.pop(int(args[0].split('<')[0]), None)
                    elif name == 'close_range':
                        table.clear()
                    elif name == 'recvmsg':
                        faults.add('external_descriptor_transfer')
                    elif name != 'fcntl' or 'F_DUPFD' in args[1]:
                        output_fd = int(returned.split('<')[0])
                        origin = table.get(int(args[0].split('<')[0]))
                        table.pop(output_fd, None)
                        if origin is not None:
                            table[output_fd] = origin
                continue
            if name.startswith('io_uring_'):
                faults.add('unsupported_async_file_access')
                continue
            if name in {'read', 'readv', 'pread64', 'preadv', 'preadv2',
                        'write', 'writev', 'pwrite64', 'pwritev', 'pwritev2',
                        'fstat', 'fchmod', 'fchown', 'ftruncate', 'mmap', 'lseek'}:
                if name == 'mmap' and args[4] == '-1' and 'MAP_ANONYMOUS' in arguments:
                    continue
                selected = file_descriptor(args[4] if name == 'mmap' else args[0], failed=failed)
                if selected is not None:
                    add('metadata', selected)
                    if name in {'fchmod', 'fchown', 'ftruncate',
                                'write', 'writev', 'pwrite64', 'pwritev', 'pwritev2'}:
                        add('writes', selected)
                    elif name not in {'fstat', 'lseek'}:
                        add('reads', selected)
                        fd = int((args[4] if name == 'mmap' else args[0]).split('<')[0])
                        if selected.is_relative_to(root) and table.get(fd) != selected:
                            unbound_descriptors.add((pid, fd))
                        if name == 'mmap' and 'MAP_SHARED' in arguments and 'PROT_WRITE' in arguments:
                            add('writes', selected)
                continue
            if name == 'getcwd':
                if not failed:
                    cwd[pid] = path(args[0], pid)
                continue
            if name == 'getdents64':
                selected = descriptor(args[0])
                add('directories', selected)
                if failed and selected.is_relative_to(root):
                    faults.add('failed_producer_directory_read')
                continue
            if name in {'renameat', 'renameat2', 'linkat'}:
                paths = [path(args[1], pid, args[0]), path(args[3], pid, args[2])]
            elif name in {'rename', 'link', 'symlink'}:
                paths = [path(args[0], pid), path(args[1], pid)]
            elif name == 'symlinkat':
                paths = [path(args[2], pid, args[1])]
            elif name in at_calls:
                paths = [path(args[1], pid, args[0])]
            elif name in plain_calls:
                paths = [path(args[0], pid)]
            else:
                raise ValueError('unknown path syscall')
            if name in mutations:
                for selected in paths:
                    add('writes', selected)
            for selected in paths:
                if absent:
                    add('absent', selected)
                elif failed:
                    # EINVAL is the expected readlink refusal for a non-link;
                    # the metadata of that path still influences the result.
                    if name not in {'readlink', 'readlinkat'} or not returned.startswith('-1 EINVAL '):
                        if selected.is_relative_to(root):
                            faults.add('unqualified_producer_error')
                    add('metadata', selected)
                else:
                    add('metadata', selected)
            if name in {'open', 'openat', 'openat2'} and not failed:
                target = descriptor(returned)
                table[int(returned.split('<')[0])] = target
                add('reads', target)
                if re.search(r'\bO_(?:WRONLY|RDWR|CREAT|TRUNC|APPEND)\b', arguments):
                    add('writes', target)
            if name == 'chdir' and not failed:
                cwd[pid] = paths[0]
        except (ValueError, KeyError, IndexError, OSError, RuntimeError):
            faults.add('unresolved_path_event:' + name)
    if pending:
        faults.add('unfinished_calls')
    if not seen:
        faults.add('empty_trace')
    elif seen != children | {root_pid}:
        faults.add('incomplete_process_tree')
    if seen != ended:
        faults.add('missing_process_termination')
    if facts['writes']:
        faults.add('producer_writes')
    return {'kind': 'producer-path-events-v1', 'path_coverage_complete': not faults,
            'descriptor_origins_complete': not unbound_descriptors,
            'qualified_for_reuse': False, 'faults': sorted(faults),
            **{key: sorted(value) for key, value in facts.items()}}


def _whole_namespace_fallback(result, whole_before, wrapper_exit):
    """Qualify an incomplete trace only by the strict closed-whole profile.

    The trace grants no narrower credit. Reuse then requires the entire
    original producer identity to be equal, exactly as when tracing is
    unavailable; any namespace change or failure leaves it unqualified.
    """
    if whole_before is None or wrapper_exit != 0:
        return
    try:
        current = closed_namespace_snapshot(result['root'])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if current != whole_before:
        return
    result.update(coverage='closed-whole-namespace-v1', whole_snapshot=current, metadata_stable=True,
                  qualified_for_reuse=True, reason='closed_whole_producer_facts_after_incomplete_trace')


def finish(context, *, wrapper_exit):
    """Retain the original trace losslessly without changing the native outcome."""
    if context['status'] != 'prepared':
        return context
    if context.get('capture_profile') == 'closed-whole-namespace-v1':
        result = {key: value for key, value in context.items() if key != 'whole_before'}
        result.update(status='captured', wrapper_exit=wrapper_exit,
                      coverage='closed-whole-namespace-v1', metadata_stable=False)
        try:
            current = closed_namespace_snapshot(context['root'])
            if wrapper_exit != 0 or current != context['whole_before']:
                raise ValueError('whole producer namespace changed during execution')
            result.update(whole_snapshot=current, metadata_stable=True,
                          qualified_for_reuse=True, reason='closed_whole_producer_facts')
        except (OSError, ValueError, KeyError, TypeError) as error:
            result.update(qualified_for_reuse=False, dependency_error_detail=str(error))
        return result
    whole_before = context.get('whole_before')
    result = {**{key: value for key, value in context.items() if key != 'whole_before'},
              'status': 'captured', 'wrapper_exit': wrapper_exit,
              'qualified_for_reuse': False,
              'coverage': 'successful_producer_opens_only',
              'reason': 'incomplete_dependency_semantics_not_reuse_authority'}
    try:
        tool = Path(context['tool']['path'])
        if _file(tool) != {k: context['tool'][k] for k in ('sha256', 'mode')}:
            raise ValueError('observation tool changed during execution')
        trace = Path(context['trace_path'])
        raw = trace.read_bytes()
        if trace.is_symlink() or not raw:
            raise ValueError('trace is missing or linked')
        result['trace_sha256'] = hashlib.sha256(raw).hexdigest()
        root = Path(context['root'])
        result['path_events'] = path_accesses(raw.decode('utf-8', 'strict'), root,
            initial_cwd=context['initial_cwd'])
        if context.get('qualify_dependencies') is True:
            result['descriptor_trace'] = 'reads-stat-mmap-writes-and-async-refusal-v1'
            result.pop('metadata_before', None)
            try:
                events = result['path_events']
                if (wrapper_exit != 0 or events['path_coverage_complete'] is not True
                        or events['descriptor_origins_complete'] is not True):
                    raise ValueError('incomplete producer path coverage')
                before = dependency_facts(root, events, context['metadata_before'])
                after = dependency_facts(root, events, metadata_snapshot(root))
                if before != after:
                    raise ValueError('producer facts changed during execution')
                result.update(dependency_facts=before, metadata_stable=True,
                    qualified_for_reuse=True, coverage='producer-files-metadata-directories-and-absence-v2',
                    reason='closed_producer_facts')
            except (OSError, ValueError, KeyError, TypeError) as error:
                result.update(metadata_stable=False, dependency_error=type(error).__name__,
                              dependency_error_detail=str(error))
                _whole_namespace_fallback(result, whole_before, wrapper_exit)
        files = []
        directories = []
        for relative in successful_opens(raw.decode('utf-8', 'strict'), root):
            path = root / relative
            if path.resolve() != path:
                raise ValueError('observed producer path is linked')
            if path.is_dir():
                directories.append(relative)
            else:
                files.append({'path': relative, **_file(path)})
        result['observed_files'] = files
        result['observed_directories'] = directories
        # Raw commands and observations stay private and losslessly retained.
        archive = trace.with_suffix('.trace.gz')
        with archive.open('xb') as stream:
            stream.write(gzip.compress(raw, mtime=0))
        if gzip.decompress(archive.read_bytes()) != raw:
            raise ValueError('trace archive differs')
        result['trace_path'] = str(archive)
        result['archive_sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        trace.unlink()
    except (OSError, ValueError, UnicodeError) as error:
        result.update(status='incomplete', qualified_for_reuse=False,
                      error_type=type(error).__name__)
    return result


def errors(value, *, root):
    if (type(value) is not dict or value.get('kind') != KIND
            or value.get('root') != str(Path(root).resolve())
            or value.get('status') not in {'unavailable', 'captured', 'incomplete'}):
        return ['producer observation is not an observational record']
    if value.get('qualified_for_reuse') is False:
        return []
    if value.get('coverage') == 'closed-whole-namespace-v1':
        if (value.get('qualified_for_reuse') is True and value.get('status') == 'captured'
                and value.get('qualify_dependencies') is True and value.get('metadata_stable') is True
                and type(value.get('wrapper_exit')) is int and value['wrapper_exit'] == 0
                and type(value.get('whole_snapshot')) is dict
                and set(value['whole_snapshot']) == {'files', 'directories'}
                and all(type(value['whole_snapshot'][key]) is dict and value['whole_snapshot'][key]
                        for key in ('files', 'directories'))):
            return []
        return ['producer observation has no closed whole-namespace facts']
    if (value.get('qualified_for_reuse') is not True
            or value.get('status') != 'captured'
            or value.get('qualify_dependencies') is not True
            or value.get('metadata_stable') is not True
            or value.get('descriptor_trace') != 'reads-stat-mmap-writes-and-async-refusal-v1'
            or type(value.get('path_events')) is not dict
            or value.get('path_events', {}).get('path_coverage_complete') is not True
            or value.get('path_events', {}).get('descriptor_origins_complete') is not True
            or value.get('path_events', {}).get('faults') != []
            or value.get('path_events', {}).get('writes') != []
            or type(value.get('dependency_facts')) is not dict
            or set(value['dependency_facts']) != {'files', 'directories', 'absent'}
            or not all(type(value.get(key)) is str and re.fullmatch('[0-9a-f]{64}', value[key])
                       for key in ('trace_sha256', 'archive_sha256'))):
        return ['producer observation has no qualified dependency facts']
    return []
