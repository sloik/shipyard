"""Owned collection instrumentation; a collected item is never a passing test."""
import json
import os
from pathlib import Path


def pytest_collection_finish(session):
    from _pytest.junitxml import mangle_test_address
    target = os.environ.get('NIGHTSHIFT_DOMAIN_INVENTORY')
    if not target:
        return
    rows = []
    for item in session.items:
        names = mangle_test_address(item.nodeid)
        rows.append({'node_id': item.nodeid,
                     'junit_id': '.'.join(names[:-1]) + '::' + names[-1]})
    Path(target).write_text(json.dumps(rows, sort_keys=True) + '\n')


def main():
    """Load this owned plugin by file, without a caller PYTHONPATH dependency."""
    import sys
    sys.path[0] = os.getcwd()
    import pytest
    args = sys.argv[1:]
    # Preserve the program name seen under python -m pytest too.
    sys.argv = [str(Path(pytest.__file__).with_name('__main__.py')), *args]
    raise SystemExit(pytest.main(args, plugins=[sys.modules[__name__]]))


if __name__ == '__main__':
    main()
