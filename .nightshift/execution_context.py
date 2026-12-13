"""Suite execution preparation and safe context observations.

No installation/spec/lifecycle admission and no passing-test authority. Callers
supply explicit roots, commands and environments; legacy preflight re-exports
this implementation. Keep the file at kit root to preserve root resolution.
"""
from __future__ import annotations

import hashlib
import json
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from nightshift_verification.domain_resolution import resolve_executable as _suite_executable
try:
    import worktree_paths
except ImportError:  # Compatibility with intentionally incomplete installations.
    worktree_paths = None

def load_commands(config_path: Path) -> dict[str, Any]:
    """Extract the commands block from a possibly multi-document config.yaml."""
    cfg: dict[str, Any] = {}
    if not config_path.is_file():
        return {}
    try:
        for doc in yaml.safe_load_all(config_path.read_text(encoding="utf-8")):
            if isinstance(doc, dict):
                cfg.update(doc)
    except yaml.YAMLError:
        return {}
    commands = cfg.get("commands", {})
    return commands if isinstance(commands, dict) else {}


_GIT_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40,64}")


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


_SPEC_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


_INVOCATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


_ADMISSION_VALUES = frozenset({"allow", "deny", "indeterminate"})


PROJECTION_SCHEMA_VERSION = "1.0.0"


