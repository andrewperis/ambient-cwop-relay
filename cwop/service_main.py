"""Validated production-server launcher for local containers and Cloud Run."""
import os
import re
import sys


def command(environ=None):
    source = os.environ if environ is None else environ
    port = source.get('PORT', '8080')
    if not isinstance(port, str) or not re.fullmatch(r'[0-9]{1,5}', port):
        raise ValueError('invalid port')
    number = int(port)
    if not 1 <= number <= 65535:
        raise ValueError('invalid port')
    return [
        'gunicorn', '--bind', f'0.0.0.0:{number}', '--workers', '1',
        '--worker-class', 'sync', '--threads', '1', '--timeout', '15',
        '--graceful-timeout', '5', '--keep-alive', '2', '--max-requests', '1000',
        '--max-requests-jitter', '100', '--access-logfile', '/dev/null',
        '--error-logfile', '-', 'cwop.service:application',
    ]


def main():
    try:
        args = command()
    except ValueError:
        print('invalid PORT configuration', file=sys.stderr)
        return 2
    os.execvp(args[0], args)


if __name__ == '__main__':
    raise SystemExit(main())
