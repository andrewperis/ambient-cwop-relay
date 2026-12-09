from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from io import StringIO
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import stat
import unittest

from tools.ws2000_wind_probe import Audit, ProbeServer, decode, open_capture, private_address


class ProbeTests(unittest.TestCase):
    def test_select_finite_wind_fields_only(self):
        stamp, names = decode('dateutc=2026-01-02+20%3A00%3A00&MAC=test-only&'
                              'winddir=353&windspeedmph=7.2&windgustmph=NaN&winddir_avg2m=1&tempf=74')
        self.assertEqual(stamp, datetime(2026, 1, 2, 20, tzinfo=timezone.utc))
        self.assertEqual(names, {'winddir', 'windspeedmph', 'winddir_avg2m'})
        self.assertEqual(decode('dateutc=now&winddir=0'), (None, {'winddir'}))
        with self.assertRaises(ValueError):
            decode('winddir=0&winddir=1')

    def test_cadence_preserves_gaps_and_duplicate_timestamps(self):
        audit = Audit()
        stamp = datetime(2026, 1, 2, 20, tzinfo=timezone.utc)
        for offset in (0, 17, 17, 51):
            audit.record(stamp + timedelta(seconds=offset), {'winddir'})
        self.assertEqual(audit.report()['wind_fields'], {'winddir': 4})
        self.assertEqual(audit.report()['timestamp_gaps_seconds'], {17: 1, 0: 1, 34: 1})

    def test_bind_is_specific_private_ipv4(self):
        for address in ('127.0.0.1', '10.0.1.5', '172.16.5.1', '192.168.1.2'):
            self.assertTrue(private_address(ip_address(address)))
        for address in ('0.0.0.0', '1.1.1.1', '169.254.1.3', '100.64.0.1', '::1'):
            self.assertFalse(private_address(ip_address(address)))

    def test_get_post_validation_and_capture_privacy(self):
        secret = 'DO-NOT-RETAIN'
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'wind.jsonl'
            output = StringIO()
            with open_capture(path) as capture, redirect_stdout(output):
                with ProbeServer(('127.0.0.1', 0), '/wind-test', capture) as server:
                    thread = Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                        for method, url, body, expected in (
                            ('GET', '/wrong?winddir=1', None, 404),
                            ('GET', '/wind-test?MAC='+secret, None, 422),
                            ('GET', '/wind-test?winddir=1&winddir=2', None, 400),
                            ('GET', '/wind-test?winddir=0&tempf=73.4&mac='+secret, None, 200),
                            ('POST', '/wind-test?', 'windspeedmph=1.12&windgustmph=2.24&PASSKEY='+secret, 200),
                        ):
                            connection.request(method, url, body)
                            reply = connection.getresponse()
                            self.assertEqual(reply.status, expected)
                            reply.read()
                        connection.close()
                    finally:
                        server.shutdown()
                        thread.join(3)
            self.assertNotIn(secret, output.getvalue())
            self.assertNotIn('1.12', output.getvalue())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]['winddir'], 0)
            self.assertEqual(records[1]['windgustmph'], 2.24)
            self.assertTrue(all(x['station_time_utc'] is None for x in records))
            self.assertNotIn(secret, path.read_text())
            with self.assertRaises(FileExistsError):
                open_capture(path)