def _pattern_or_none(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _count_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def sanitized_preflight_projection(result: Any, *, result_sha256: str) -> dict[str, Any]:
    """Project a retained preflight result onto an allowlist of parsed fields (SPEC-390-002 R1).

    The retained result holds local paths, command lines and test output, so it
    never crosses a verifier boundary. This projection is built field by field:
    every value is re-validated against a closed shape (a digest, an enum, a
    boolean, a count, an identifier) and replaced by ``None`` when it is not one.
    A field therefore cannot smuggle free text or a host path through, and a
    value the result did not carry is reported as unset rather than invented.

    ``result_sha256`` is the digest of the retained bytes the caller parsed.
    ``repository_head`` is the raw commit the run executed against; it is for the
    parent to turn into a protocol digest and must not reach a verifier as-is.
    """
    if not isinstance(result, dict):
        raise ValueError("preflight result is not a mapping")
    if not isinstance(result_sha256, str) or not _SHA256_RE.fullmatch(result_sha256):
        raise ValueError("result digest must be a lowercase SHA-256")
    checks = result.get("checks") if isinstance(result.get("checks"), dict) else {}
    admission = checks.get("install_admission")
    admission = admission if isinstance(admission, dict) else {}
    git = checks.get("git") if isinstance(checks.get("git"), dict) else {}
    commands = checks.get("commands") if isinstance(checks.get("commands"), dict) else {}
    test = commands.get("test") if isinstance(commands.get("test"), dict) else {}
    coverage = admission.get("coverage")
    coverage_projection = (
        {
            key: _count_or_none(coverage.get(key))
            for key in ("applicable", "checked", "passed", "failed")
        }
        if isinstance(coverage, dict)
        else None
    )
    failures = result.get("blocking_failures")
    return {
        "schema_version": PROJECTION_SCHEMA_VERSION,
        "result_sha256": result_sha256,
        "spec_id": _pattern_or_none(result.get("spec_id"), _SPEC_ID_RE),
        "timestamp": _pattern_or_none(result.get("timestamp"), _TIMESTAMP_RE),
        "ok": _bool_or_none(result.get("ok")),
        "blocking_failure_count": len(failures) if isinstance(failures, list) else None,
        "git_clean": _bool_or_none(git.get("clean")),
        "install_admission": {
            "ok": _bool_or_none(admission.get("ok")),
            "admission": admission.get("admission")
            if admission.get("admission") in _ADMISSION_VALUES else None,
            "invocation_id": _pattern_or_none(
                admission.get("integrity_run_id"), _INVOCATION_ID_RE
            ),
            "artifact_sha256": _pattern_or_none(admission.get("artifact_sha256"), _SHA256_RE),
            "integrity_receipt_sha256": _pattern_or_none(
                admission.get("integrity_receipt_sha256"), _SHA256_RE
            ),
            "coverage": coverage_projection,
        },
        "declared_test": {
            "configured": bool(test) and test.get("cmd") is not None and test.get("skipped") is False,
            "exit": _count_or_none(test.get("exit")),
            "skipped": _bool_or_none(test.get("skipped")),
        },
        "repository_head": _pattern_or_none(result.get("repository_head"), _GIT_OBJECT_ID_RE),
    }


class KitRootError(RuntimeError):
    """Raised when no supported Nightshift kit-root layout resolves (R3)."""


def resolve_kit_root(repo: Path, *, own_dir: Path | None = None) -> Path:
    """Resolve this repository's Nightshift kit root layout (R1-R3).

    Prefers the canonical in-repo kit root (``own_dir`` — this script's own
    directory when it is literally named ``canonical`` and shaped like a kit)
    and falls back to an ordinary installed project's ``.nightshift/``
    directory. Fails closed — raises ``KitRootError`` — when neither layout
    resolves, when both resolve to distinct locations (ambiguous), or when a
    candidate belongs to a different Git project than ``repo``.

    Reuses ``worktree_paths.git_common_dir``, the existing Git-project
    ownership helper, rather than adding an independent path heuristic.
    """
    repo = repo.resolve()
    own = (own_dir if own_dir is not None else Path(__file__).resolve().parent).resolve()
    if worktree_paths is None:
        raise KitRootError("worktree_paths.py is unavailable; kit-root ownership cannot be verified")
    try:
        repo_common = worktree_paths.git_common_dir(repo)
    except worktree_paths.WorktreePathError as exc:
        raise KitRootError(f"repo is not a Git repository: {exc}") from exc

    def _shaped(path: Path) -> bool:
        return path.is_dir() and (path / "config.yaml").is_file()

    def _owned(path: Path) -> bool:
        try:
            return worktree_paths.git_common_dir(path) == repo_common
        except worktree_paths.WorktreePathError:
            return False

    layouts: dict[str, Path | None] = {
        "installed": repo / ".nightshift",
        "canonical": own if own.name == "canonical" else None,
    }
    valid: dict[str, Path] = {}
    foreign: dict[str, Path] = {}
    for name, candidate in layouts.items():
        if candidate is None or not _shaped(candidate):
            continue
        if _owned(candidate):
            valid[name] = candidate
        else:
            foreign[name] = candidate

    resolved = {path.resolve() for path in valid.values()}
    if len(resolved) > 1:
        detail = ", ".join(f"{name}={path}" for name, path in sorted(valid.items()))
        raise KitRootError(f"ambiguous Nightshift kit root for {repo}: {detail}")
    if resolved:
        return resolved.pop()
    if foreign:
        detail = ", ".join(f"{name}={path}" for name, path in sorted(foreign.items()))
        raise KitRootError(
            f"Nightshift kit root candidate(s) belong to a different Git project than {repo}: {detail}"
        )
    raise KitRootError(
        f"no supported Nightshift kit root found for {repo} "
        "(expected .nightshift/ or a canonical/ kit directory)"
    )


def validate_subject_kit_root(repo: Path, *, kit_root: Path) -> Path:
    """Validate an explicit parent choice without changing legacy discovery.

    Both supported layouts may coexist in the kit repository. An explicit
    choice must still be exactly one project-owned layout with regular config;
    an arbitrary same-repository directory cannot become an execution kit.
    """
    repo, candidate = Path(repo).resolve(), Path(kit_root).absolute()
    if (candidate != candidate.resolve()
            or candidate not in (repo / 'canonical', repo / '.nightshift')
            or not candidate.is_dir() or worktree_paths is None):
        raise KitRootError('explicit subject kit layout is invalid')
    config = candidate / 'config.yaml'
    if not config.exists() or not stat.S_ISREG(config.lstat().st_mode):
        raise KitRootError('explicit subject kit configuration is not regular')
    try:
        if worktree_paths.git_common_dir(candidate) != worktree_paths.git_common_dir(repo):
            raise KitRootError('explicit subject kit belongs to a different Git project')
    except worktree_paths.WorktreePathError as error:
        raise KitRootError('explicit subject kit ownership is unavailable') from error
    return candidate


_SUITE_ENVIRONMENT_PROBE = r'''
import importlib, importlib.metadata, json, os, pathlib, tempfile, sys, hashlib
request = json.loads(sys.stdin.read())
failures, modules = [], {}
for name in request['imports']:
    try:
        module = importlib.import_module(name)
        origin = getattr(module, '__file__', None)
        try:
            version = importlib.metadata.version({'yaml': 'PyYAML', 'xdist': 'pytest-xdist'}.get(name, name))
        except importlib.metadata.PackageNotFoundError:
            version = getattr(module, '__version__', None)
        modules[name] = {'origin': origin, 'version': version,
                         'sha256': hashlib.sha256(pathlib.Path(origin).read_bytes()).hexdigest() if origin and pathlib.Path(origin).is_file() else None}
    except Exception:
        failures.append('dependency_import:' + name)
for raw in request['caches']:
    path = pathlib.Path(raw)
    try:
        if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            raise OSError()
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError:
        failures.append('cache_access')
try:
    with tempfile.TemporaryFile(dir=request['output']) as probe:
        probe.write(b'setup-capability'); probe.flush(); os.fsync(probe.fileno())
except OSError:
    failures.append('output_access')
result={'failures': failures, 'modules': modules, 'executable': sys.executable,
        'prefix': sys.prefix, 'version': sys.version}
if request.get('runtime_descriptor'):
    files=[]
    for distribution in importlib.metadata.distributions():
        for name in ('METADATA','RECORD','direct_url.json'):
            path=pathlib.Path(distribution._path)/name
            if path.is_file(): files.append({'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
    result['dependencies']=sorted(files,key=lambda x:x['path'])
    result['site_paths']=sys.path
print(json.dumps(result))
sys.exit(1 if failures else 0)
'''


_SUITE_NATIVE_ENVIRONMENT_PROBE = r'''
output=$1
probe=$2
shift 2
failures=''
for cache do
    if ! test -d "$cache" || ! test -r "$cache" || ! test -w "$cache" || ! test -x "$cache"; then
        failures='"cache_access",'
    fi
done
if ! (umask 077; set -C; printf setup-capability > "$output/$probe") 2>/dev/null; then
    failures="$failures\"output_access\","
elif ! /bin/rm -- "$output/$probe"; then
    failures="$failures\"output_access\","
fi
case "$failures" in
    '') printf '{"failures":[],"runtime_kind":"native"}\n' ;;
    *) printf '{"failures":[%s],"runtime_kind":"native"}\n' "${failures%,}"; exit 1 ;;
esac
'''




def _suite_native_runtime(executable: str, selected: list[str], root: Path, env: dict[str, str]):
    """Inspect identities only; never execute a declared suite or script."""
    import os
    import shlex
    import stat
    scripts, interpreters, failures = [], [], []

    def bind_script(path):
        candidate = Path(os.path.abspath(root / path))
        try:
            if not candidate.is_file() or not os.access(candidate, os.R_OK):
                raise OSError()
            content = candidate.read_bytes()
            scripts.append({'path_sha256': hashlib.sha256(str(candidate).encode()).hexdigest(),
                            'sha256': hashlib.sha256(content).hexdigest(),
                            'mode': stat.S_IMODE(candidate.stat().st_mode)})
            return content
        except OSError:
            failures.append('script_unavailable')
            return b''

    runtime = executable
    try:
        with Path(executable).open('rb') as handle:
            header = handle.read(4096)
    except OSError:
        return None, 'native', scripts, interpreters, ['runtime_unavailable']
    if header.startswith(b'#!'):
        bind_script(executable)
        try:
            # Kernels do not apply shell quoting to the interpreter or split its one argument.
            words = header.split(b'\n', 1)[0][2:].decode().strip().split(None, 1)
        except UnicodeError:
            words = []
        interpreter = _suite_executable(words[0], root, env) if words else None
        if interpreter and Path(words[0]).name == 'env':
            interpreters.append({'path_sha256': hashlib.sha256(interpreter.encode()).hexdigest(),
                                 'sha256': hashlib.sha256(Path(interpreter).read_bytes()).hexdigest()})
            argument = words[1] if len(words) == 2 else ''
            try:
                words = shlex.split(argument[2:].lstrip()) if argument.startswith('-S') else [argument] if argument else []
            except ValueError:
                words = []
            interpreter = _suite_executable(words[0], root, env) if words and not words[0].startswith('-') else None
        runtime = interpreter
        if runtime is None:
            failures.append('runtime_unavailable')
    elif not header.startswith((b'\x7fELF', b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe',
                                b'\xfe\xed\xfa\xcf', b'\xfe\xed\xfa\xce',
                                b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca',
                                b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca')):
        failures.append('runtime_unresolved')
        runtime = None
    if Path(selected[0]).name in ('sh', 'bash'):
        operands = selected[1:]
        while operands and operands[0].startswith('-'):
            flag = operands.pop(0)
            if flag == '--': break
            if flag not in ('--noprofile', '--norc') and not (flag.startswith('-') and
                    len(flag) > 1 and set(flag[1:]) <= set('euxvfn')):
                failures.append('runtime_unresolved')
                break
        if operands and not failures:
            bind_script(operands[0])
    kind = 'python' if runtime and Path(runtime).name.startswith('python') else 'native'
    return runtime, kind, scripts, interpreters, failures


def suite_environment_public(result: dict) -> dict:
    """Only reason codes and digests cross the verifier boundary; native records stay private."""
    return {key: result[key] for key in ('schema_version', 'status', 'launch_allowed', 'is_suite_sample',
                                         'reason_codes', 'binding_sha256', 'proof_sha256', 'reused_refusal')}


def _simple_suite_command(command: list[str]) -> list[str] | None:
    """Unwrap one literal shell argv without accepting shell expressions."""
    import shlex
    if len(command) == 3 and Path(command[0]).name in ('sh', 'bash') and command[1] == '-c':
        expression = command[2]
        try:
            lexer = shlex.shlex(expression, posix=True, punctuation_chars=';&|<>()')
            lexer.whitespace_split = True
            lexer.commenters = ''
            tokens = list(lexer)
            selected = shlex.split(expression)
        except ValueError:
            return None
        if (not selected or any(token and set(token) <= set(';&|<>()') for token in tokens)
                or any(character in expression for character in ('$', '`', '\n'))):
            return None
        return selected
    return list(command)


def _uv_dependency_command(command: list[str]) -> tuple[list[str], list[str]] | None:
    """Recognize an explicit dependency tuple, never general UV or shell syntax."""
    command = _simple_suite_command(command)
    if not command or len(command) < 5 or Path(command[0]).name != 'uv' or command[1] != 'run':
        return None
    index, imports = 2, []
    names = {'pyyaml': 'yaml', 'pytest-xdist': 'xdist'}
    while index < len(command):
        if command[index] in ('--no-project', '--offline', '--frozen'):
            index += 1
            continue
        if command[index] == '--python':
            if index + 1 >= len(command) or not command[index + 1] or command[index + 1].startswith('-'):
                return None
            index += 2
            continue
        if command[index] != '--with' or index + 1 >= len(command):
            break
        requirement = command[index + 1]
        match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[[A-Za-z0-9_,.-]+\])?(?:[=<>!~]{1,2}[A-Za-z0-9.*+!_-]+(?:,[=<>!~]{1,2}[A-Za-z0-9.*+!_-]+)*)?', requirement)
        if not match:
            return None
        name = match[1].lower().replace('_', '-')
        imports.append(names.get(name, name.replace('-', '_')))
        index += 2
    if not imports or index >= len(command) or command[index] not in ('python', 'python3'):
        return None
    return command[:index + 1], sorted(set(imports))


def _suite_resolution_identity(command, root, revision, config, env):
    """Hash only resolution inputs; observer paths/options do not select UV dependencies."""
    selected = _simple_suite_command(command)
    launcher = _suite_executable(selected[0], root, env) if selected else None
    from nightshift_verification import domain_resolution
    resolution = domain_resolution.resolution_inputs(root, env)
    material = {k: v for k, v in env.items() if k.startswith('UV_') or k in ('PATH', 'HOME', 'VIRTUAL_ENV', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME')}
    return {'command_sha256': hashlib.sha256(json.dumps(command).encode()).hexdigest(),
            'arm_root_sha256': hashlib.sha256(str(root).encode()).hexdigest(), 'arm_revision': revision,
            'config_identity': config, 'environment_sha256': hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest(),
            'project_resolution_supported': resolution['project_resolution_supported'],
            'project_inputs': resolution['project_inputs'], 'resolution_cache': resolution['cache'], 'launcher_sha256': hashlib.sha256(Path(launcher).read_bytes()).hexdigest() if launcher else None,
            'shell_launcher_sha256': hashlib.sha256(Path(_suite_executable(command[0], root, env)).read_bytes()).hexdigest() if selected and selected != command and _suite_executable(command[0], root, env) else None,
            'resolution_producer_sha256': hashlib.sha256(Path(domain_resolution.__file__).read_bytes()).hexdigest(),
            'producer_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


_SUITE_RESOLUTION_PROBE = r'''
import importlib,importlib.metadata,json,sys,pathlib,hashlib
request=json.loads(sys.stdin.read())
modules={}
for name in request['imports']:
    module=importlib.import_module(name)
    origin=getattr(module,'__file__',None)
    distribution={'yaml':'PyYAML','xdist':'pytest-xdist'}.get(name,name)
    modules[name]={'origin':origin,'version':importlib.metadata.version(distribution),
                   'sha256':hashlib.sha256(pathlib.Path(origin).read_bytes()).hexdigest() if origin else None}
files=[]
for distribution in importlib.metadata.distributions():
    directory=pathlib.Path(distribution._path)
    for name in ('METADATA','RECORD','direct_url.json'):
        path=directory/name
        if path.is_file(): files.append({'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
prefix=pathlib.Path(sys.prefix)
# The replay probe uses the resolved base executable. Keep the real venv site
# paths too; dropping them loses precisely the dependencies UV resolved.
paths=sys.path
print(json.dumps({'runtime':str(pathlib.Path(sys.executable).resolve()),'prefix':sys.base_prefix,
                  'version':sys.version, 'uv_prefix_sha256':hashlib.sha256(sys.prefix.encode()).hexdigest(),
                  'site_paths':paths,'modules':modules,'dependencies':sorted(files,key=lambda x:x['path'])}))
'''


def _suite_resolution_anchor(identity: dict, *, value: dict | None = None) -> dict:
    """Parent-only authority outside candidate/Git metadata; payloads cannot choose it."""
    import os, pwd, tempfile
    directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.cache/nightshift-parent-suite-runtime'
    if directory.is_symlink():
        raise ValueError('parent resolution anchor symlink')
    if value is not None:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = directory.stat()
    if not directory.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('parent resolution anchor ownership unavailable')
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = directory / (key + '.json')
    if value is not None:
        record = {'schema_version': 1, 'context_sha256': key, **value}
        with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as temporary:
            json.dump(record, temporary, sort_keys=True); temporary.flush(); os.fsync(temporary.fileno())
            name = temporary.name
        os.replace(name, path)
        return record
    if path.is_symlink():
        raise ValueError('parent resolution anchor file symlink')
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('parent resolution anchor file ownership unavailable')
    record = json.loads(path.read_text())
    if record.get('context_sha256') != key:
        raise ValueError('parent resolution anchor context changed')
    return record


def _check_suite_resolution_anchor(identity: dict, resolution: dict) -> None:
    anchor = _suite_resolution_anchor(identity)
    digest = hashlib.sha256(json.dumps(resolution, sort_keys=True).encode()).hexdigest()
    if anchor.get('status') != 'resolved' or anchor.get('receipt_sha256') != digest:
        raise ValueError('parent UV resolution authority changed')


_SUITE_MATERIALIZER_CONTROLLER = r'''
import os,sys,json,subprocess,threading,queue,select,signal,time
request=json.loads(sys.stdin.read())
parent=int(sys.argv[1])
process=subprocess.Popen(request['argv'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
print(json.dumps({'uv_process_group_id':process.pid}),flush=True)
results=queue.Queue()
def communicate():
    try: results.put(process.communicate(request['input']))
    except BaseException: results.put(('', 'controller communication failed'))
thread=threading.Thread(target=communicate,daemon=True);thread.start()
deadline=time.monotonic()+request['timeout_s'];timed_out=False;parent_lost=False
while thread.is_alive():
    if time.monotonic()>=deadline:timed_out=True;break
    ready,_,_=select.select([parent],[],[],0.02)
    if ready and not os.read(parent,1):parent_lost=True;break
# Own the positively created UV group through terminal cleanup, including residual children.
try:os.killpg(process.pid,signal.SIGKILL)
except ProcessLookupError:pass
thread.join(timeout=2)
if thread.is_alive():
    process.kill();process.wait();stdout,stderr='','controller cleanup unavailable'
else:stdout,stderr=results.get()
print(json.dumps({'stdout':stdout,'stderr':stderr,'exit_code':process.returncode,'timed_out':timed_out,'parent_lost':parent_lost}),flush=True)
'''


def materialize_suite_environment(command: list[str], *, arm_root: Path, arm_revision: str,
                                  config_identity: str, output_root: Path, timeout_s: float,
                                  environment: dict[str, str] | None = None) -> dict:
    """Explicit parent operation: materialize UV dependencies, never execute the suite."""
    import os, signal, math, time
    env = dict(os.environ if environment is None else environment)
    root = Path(arm_root).resolve()
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError('materialization requires a positive bounded timeout')
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', arm_revision):
        raise ValueError('materialization requires a committed arm revision')
    recognized = _uv_dependency_command(command)
    if recognized is None:
        raise ValueError('unsupported explicit UV dependency command')
    identity = _suite_resolution_identity(command, root, arm_revision, config_identity, env)
    result = {'schema_version': 1, 'status': 'unavailable', 'identity': identity, 'is_suite_sample': False,
              'reason_codes': [], 'native': {'launched': False, 'timed_out': False, 'exit_code': None}}
    _suite_resolution_anchor(identity, value={'status': 'pending', 'receipt_sha256': None})
    started = time.monotonic()
    try:
        if not identity['project_resolution_supported']:
            raise ValueError('uv_project_resolution_unavailable')
        from nightshift_verification.domain_resolution import uv_cache
        cache = uv_cache(env)
        import stat
        for path in (cache, Path(output_root)):
            mode = path.stat().st_mode
            if not path.is_dir() or not all(mode & bit for bit in (0o444, 0o222, 0o111)) or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                raise ValueError('uv_cache_or_output_access')
            with os.scandir(path) as entries:
                next(entries, None)
        import tempfile
        with tempfile.TemporaryFile(dir=output_root) as probe:
            probe.write(b'parent-setup'); probe.flush(); os.fsync(probe.fileno())
        # The declared test suffix is deliberately absent from this argv.
        argv = [*recognized[0], '-I', '-B', '-c', _SUITE_RESOLUTION_PROBE]
        read_fd, alive_fd = os.pipe()
        try:
            controller = [str(Path(sys.executable).resolve()), '-I', '-B', '-c', _SUITE_MATERIALIZER_CONTROLLER, str(read_fd)]
            process = subprocess.Popen(controller, cwd=root, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, pass_fds=(read_fd,))
            os.close(read_fd); read_fd = None
            result['native']['launched'] = True
            request = json.dumps({'argv': argv, 'input': json.dumps({'imports': recognized[1]}), 'timeout_s': timeout_s})
            try:
                transport, controller_stderr = process.communicate(request, timeout=timeout_s + 3)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as interruption:
                result['native']['cancelled'] = isinstance(interruption, KeyboardInterrupt)
                os.close(alive_fd); alive_fd = None
                try:
                    transport, controller_stderr = process.communicate(timeout=3)
                except subprocess.TimeoutExpired as failure:
                    partial = failure.stdout or ''
                    if isinstance(partial, bytes): partial = partial.decode()
                    try:
                        owned = json.loads(partial.splitlines()[0])['uv_process_group_id']
                        os.killpg(owned, signal.SIGKILL)
                    except (ValueError, KeyError, IndexError, ProcessLookupError): pass
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()
                    raise ValueError('materializer controller cleanup unavailable')
            rows = transport.splitlines()
            if len(rows) != 2:
                raise ValueError('materializer controller terminal unavailable')
            terminal = json.loads(rows[-1])
            stdout, stderr = terminal['stdout'], terminal['stderr']
            result['native']['timed_out'] = terminal['timed_out']
            result['native']['uv_process_group_id'] = json.loads(rows[0])['uv_process_group_id']
            native_code = terminal['exit_code']
        finally:
            if read_fd is not None: os.close(read_fd)
            if alive_fd is not None: os.close(alive_fd)
        result['native'].update(exit_code=native_code, stdout_sha256=hashlib.sha256(stdout.encode()).hexdigest(),
                                stderr_sha256=hashlib.sha256(stderr.encode()).hexdigest())
        if native_code or result['native']['timed_out'] or result['native'].get('cancelled'):
            raise ValueError('uv_materialization_failed')
        observed = json.loads(stdout)
        runtime = Path(observed['runtime'])
        if not runtime.is_file() or not observed['dependencies']:
            raise ValueError('uv_resolution_incomplete')
        for entry in observed['dependencies']:
            if not Path(entry['path']).is_file():
                raise ValueError('uv_dependency_runtime_not_retained')
        for module in observed['modules'].values():
            if module['origin'] and not Path(module['origin']).is_file():
                raise ValueError('uv_dependency_runtime_not_retained')
        result.update(observed)
        result['descriptor_sha256'] = hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()
        result['runtime_sha256'] = hashlib.sha256(runtime.read_bytes()).hexdigest()
        if _suite_resolution_identity(command, root, arm_revision, config_identity, env) != identity:
            raise ValueError('uv_resolution_inputs_changed')
        result['status'] = 'resolved'
    except (OSError, ValueError, KeyError, TypeError) as error:
        result['reason_codes'] = ['uv_materialization_unavailable']
    result['native']['duration_s'] = round(time.monotonic() - started, 6)
    result['proof_sha256'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    _suite_resolution_anchor(identity, value={'status': result['status'], 'receipt_sha256': hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()})
    return result


def _resolved_suite_runtime(resolution, command, root, revision, config, env):
    if not isinstance(resolution, dict):
        raise ValueError('missing parent UV resolution')
    _check_suite_resolution_anchor(_suite_resolution_identity(command, root, revision, config, env), resolution)
    value = dict(resolution); proof = value.pop('proof_sha256', None)
    if proof != hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest():
        raise ValueError('UV resolution proof changed')
    if (value.get('status') != 'resolved' or value.get('is_suite_sample') is not False
            or value.get('native', {}).get('exit_code') != 0 or value['native'].get('timed_out')
            or not value.get('identity', {}).get('project_resolution_supported')
            or value.get('identity') != _suite_resolution_identity(command, root, revision, config, env)):
        raise ValueError('UV resolution identity changed')
    descriptor = {key: value[key] for key in ('runtime', 'prefix', 'version', 'uv_prefix_sha256', 'site_paths', 'modules', 'dependencies')}
    if hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode()).hexdigest() != value.get('descriptor_sha256'):
        raise ValueError('UV native descriptor changed')
    runtime = Path(value['runtime'])
    if hashlib.sha256(runtime.read_bytes()).hexdigest() != value['runtime_sha256']:
        raise ValueError('UV resolved interpreter changed')
    if not value.get('dependencies'):
        raise ValueError('UV resolved dependencies unavailable')
    for entry in value['dependencies']:
        if hashlib.sha256(Path(entry['path']).read_bytes()).hexdigest() != entry['sha256']:
            raise ValueError('UV resolved dependency changed')
    return str(runtime), value['prefix']


def suite_environment_preflight(command: list[str], *, arm_root: Path, arm_revision: str,
                                config_identity: str, output_root: Path, timeout_s: float,
                                environment: dict[str, str] | None = None,
                                required_imports: list[str] | None = None,
                                cache_paths: list[Path] | None = None, previous: dict | None = None,
                                runtime_resolution: dict | None = None) -> dict:
    """Bounded setup only, under the actual launch identity; never run the suite or uv sync."""
    import os
    import shutil
    import shlex
    import stat
    import math
    env = dict(os.environ if environment is None else environment)
    if not command or any(not isinstance(item, str) or not item for item in command):
        raise ValueError('setup requires an exact non-empty argv')
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError('setup uses the existing positive configured helper timeout')
    arm_root, output_root = Path(arm_root).resolve(), Path(output_root).resolve()
    selected = list(command)
    launcher = _suite_executable(selected[0], arm_root, env)
    reasons = []
    if os.name != 'posix':
        reasons.append('platform_capability_unavailable')
    if not isinstance(arm_revision, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', arm_revision):
        reasons.append('arm_revision_unavailable')
    if launcher is None:
        reasons.append('executable_unavailable')
    # A simple shell wrapper preserves its actual child argv; shell expressions are unavailable.
    if Path(selected[0]).name in ('sh', 'bash') and len(selected) == 3 and selected[1] == '-c':
        selected = _simple_suite_command(command)
        if selected is None:
            selected = []
            reasons.append('runtime_unresolved')
    executable = _suite_executable(selected[0], arm_root, env) if selected else None
    if selected and executable is None:
        reasons.append('executable_unavailable')
    caches = [Path(path).resolve() for path in (cache_paths or [])]
    runtime = executable
    runtime_kind, scripts, interpreters = 'python', [], []
    resolved_prefix = None
    imports = list(required_imports or [])
    if selected and Path(selected[0]).name == 'uv':
        # --with can build an ephemeral environment. A read-only setup check must not invoke it.
        if env.get('UV_CACHE_DIR'):
            caches.append(Path(env['UV_CACHE_DIR']).resolve())
        uv_flags = selected[2:]
        supported_flags = {'--active', '--no-sync', '--offline', '--no-project'}
        unknown_flags = any(item.startswith('-') and item not in supported_flags for item in uv_flags[:next((i for i,v in enumerate(uv_flags) if not v.startswith('-')), len(uv_flags))])
        if runtime_resolution is not None and _uv_dependency_command(selected) is not None:
            try:
                runtime, resolved_prefix = _resolved_suite_runtime(runtime_resolution, command, arm_root, arm_revision, config_identity, env)
                imports = imports or _uv_dependency_command(selected)[1]
            except (OSError, ValueError, KeyError, TypeError):
                runtime = None
                reasons.append('uv_runtime_resolution_changed')
        elif (len(selected) < 2 or selected[1] != 'run' or unknown_flags or '--no-sync' not in selected or '--with' in selected or '--with-requirements' in selected
                or not env.get('VIRTUAL_ENV') or '--active' not in selected):
            reasons.append('uv_runtime_unresolved')
            runtime = None
        else:
            runtime_path = Path(env['VIRTUAL_ENV']) / 'bin/python'
            runtime = str(runtime_path) if runtime_path.is_file() else None
            if not runtime:
                reasons.append('runtime_unavailable')
        imports = imports or ['fastapi', 'httpx', 'playwright', 'pytest', 'uvicorn', 'xdist', 'yaml']
    elif runtime and not Path(runtime).name.startswith('python'):
        try:
            runtime, runtime_kind, scripts, interpreters, runtime_failures = _suite_native_runtime(executable, selected, arm_root, env)
            reasons.extend(runtime_failures)
        except OSError:
            runtime, runtime_kind = None, 'native'
            reasons.append('runtime_unavailable')
    if selected and (Path(selected[0]).name == 'pytest' or any(selected[index:index + 2] == ['-m', 'pytest'] for index in range(len(selected)))):
        imports = sorted(set(imports + ['pytest'] + (['xdist'] if any(item == '-n' or item.startswith('-n') and item[2:] in {'auto', 'logical', '2', '3', '4'} for item in selected) else [])))
    if runtime_kind == 'native':
        imports = []
    if runtime and not os.access(runtime, os.X_OK):
        reasons.append('runtime_unavailable')
    if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) for name in imports):
        raise ValueError('setup imports must be explicit top-level runtime modules')
    def path_identity(path):
        try:
            info = Path(path).stat()
            return {'path_sha256': hashlib.sha256(str(path).encode()).hexdigest(), 'mode': stat.S_IMODE(info.st_mode),
                    'uid': info.st_uid, 'gid': info.st_gid, 'device': info.st_dev, 'inode': info.st_ino,
                    'read': os.access(path, os.R_OK), 'write': os.access(path, os.W_OK), 'search': os.access(path, os.X_OK)}
        except OSError:
            return {'path_sha256': hashlib.sha256(str(path).encode()).hexdigest(), 'missing': True}
    for cache in caches:
        identity = path_identity(cache)
        if (not cache.is_dir() or not all(identity.get(key) for key in ('read', 'write', 'search'))
                or not identity.get('mode', 0) & 0o444 or not identity.get('mode', 0) & 0o222 or not identity.get('mode', 0) & 0o111):
            reasons.insert(0, 'cache_access')
        if runtime_kind == 'native':
            try:
                with os.scandir(cache) as entries:
                    next(entries, None)
            except OSError:
                reasons.insert(0, 'cache_access')
    if (not output_root.is_dir() or runtime_kind == 'native' and
            (not path_identity(output_root).get('mode', 0) & 0o222 or not os.access(output_root, os.W_OK | os.X_OK))):
        reasons.append('output_access')
    runtime_sha = None
    if runtime:
        try:
            runtime_sha = hashlib.sha256(Path(runtime).read_bytes()).hexdigest()
        except OSError:
            reasons.append('runtime_unavailable')
    relevant = {key: value for key, value in env.items() if key.startswith(('UV_', 'PYTHON', 'PYTEST_')) or key in
                ('PATH', 'VIRTUAL_ENV', 'TMPDIR', 'TEMP', 'TMP', 'HOME', 'LANG', 'LC_ALL')}
    if runtime_kind == 'native':
        relevant = env
    probe = _SUITE_NATIVE_ENVIRONMENT_PROBE if runtime_kind == 'native' else _SUITE_ENVIRONMENT_PROBE
    probe_runtime = runtime
    if runtime_kind == 'native' and (not runtime or Path(runtime).name not in ('sh', 'bash')):
        probe_runtime = _suite_executable('/bin/sh', arm_root, env)
    if runtime_kind == 'native' and not probe_runtime:
        reasons.append('probe_launch_unavailable')
    def identity_sha(path, failure):
        if path is None:
            return None
        try:
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            reasons.append(failure)
            return None
    launcher_sha = identity_sha(launcher, 'runtime_unavailable')
    probe_runtime_sha = identity_sha(probe_runtime, 'probe_launch_unavailable')
    binding = {'arm_revision': arm_revision, 'arm_root_sha256': hashlib.sha256(str(arm_root).encode()).hexdigest(),
               'command_sha256': hashlib.sha256(json.dumps(command).encode()).hexdigest(), 'config_identity': config_identity,
               'environment_sha256': hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest(),
               'runtime_sha256': runtime_sha, 'runtime_path_sha256': hashlib.sha256(str(runtime).encode()).hexdigest(),
               'launcher_sha256': launcher_sha,
               'caches': [path_identity(path) for path in caches], 'output': path_identity(output_root),
               'imports': imports, 'probe_sha256': hashlib.sha256(probe.encode()).hexdigest(), 'timeout_s': timeout_s,
               'runtime_kind': runtime_kind, 'scripts': scripts, 'interpreters': interpreters,
               'probe_runtime_sha256': probe_runtime_sha,
               'parent_resolution_sha256': runtime_resolution.get('proof_sha256') if isinstance(runtime_resolution, dict) else None}
    key = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    if (isinstance(previous, dict) and previous.get('binding_sha256') == key
            and previous.get('launch_allowed') is False and previous.get('status') == 'unavailable'):
        return {**previous, 'reused_refusal': True}
    import time
    import uuid
    started = datetime.now(timezone.utc).isoformat()
    moment = time.monotonic()
    native = {'invocation_identity': uuid.uuid4().hex, 'started_at': started,
              'exit_code': None, 'timed_out': False, 'launched': False}
    observed = {}
    stdout, stderr = '', ''
    if not reasons and runtime:
        try:
            probe_env = {**env, 'PYTHONDONTWRITEBYTECODE': '1'}
            native['launched'] = True
            import signal
            selected_probe = probe
            if resolved_prefix is not None:
                selected_probe = 'import sys;sys.path[:]=' + repr(runtime_resolution['site_paths']) + '\n' + probe
            probe_argv = [runtime, '-I', '-B', '-c', selected_probe]
            if runtime_kind == 'native':
                probe_argv = [probe_runtime, '-c', probe, 'nightshift-setup', str(output_root),
                              '.nightshift-setup-' + native['invocation_identity'], *[str(path) for path in caches]]
            process = subprocess.Popen(probe_argv, cwd=arm_root, env=probe_env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            native['process_group_id'] = process.pid
            try:
                stdout, stderr = process.communicate(json.dumps({'imports': imports, 'caches': [str(path) for path in caches],
                                                    'output': str(output_root), 'runtime_descriptor': resolved_prefix is not None}), timeout=timeout_s)
            except subprocess.TimeoutExpired:
                native['timed_out'] = True
                os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
                reasons.append('probe_timeout')
            native['exit_code'] = process.returncode
            try:
                observed = json.loads(stdout)
                if resolved_prefix is not None:
                    _check_suite_resolution_anchor(_suite_resolution_identity(command, arm_root, arm_revision, config_identity, env), runtime_resolution)
                reasons.extend(observed['failures'])
                if resolved_prefix is not None and (observed.get('modules') != runtime_resolution.get('modules')
                        or observed.get('dependencies') != runtime_resolution.get('dependencies')
                        or observed.get('site_paths') != runtime_resolution.get('site_paths')
                        or Path(observed.get('executable', '')).resolve() != Path(runtime_resolution['runtime'])
                        or observed.get('version') != runtime_resolution.get('version')):
                    reasons.append('dependency_runtime_binding_mismatch')
                if selected and Path(selected[0]).name == 'uv' and Path(observed.get('prefix', '')).resolve() != Path(resolved_prefix or env['VIRTUAL_ENV']).resolve():
                    reasons.append('runtime_binding_mismatch')
            except (ValueError, KeyError, TypeError):
                if not native['timed_out']:
                    reasons.append('probe_result_unavailable')
            if process.returncode and not reasons:
                reasons.append('probe_failed')
        except subprocess.TimeoutExpired as error:
            native['timed_out'] = True
            stdout = error.stdout.decode(errors='replace') if isinstance(error.stdout, bytes) else error.stdout or ''
            stderr = error.stderr.decode(errors='replace') if isinstance(error.stderr, bytes) else error.stderr or ''
            reasons.append('probe_timeout')
        except OSError:
            reasons.append('probe_launch_unavailable')
    elif not reasons:
        reasons.append('runtime_unresolved')
    native.update(ended_at=datetime.now(timezone.utc).isoformat(), duration_s=round(time.monotonic() - moment, 6))
    native.update(stdout_sha256=hashlib.sha256(stdout.encode()).hexdigest(), stderr_sha256=hashlib.sha256(stderr.encode()).hexdigest())
    result = {'schema_version': 1, 'status': 'unavailable' if reasons else 'pass', 'launch_allowed': not reasons,
              'is_suite_sample': False, 'reason_codes': sorted(set(reasons)), 'binding_sha256': key,
              'binding': binding, 'native': native, 'reused_refusal': False,
              'dependency_runtime_sha256': hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest(),
              'native_stdout': stdout, 'native_stderr': stderr}
    result['proof_sha256'] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result
