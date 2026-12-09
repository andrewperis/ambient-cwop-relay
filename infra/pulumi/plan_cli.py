"""Validate a Pulumi stack configuration JSON offline and print its resource graph."""
import argparse
import json
from pathlib import Path
import sys

from cwop_plan import load_config, safe_summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config_json", type=Path)
    args = parser.parse_args(argv)
    try:
        values = json.loads(args.config_json.read_text(encoding="utf-8"))
        summary = safe_summary(load_config(values))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Invalid offline deployment configuration: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
