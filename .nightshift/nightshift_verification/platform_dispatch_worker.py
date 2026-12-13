#!/usr/bin/env python3
"""Queue-side runner of one dispatched Linux-platform suite (SPEC-NS-KIT-340).

Shipped as 'worker.py' in a shared Oracle queue job by
nightshift_verification.platform_dispatch; standard library only. It refuses
(exit 78) outside an actual queue job, checks every shipped archive against the
frozen request, runs the suite's catalog test modules with the pinned runtime and
writes results/receipt.json. The receipt echoes the frozen request (commit,
suite, input identity, bundle, runtime, tests) beside what actually ran; the
coordinator credits the result only when they match its own record.

Derived from the 2026-11-22 one-off run (reports/SPEC-NS-KIT-340/oracle-linux-run-20261122):
the source subset ships as one xz archive (64 MiB input cap); the extracted tree is
committed into a throwaway local repository with one git fast-import pack (the
formal lane resolves HEAD; the synthetic HEAD is not the source commit); the
runtime's share/ and include/ members are skipped and passed tests' tmp_path
directories are dropped (the 30,000-inode workspace budget).
"""
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tarfile
import time


def sha(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as data:
        for chunk in iter(lambda: data.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def require(ok, message):
    if not ok:
        print('refused: ' + message, file=sys.stderr)
        raise SystemExit(78)


def guard():
    job = os.environ.get('TLA_QUEUE_JOB', '')
    require(sys.platform == 'linux' and re.fullmatch('[0-9a-f]{32}', job)
            and os.getuid() == os.geteuid() == 992 and pwd.getpwuid(992).pw_name == 'tla-job',
            'actual Oracle queue worker required')
    require(re.search(r'(?:^|/)tla-q-' + job + r'\.service(?:/|$)', Path('/proc/self/cgroup').read_text(),
                      re.MULTILINE), 'queue cgroup mismatch')
    return job


def snapshot(source, env):
    """Commit the extracted tree as one pack (few inodes); returns the synthetic HEAD."""
    def git(*args, **kw):
        return subprocess.run(['git', *args], cwd=source, env=env, capture_output=True, **kw)
    git('init', '-q', '-b', 'main')
    entries = []
    for top, dirs, files in os.walk(source):
        dirs[:] = sorted(d for d in dirs if not (top == str(source) and d == '.git'))
        entries += [os.path.join(top, name) for name in sorted(files)]
    chunks = [b'commit refs/heads/main\n', b'committer ns dispatch <dispatch@example.invalid> 1795305600 +0000\n',
              b'data 16\nsource snapshot\n']
    for path in sorted(entries):
        rel = os.path.relpath(path, source)
        if os.path.islink(path):
            mode, data = b'120000', os.readlink(path).encode()
        else:
            mode = b'100755' if os.access(path, os.X_OK) else b'100644'
            with open(path, 'rb') as f:
                data = f.read()
        chunks += [b'M ' + mode + b' inline ' + rel.encode() + b'\n', b'data %d\n' % len(data), data, b'\n']
    chunks.append(b'done\n')
    git('fast-import', '--quiet', '--done', input=b''.join(chunks))
    git('reset', '-q')
    return git('rev-parse', 'HEAD').stdout.decode().strip()


def main():
    job = guard()
    root = Path.cwd()
    request = json.loads((root / 'request.json').read_text())
    require(sha(root / 'source.tar.xz') == request['bundle_sha256'], 'source bundle differs from the request')
    require(sha(root / 'runtime.tar.gz') == request['runtime_sha256'], 'runtime differs from the request')
    require(sha(Path(__file__)) == request['worker_sha256'], 'worker differs from the request')
    tools = request.get('tools') or {}
    for name in ('java', 'jar'):
        if tools.get(name):
            require(sha(Path(tools[name]).resolve()) == tools.get(name + '_sha256'), name + ' pin mismatch')
    started = time.time()
    runtime, source = root / 'runtime', root / 'source'
    with tarfile.open(root / 'runtime.tar.gz', 'r:gz') as archive:
        members = [m for m in archive.getmembers() if not re.match(r'python/[^/]+/(share|include)(/|$)', m.name)]
        archive.extractall(runtime, members=members, filter='tar')
    with tarfile.open(root / 'source.tar.xz', 'r:xz') as archive:
        archive.extractall(source, filter='tar')
    for name in ('runtime.tar.gz', 'source.tar.xz'):
        (root / name).unlink()
    prefix = runtime / request['python_prefix']
    python = prefix / 'bin/python3.14'
    site = runtime / 'env/lib/python3.14/site-packages'
    (prefix / 'lib/python3.14/site-packages/ns-dispatch-runtime.pth').write_text(
        str(site) + '\n' + str(root / 'pylibs') + '\n')
    tmp, home, results = root / 'tmp', root / 'home', root / 'results'
    for path in (tmp, home, results):
        path.mkdir(mode=0o700, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(TMPDIR=str(tmp), HOME=str(home), PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join([str(root / 'pylibs'), str(site)]),
               SPEC224_LANE_RECEIPTS_DIR=str(results / 'lane-receipts'),
               PYTEST_ADDOPTS='-o tmp_path_retention_policy=failed',
               GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
               GIT_AUTHOR_NAME='ns dispatch', GIT_AUTHOR_EMAIL='dispatch@example.invalid',
               GIT_COMMITTER_NAME='ns dispatch', GIT_COMMITTER_EMAIL='dispatch@example.invalid')
    if tools.get('java') and tools.get('jar'):
        env.update(SPEC305_TLA_JAVA=tools['java'], SPEC305_TLA_JAR=tools['jar'])
    head = snapshot(source, env)
    cwd = source / request['test_cwd'] if request['test_cwd'] else source
    strip = len(request['test_cwd']) + 1 if request['test_cwd'] else 0
    tests = [test[strip:] for test in request['tests']]
    argv = [str(python), '-B', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-rs', '--durations=0',
            '--junitxml', str(results / 'junit.xml'), *tests]
    test_started = time.time()
    with (results / 'pytest.stdout').open('wb') as out, (results / 'pytest.stderr').open('wb') as err:
        proc = subprocess.run(argv, cwd=cwd, env=env, stdout=out, stderr=err)
    receipt = {'schema_version': 1, 'job': job, 'request_key': request['request_key'], 'commit': request['commit'],
               'suite': request['suite'], 'inputs_sha256': request['inputs_sha256'],
               'bundle_sha256': request['bundle_sha256'], 'runtime_sha256': request['runtime_sha256'],
               'tests': request['tests'], 'argv': argv, 'native_exit': proc.returncode, 'platform': sys.platform,
               'uid': os.getuid(), 'synthetic_local_head': head,
               'seconds_setup': round(test_started - started, 1), 'seconds_pytest': round(time.time() - test_started, 1)}
    (results / 'receipt.json').write_text(json.dumps(receipt, indent=1, sort_keys=True) + '\n')
    return proc.returncode


if __name__ == '__main__':
    sys.exit(main())
