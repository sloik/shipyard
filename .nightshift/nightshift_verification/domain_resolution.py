"""Shared UV resolution inputs for preflight and actual runtime observation.

Facts only: no dependency installation, launch permission or result admission.
Keep this module stdlib-only so the launched minimal test runtime can use it.
"""
import hashlib
import os
from pathlib import Path
import stat


def uv_cache(environment):
    home = Path(environment.get('HOME', '~')).expanduser()
    return Path(environment.get('UV_CACHE_DIR', str(
        Path(environment.get('XDG_CACHE_HOME', str(home/'.cache')))/'uv'))).resolve()


def resolution_inputs(root, environment):
    root = Path(root).resolve()
    paths = set()
    for parent in (root, *root.parents):
        paths.update(parent/name for name in ('pyproject.toml', 'uv.toml', 'uv.lock', '.python-version'))
    home = Path(environment.get('HOME', '~')).expanduser()
    paths.update((home/'.config/uv/uv.toml', Path('/etc/uv/uv.toml')))
    if environment.get('XDG_CONFIG_HOME'):
        paths.add(Path(environment['XDG_CONFIG_HOME'])/'uv/uv.toml')
    if environment.get('UV_CONFIG_FILE'):
        paths.add(Path(environment['UV_CONFIG_FILE']))
    files = {hashlib.sha256(str(path).encode()).hexdigest():
             hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
             for path in sorted(paths)}
    cache = uv_cache(environment)
    cache_state = {'path_sha256': hashlib.sha256(str(cache).encode()).hexdigest(), 'accessible': False}
    if cache.is_dir():
        info = cache.stat()
        cache_state.update(mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid,
                           device=info.st_dev, inode=info.st_ino,
                           accessible=all(info.st_mode & bit for bit in (0o444, 0o222, 0o111))
                           and os.access(cache, os.R_OK | os.W_OK | os.X_OK))
    return {'project_inputs': files,
            'project_resolution_supported': not any(path.is_file() for path in paths
                if path.name in ('pyproject.toml', 'uv.toml', 'uv.lock')) and not any(environment.get(key)
                for key in ('UV_PROJECT', 'UV_WORKING_DIR', 'UV_ENV_FILE', 'UV_CONFIG_FILE')),
            'cache': cache_state}


def resolve_executable(value: str, root: Path, env: dict[str, str]) -> str | None:
    """Resolve with the same cwd/PATH semantics as the eventual suite launch."""
    import os
    import shutil
    if '/' in value:
        candidate = Path(os.path.abspath(root / value))
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
    search = os.pathsep.join(str(root / item) if not Path(item).is_absolute() else item
                             for item in env.get('PATH', os.defpath).split(os.pathsep))
    return shutil.which(value, path=search)
