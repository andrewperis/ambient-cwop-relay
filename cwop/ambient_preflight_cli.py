"""Opt-in CLI for one read-only Ambient observation preflight."""
import json

from .ambient_preflight import run_ambient_preflight


def main():
    """Run only when this dedicated module is deliberately invoked."""
    report = run_ambient_preflight()
    print(json.dumps({
        'mode': 'AMBIENT_READ_ONLY_PREFLIGHT_NO_TRANSMIT',
        **report.as_dict(),
    }, sort_keys=True))
    return 0 if report.outcome == 'observation_validated' else 2


if __name__ == '__main__':
    raise SystemExit(main())
