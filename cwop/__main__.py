"""Deterministic synthetic demonstration; no live data input or network."""
import json
from datetime import datetime, timezone
from .runner import run_synthetic_cycle


def main():
    now = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    result = run_synthetic_cycle([{'macAddress': '02:00:00:00:00:01',
        'lastData': {'dateutc': int(now.timestamp() * 1000), 'tempf': 72.4,
                     'humidity': 55, 'baromrelin': 30.0, 'windgustmph': 12}}],
        mac_address='02:00:00:00:00:01', now=now)
    print(json.dumps({'mode': 'OFFLINE_SYNTHETIC_NO_TRANSMIT',
                      'outcome': result.outcome,
                      'reason': result.reason,
                      'omitted': result.omitted_fields,
                      'packet_preview': result.packet_preview}, indent=2))


if __name__ == '__main__':
    main()
