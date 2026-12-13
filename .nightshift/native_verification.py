"""Managed native suite entrypoint, independent of verifier/report orchestration."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from nightshift_verification import native_backend


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    sample = commands.add_parser('suite-sample')
    sample.add_argument('--kit-root', type=Path)
    for flag in ('--plan', '--source-review'):
        sample.add_argument(flag, type=Path)
        sample.add_argument(flag + '-sha256')
    sample.add_argument('--spec-id', required=True)
    sample.add_argument('--arm', required=True)
    sample.add_argument('--suite', required=True)
    sample.add_argument('--sample', type=int, default=1)
    sample.add_argument('--economics-context', type=Path)
    sample.add_argument('--economics-binding', type=Path)
    sample.add_argument('--read-only-arm', action='append', default=[], type=Path)
    sample.add_argument('--temporary-dir', type=Path)
    sample.add_argument('--native-timeout-s', type=float, default=None)
    sample.add_argument('--metrics-dir', type=Path, default=Path('.nightshift/metrics'))
    sample.add_argument('--xcode', action='store_true')
    sample.add_argument('--output-dir', type=Path)
    sample.add_argument('--no-heavy-lease', action='store_true')
    sample.add_argument('suite_command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    from source_compliance import load_reference
    plan = load_reference({'path': str(args.plan), 'sha256': args.plan_sha256}) if args.plan else None
    review = load_reference({'path': str(args.source_review), 'sha256': args.source_review_sha256}) if args.source_review else None
    command = list(args.suite_command)
    if command and command[0] == '--':
        command = command[1:]
    if not command:
        print('suite-sample requires a command after --', file=sys.stderr)
        return 2
    services = native_backend.sample_services()
    if args.kit_root is not None:
        from dataclasses import replace
        from functools import partial
        from execution_context import validate_subject_kit_root
        # The explicit subject remains Git-owned. A detached tool artifact must
        # not make the subject's configured heavy-suite policy disappear.
        validate_subject_kit_root(Path.cwd(), kit_root=args.kit_root)
        services = replace(services, resolve_kit_root=partial(validate_subject_kit_root, kit_root=args.kit_root))
    return native_backend.run_suite_sample(
        command, services=services, spec_id=args.spec_id,
        arm=args.arm, suite=args.suite, sample=args.sample,
        metrics_dir=args.metrics_dir, xcode=args.xcode, output_dir=args.output_dir,
        heavy=not args.no_heavy_lease, dispatch_plan=plan, source_review=review,
        economics_context=json.loads(args.economics_context.read_text()) if args.economics_context else None,
        economics_binding=args.economics_binding, read_only_arms=args.read_only_arm,
        temporary_dir=args.temporary_dir,
        **({'native_timeout_s': args.native_timeout_s} if args.native_timeout_s is not None else {}))


if __name__ == '__main__':
    raise SystemExit(main())
