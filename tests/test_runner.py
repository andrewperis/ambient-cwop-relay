import unittest
from datetime import datetime, timedelta, timezone

from cwop.runner import run_synthetic_cycle


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        self.mac = 'aa:bb:cc:dd:ee:ff'
        self.devices = [{'macAddress': self.mac, 'lastData': {
            'dateutc': int(self.now.timestamp() * 1000), 'tempf': 72.4,
            'humidity': 55, 'windgustmph': 18}, 'name': 'private'}]

    def runit(self, **kw):
        return run_synthetic_cycle(self.devices, mac_address=self.mac, now=self.now, **kw)

    def test_preview_only_fixed_synthetic_identity(self):
        r = self.runit()
        self.assertEqual(r.outcome, 'preview')
        self.assertIn('TEST01>APRS', r.packet_preview)
        self.assertIn('0000.00N/00000.00E', r.packet_preview)
        self.assertNotIn('private', r.packet_preview)

    def test_duplicate_skips_without_packet(self):
        r = self.runit(last_successful_observed_at=self.now)
        self.assertEqual(r.outcome, 'skip')
        self.assertIsNone(r.packet_preview)

    def test_defer_without_packet(self):
        r = self.runit(not_before=self.now + timedelta(seconds=1))
        self.assertEqual(r.outcome, 'defer')
        self.assertIsNone(r.packet_preview)

    def test_cycle_stale_deadline_and_cycle_future_skip(self):
        r = self.runit(deadline=self.now - timedelta(seconds=1))
        self.assertEqual(r.outcome, 'skip')
        self.assertIsNone(r.packet_preview)

    def test_normalizer_stale_and_large_future_are_validation_errors(self):
        for offset in (timedelta(minutes=-11), timedelta(seconds=61)):
            self.devices[0]['lastData']['dateutc'] = int((self.now + offset).timestamp()*1000)
            r = self.runit()
            self.assertEqual(r.outcome, 'validation_error')
            self.assertIsNone(r.packet_preview)
        self.devices[0]['lastData']['dateutc'] = int((self.now + timedelta(seconds=1)).timestamp()*1000)
        r = self.runit()
        self.assertEqual(r.outcome, 'skip')
        self.assertIsNone(r.packet_preview)

    def test_malformed_missing_and_rejected_are_sanitized(self):
        for devices in (None, [], [{'macAddress': self.mac}],
                        [{'macAddress': self.mac, 'lastData': {'dateutc': 'secret'}}]):
            r = run_synthetic_cycle(devices, mac_address=self.mac, now=self.now)
            self.assertEqual(r.outcome, 'validation_error')
            self.assertIsNone(r.packet_preview)
            self.assertNotIn('secret', r.reason)


if __name__ == '__main__':
    unittest.main()
