"""Observe the Python actually launched by a declared uv pytest command.

The CLI records context before entering pytest; it never reports a pass or
admits evidence. Only the existing native ledger and owner may do that.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig

try:
    from .domain_resolution import resolution_inputs, resolve_executable, uv_cache
except ImportError:  # Executed by absolute file path in the measured runtime.
    from domain_resolution import resolution_inputs, resolve_executable, uv_cache


# ``uv run --with ...`` (uv 0.12) builds its overlay environment in a fresh
# random directory, <uv cache>/builds-v0/.tmpXXXXXX, on every invocation, so a
# location-bound identity could never match across two launches of the same
# declared command (owner decision 2026-11-13). Only that one directory is
# location-normalised, and only when every fact agrees: it is the running
# sys.prefix, VIRTUAL_ENV names it, it has uv's name shape and pyvenv.cfg, and
# its parent is builds-v0 directly under the resolved uv cache. Every byte,
# mode, link and package under it stays bound; every other location still
# binds exactly (equal bytes elsewhere still invalidate).
EPHEMERAL_UV_PREFIX = '<uv-ephemeral-environment>'
_EPHEMERAL_UV_NAME = re.compile(r'\.tmp[A-Za-z0-9]{6}')


def ephemeral_uv_prefix(environment):
    prefix = Path(sys.prefix)
    if (environment.get('VIRTUAL_ENV') != sys.prefix or not _EPHEMERAL_UV_NAME.fullmatch(prefix.name)
            or prefix.parent.name != 'builds-v0' or prefix.is_symlink()
            or not (prefix / 'pyvenv.cfg').is_file()):
        return None
    try:
        cache = uv_cache(environment)
    except (OSError, ValueError):
        return None
    if prefix.parent != cache / 'builds-v0' or prefix.resolve() != prefix:
        return None
    return str(prefix)


def _normalise(value, prefix):
    """Replace the ephemeral prefix only at a path boundary."""
    if not prefix or not isinstance(value, str):
        return value
    return re.sub(re.escape(prefix) + r'(?=$|[/' + re.escape(os.pathsep) + r'])', EPHEMERAL_UV_PREFIX, value)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _file(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError("domain_context_file_unavailable")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _location(path, prefix=None):
    """Bind resolution and permissions without publishing local path names.

    ``prefix`` is only ever ephemeral_uv_prefix(): its name is normalised in
    every node and link target, while each node's mode/kind/owner/link stays.
    """
    invocation = Path(path).absolute()
    resolved = invocation.resolve(strict=True)
    pending = [invocation]
    nodes = {}
    seen = set()
    while pending:
        target = pending.pop()
        for component in [*reversed(target.parents), target]:
            name = str(component)
            if name in seen:
                continue
            seen.add(name)
            if len(seen) > 1024:
                raise ValueError('domain_resolution_inventory_unavailable')
            metadata = component.lstat()
            item = {'mode': stat.S_IMODE(metadata.st_mode),
                    'kind': stat.S_IFMT(metadata.st_mode),
                    'uid': metadata.st_uid, 'gid': metadata.st_gid}
            if stat.S_ISLNK(metadata.st_mode):
                link = os.readlink(component)
                item['link_sha256'] = _digest(_normalise(link, prefix))
                pending.append((component.parent / link).absolute())
            nodes[_digest(_normalise(name, prefix))] = item
    return {'invocation_sha256': _digest(_normalise(str(invocation), prefix)),
            'resolved_sha256': _digest(_normalise(str(resolved), prefix)),
            'resolution_nodes_sha256': _digest(nodes)}


def external_inputs_for_suite(bindings, suite=None):
    """Select declared resources, not tests; None observes the complete union."""
    selected = {}
    for name, binding in bindings.items():
        if isinstance(binding, dict):
            if set(binding) != {'kind', 'value', 'suites'}:
                raise ValueError('domain_external_declaration_invalid')
            scopes = binding['suites']
            if (not isinstance(scopes, list) or not scopes
                    or any(not isinstance(s, str) or not s for s in scopes)
                    or len(scopes) != len(set(scopes))):
                raise ValueError('domain_external_declaration_invalid')
            if suite is not None and suite not in scopes:
                continue
            selected[name] = {key: binding[key] for key in ('kind', 'value')}
        else:
            selected[name] = binding
    return selected


def _external_input(binding, environment, directory):
    """Resolve every observation anew; declarations never attest to bytes."""
    tree = False
    if isinstance(binding, dict):
        if set(binding) != {'kind', 'value'} or not isinstance(binding['value'], str):
            raise ValueError('domain_external_declaration_invalid')
        kind, value = binding['kind'], binding['value']
        if kind == 'playwright-headless-shells':
            return _playwright_headless_shells(value, environment, directory)
        if kind == 'executable':
            if not re.fullmatch(r'[A-Za-z0-9_.+-]+', value):
                raise ValueError('domain_external_declaration_invalid')
            path = resolve_executable(value, directory, environment)
            if path is None:
                raise ValueError('domain_external_executable_unavailable')
        elif kind in {'environment-file', 'environment-tree'}:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value) or not environment.get(value):
                raise ValueError('domain_external_environment_unavailable')
            path = directory / environment[value]
            tree = kind == 'environment-tree'
        else:
            raise ValueError('domain_external_declaration_invalid')
    else:
        path = directory / binding
    path = Path(path)
    if not tree:
        # Inside the uv overlay, PATH starts with its bin directory, so a
        # declared executable such as python3 can resolve into that same
        # per-run directory; it gets the same content-bound normalisation.
        return {'sha256': _file(path), 'mode': stat.S_IMODE(path.stat().st_mode),
                'location': _location(path, ephemeral_uv_prefix(environment))}
    return _tree_inventory(path)


def _playwright_headless_shells(value, environment, directory):
    """Bind every headless Chromium build Playwright can resolve here.

    Resolution follows Playwright itself: PLAYWRIGHT_BROWSERS_PATH when set,
    otherwise the per-user default cache, so an ordinary session needs no
    extra setting. Every chromium_headless_shell-* tree is bound (any build
    change invalidates); full Chromium.app bundles are not headless consumers.
    """
    if value != 'chromium':
        raise ValueError('domain_external_declaration_invalid')
    configured = environment.get('PLAYWRIGHT_BROWSERS_PATH')
    if configured == '0':
        raise ValueError('domain_external_environment_unavailable')  # package-local browsers
    if configured:
        base = Path(directory) / configured
    elif platform.system() == 'Darwin' and environment.get('HOME'):
        base = Path(environment['HOME']) / 'Library/Caches/ms-playwright'
    elif platform.system() == 'Linux' and (environment.get('XDG_CACHE_HOME') or environment.get('HOME')):
        base = Path(environment.get('XDG_CACHE_HOME') or Path(environment['HOME']) / '.cache') / 'ms-playwright'
    else:
        raise ValueError('domain_external_environment_unavailable')
    try:
        root = base.resolve(strict=True)
    except OSError as error:
        raise ValueError('domain_external_environment_unavailable') from error
    if not root.is_dir():
        raise ValueError('domain_external_environment_unavailable')
    shells = sorted(item for item in root.iterdir() if item.name.startswith('chromium_headless_shell-'))
    if not shells:
        raise ValueError('domain_external_environment_unavailable')
    return {'kind': 'playwright-headless-shells', 'location': _location(base),
            'shells': {item.name: _tree_inventory(item) for item in shells}}


def _tree_inventory(path):
    root = Path(path).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('domain_external_tree_required')
    entries = []
    for item in sorted(root.rglob('*')):
        if len(entries) >= 100000:
            raise ValueError('domain_external_tree_inventory_unavailable')
        metadata = item.lstat()
        if (item.is_symlink() and item.is_dir()) or not item.resolve(strict=True).is_relative_to(root):
            raise ValueError('domain_external_tree_link_unsupported')
        if item.is_file():
            value = {'sha256': _file(item), 'location': _location(item)}
        elif stat.S_ISDIR(metadata.st_mode):
            value = {'kind': 'directory', 'uid': metadata.st_uid, 'gid': metadata.st_gid}
        else:
            raise ValueError('domain_external_tree_type_unsupported')
        entries.append((str(item.relative_to(root)), stat.S_IMODE(metadata.st_mode), value))
    return {'kind': 'tree', 'location': _location(path), 'entries': len(entries),
            'inventory_sha256': _digest(entries)}


def stdlib_inventory(stdlib):
    """Bytes and modes of every stdlib file except bytecode caches.

    Owner decision 2026-11-15 (SPEC-NS-KIT-326): `__pycache__` directories and
    `.pyc`/`.pyo` files are derived caches that any process importing an
    uncompiled module may write into a shared interpreter; Python validates them
    against their source before use. Binding them let an unrelated process
    invalidate every saved record. Sources, data files, extension modules and
    every mode stay bound.
    """
    library = []
    for path in Path(stdlib).rglob('*'):
        relative = path.relative_to(stdlib)
        if 'site-packages' in relative.parts or '__pycache__' in relative.parts:
            continue
        if path.suffix in ('.pyc', '.pyo'):
            continue
        if path.is_file():
            library.append((str(relative), _file(path), stat.S_IMODE(path.stat().st_mode)))
    return library


def runtime_context(environment, external_files, *, working_directory=None):
    """Observe executable, installed dependency, stdlib and external bytes.

    External slots are source-policy declarations, not inferred dependencies.
    This route must remain opt-in until that inventory is audited. The effective
    environment is hashed, never published here as cleartext values.
    """
    prefix = ephemeral_uv_prefix(environment)
    packages = []
    for distribution in importlib.metadata.distributions():
        if distribution.files is None:
            raise ValueError('domain_dependency_inventory_unavailable')
        files = []
        for relative in distribution.files:
            located = Path(distribution.locate_file(relative))
            files.append((str(relative), _file(located), stat.S_IMODE(located.stat().st_mode)))
        packages.append((distribution.metadata['Name'], distribution.version, sorted(files)))
    library = stdlib_inventory(Path(sysconfig.get_path('stdlib')))
    installed = []
    for root in sorted({sysconfig.get_path('purelib'), sysconfig.get_path('platlib')}):
        directory = Path(root)
        for path in directory.rglob('*'):
            if path.is_symlink() and path.is_dir():
                raise ValueError('domain_dependency_directory_link_unsupported')
            if path.is_file():
                installed.append((_normalise(str(path), prefix), _file(path), stat.S_IMODE(path.stat().st_mode)))
    directory = Path.cwd() if working_directory is None else Path(working_directory).resolve()
    tools = {}
    tool_paths = {}
    for name in ('bash', 'git'):
        executable = resolve_executable(name, directory, environment)
        if executable is None:
            raise ValueError('domain_tool_unavailable')
        tool_paths[name] = Path(executable)
        tools[name] = _file(executable)
    shared_library = Path(sysconfig.get_config_var('LIBDIR') or '') / (sysconfig.get_config_var('LDLIBRARY') or '')
    if shared_library.is_file():
        tools['python_shared_library'] = _file(shared_library)
    environment_view = ({key: _normalise(value, prefix) for key, value in environment.items()}
                        if prefix else environment)
    return {'python': platform.python_version(), 'python_executable': _file(sys.executable),
            'python_location': _location(sys.executable, prefix),
            'python_invocation_path': _normalise(sys.executable, prefix),
            'python_prefix_normalisation': 'uv-ephemeral-builds-v1' if prefix else None,
            'python_environment_file': ({'sha256': _file(Path(sys.prefix)/'pyvenv.cfg'),
                                         'mode': stat.S_IMODE((Path(sys.prefix)/'pyvenv.cfg').stat().st_mode)}
                                        if (Path(sys.prefix)/'pyvenv.cfg').is_file() else None),
            'platform': [platform.system(), platform.release(), platform.machine()],
            'environment_sha256': _digest(environment_view), 'tools': tools,
            'python_mode': stat.S_IMODE(Path(sys.executable).stat().st_mode),
            'python_shared_library_mode': stat.S_IMODE(shared_library.stat().st_mode) if shared_library.is_file() else None,
            'python_shared_library_location': _location(shared_library) if shared_library.is_file() else None,
            'tool_modes': {name: stat.S_IMODE(path.stat().st_mode) for name, path in tool_paths.items()},
            'tool_locations': {name: _location(path) for name, path in tool_paths.items()},
            'installed_files_sha256': _digest(sorted(installed)),
            'dependencies_sha256': _digest(sorted(packages)), 'stdlib_sha256': _digest(sorted(library)),
            'external_inputs': {name: _external_input(binding, environment, directory)
                                for name, binding in sorted(external_files.items())}}


@dataclass(frozen=True)
class UvExecution:
    """One source-derived command prefix; no separately assigned suite commands."""
    prefix: tuple[str, ...]
    python_index: int

    @classmethod
    def from_command(cls, full, catalog):
        from .domain_commands import command_prefix
        prefix = command_prefix(full, catalog)
        if prefix[:2] != ['uv', 'run']:
            raise ValueError('domain_uv_runner_required')
        import execution_context as preflight
        if preflight._uv_dependency_command(shlex.split(full)) is None:
            raise ValueError('domain_uv_explicit_dependencies_required')
        return cls(tuple(prefix), prefix.index('-m') - 1)

    def argv(self, paths, *, extra=()):
        return [*self.prefix[:self.python_index + 1], str(Path(__file__).resolve()), '--pytest',
                *self.prefix[self.python_index + 3:], *extra, *paths]

    def command(self, paths):
        return shlex.join(self.argv(paths))

    def collection_argv(self, paths):
        options = list(self.prefix[self.python_index + 3:])
        if '-n' in options or '--numprocesses' in options:
            options += ['-n', '0']  # discovery observes one complete inventory
        return [*self.prefix[:self.python_index + 1],
                str(Path(__file__).with_name('domain_inventory.py').resolve()),
                *options, '--collect-only', '-o', 'junit_family=xunit2', *paths]

    def declared_command(self, paths):
        return shlex.join([*self.prefix, *paths])

    def child_environment(self, environment, external_files, run_id, *, working_directory=None):
        directory = Path.cwd() if working_directory is None else Path(working_directory).resolve()
        uv = resolve_executable('uv', directory, environment)
        if uv is None:
            raise ValueError('domain_uv_tool_unavailable')
        return {**environment, 'NIGHTSHIFT_RUN_ID': run_id, 'NIGHTSHIFT_LEDGER_HEAD_CAPTURE': '1',
                'NIGHTSHIFT_DOMAIN_LAUNCHER_UV': str(Path(uv).absolute()),
                'NIGHTSHIFT_DOMAIN_EXTERNAL_INPUTS': json.dumps(
                    {name: (binding if isinstance(binding, dict) else str((directory / binding).absolute()))
                     for name, binding in sorted(external_files.items())},
                    sort_keys=True)}

    def observe(self, repository, environment, external_files, run_id, timeout_s=60):
        resolution = resolution_inputs(repository, environment)
        if not resolution['project_resolution_supported'] or not resolution['cache']['accessible']:
            raise ValueError('domain_uv_resolution_inputs_unsupported')
        argv = [*self.prefix[:self.python_index + 1], str(Path(__file__).resolve()), '--probe']
        # The native ledger uses bash too. Observe the same cwd/environment
        # handling instead of assuming a direct child has equivalent PWD/SHLVL.
        done = subprocess.run(['bash', '-c', shlex.join(argv)], cwd=repository,
                              env=self.child_environment(environment, external_files, run_id, working_directory=repository),
                              capture_output=True, text=True, timeout=timeout_s)
        if done.returncode:
            raise ValueError('domain_uv_runtime_probe_failed')
        observed = json.loads(done.stdout)
        if (not isinstance(observed, dict) or type(observed.get('capture_schema')) is not int
                or observed['capture_schema'] != 1):
            raise ValueError('domain_uv_runtime_probe_invalid')
        if _digest(observed.get('resolution_inputs')) != _digest(resolution):
            raise ValueError('domain_uv_resolution_inputs_changed')
        uv = resolve_executable('uv', Path(repository).resolve(), environment)
        if uv is None:
            raise ValueError('domain_uv_tool_unavailable')
        if (observed.get('launcher_uv_executable') != str(Path(uv).resolve())
                or observed.get('launcher_uv_sha256') != _file(uv)
                or observed.get('launcher_uv_location') != _location(uv)):
            raise ValueError('domain_uv_launcher_changed')
        return observed


def observed_context():
    # These two paths are owned observation channels supplied by the ledger,
    # not blanket exemptions for user environment or arbitrary output paths.
    environment = {key: value for key, value in os.environ.items()
                   if key not in {'NIGHTSHIFT_DOMAIN_RUNTIME_OUTPUT', 'NIGHTSHIFT_LEDGER_JUNIT'}}
    external = json.loads(environment.get('NIGHTSHIFT_DOMAIN_EXTERNAL_INPUTS', '{}'))
    context = runtime_context(environment, external)
    uv = resolve_executable('uv', Path.cwd(), environment)
    if uv is None:
        raise ValueError('domain_uv_tool_unavailable')
    prefix = ephemeral_uv_prefix(environment)
    return {**context, 'capture_schema': 1, 'import_paths': [_normalise(path, prefix) for path in sys.path],
            'resolution_inputs': resolution_inputs(Path.cwd(), environment),
            'python_path': _normalise(str(Path(sys.executable).resolve()), prefix),
            'python_prefix': _normalise(sys.prefix, prefix), 'python_base_prefix': sys.base_prefix,
            'uv_executable': str(Path(uv).resolve()), 'uv_sha256': _file(uv),
            'uv_location': _location(uv),
            'launcher_uv_executable': str(Path(environment.get('NIGHTSHIFT_DOMAIN_LAUNCHER_UV', uv)).resolve()),
            'launcher_uv_location': _location(environment.get('NIGHTSHIFT_DOMAIN_LAUNCHER_UV', uv)),
            'launcher_uv_sha256': _file(environment.get('NIGHTSHIFT_DOMAIN_LAUNCHER_UV', uv))}


def main():
    # Match python -m pytest's initial import path, not the helper directory.
    sys.path[0] = os.getcwd()
    context = observed_context()
    if sys.argv[1:] == ['--probe']:
        print(json.dumps(context, sort_keys=True))
        return
    if sys.argv[1:2] != ['--pytest']:
        raise SystemExit('domain_runtime expects --probe or --pytest')
    target = os.environ.get('NIGHTSHIFT_DOMAIN_RUNTIME_OUTPUT')
    if target:
        with Path(target).open('x') as stream:
            json.dump(context, stream, sort_keys=True)
            stream.write('\n')
    args = sys.argv[2:]
    junit = os.environ.get('NIGHTSHIFT_LEDGER_JUNIT')
    if junit:
        args += ['--junitxml=' + junit, '-o', 'junit_family=xunit2']
    sys.argv = ['pytest', *args]
    runpy.run_module('pytest', run_name='__main__', alter_sys=True)


if __name__ == '__main__':
    main()
