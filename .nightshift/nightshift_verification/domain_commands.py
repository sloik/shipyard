"""Compile exact pytest module selections from one declared full command.

No executable discovery or shell execution. Unsupported shell/runner/selection
syntax refuses this profile and the existing selector retains full validation.
"""
from pathlib import PurePosixPath
import re
import shlex

from .domain_catalog import CatalogError


POLICY = 'pytest-modules-v1'


def command_prefix(full, catalog):
    if not isinstance(full, str) or any(c in full for c in ';&|`$<>\r\n'):
        raise CatalogError('domain_pytest_command_unsupported')
    try:
        words = shlex.split(full)
    except ValueError as error:
        raise CatalogError('domain_pytest_command_unsupported') from error
    roots = list(catalog.test_roots)
    if len(words) <= len(roots) or words[-len(roots):] != roots:
        raise CatalogError('domain_pytest_full_roots_mismatch')
    prefix = words[:-len(roots)]
    offset = 0
    if prefix[:2] == ['uv', 'run']:
        offset = 2
        while offset < len(prefix):
            token = prefix[offset]
            if token in ('--with', '--python'):
                if offset + 1 >= len(prefix) or prefix[offset + 1].startswith('-'):
                    raise CatalogError('domain_pytest_uv_option_invalid')
                offset += 2
            elif token in ('--no-project', '--offline', '--frozen'):
                offset += 1
            else:
                break
    if (offset >= len(prefix) or not re.fullmatch(r'python(?:3(?:\.\d+)?)?', PurePosixPath(prefix[offset]).name)
            or prefix[offset + 1:offset + 3] != ['-m', 'pytest']):
        raise CatalogError('domain_pytest_runner_unsupported')
    index = offset + 3
    while index < len(prefix):
        token = prefix[index]
        if token in ('-q', '-v', '-vv', '--disable-warnings', '--strict-markers', '--strict-config'):
            index += 1
            continue
        if token == '-o' and prefix[index + 1:index + 2] == ['junit_family=xunit2']:
            index += 2
            continue
        if token in ('-n', '--numprocesses', '--maxprocesses', '--dist') and index + 1 < len(prefix):
            value = prefix[index + 1]
            valid = (value in ('load', 'loadscope', 'loadfile', 'loadgroup', 'worksteal', 'no')
                     if token == '--dist' else
                     (value.isdecimal() and int(value) > 0) if token == '--maxprocesses' else
                     value in ('auto', 'logical') or value.isdecimal())
            if valid:
                index += 2
                continue
        # Mark/name filters, custom plugins/config, alternate discovery and
        # output paths have no inferred equivalence to a complete root run.
        raise CatalogError('domain_pytest_option_unsupported')
    return prefix


def compile_commands(full, catalog):
    prefix = command_prefix(full, catalog)
    return {name: {'command': shlex.join(prefix + list(suite.test_modules))}
            for name, suite in catalog.suites.items()}
