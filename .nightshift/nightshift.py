#!/usr/bin/env python3
"""Small supported CLI entrypoint; workflow policy remains in its existing owners."""
import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == 'status':
        from owner_status import main as owner_status_main
        return owner_status_main(arguments[1:])
    print('usage: nightshift status [--spec ID] [--alarm-after MINUTES]', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
