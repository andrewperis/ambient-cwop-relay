from datetime import datetime, timedelta, timezone
import unittest
from cwop.core import ValidationError, TransmissionDisabled, transmit
from cwop.cycle import decide_cycle

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)


class CycleTests(unittest.TestCase):
    def test_preview_and_exact_age_boundary(self):
        self.assertEqual(decide_cycle(observed_at=NOW-timedelta(minutes=10), now=NOW).action, 'preview')

    def test_stale_just_beyond_age(self):
        self.assertEqual(decide_cycle(observed_at=NOW-timedelta(minutes=10, microseconds=1), now=NOW).action, 'stale')

    def test_future_fails_closed(self):
        self.assertEqual(decide_cycle(observed_at=NOW+timedelta(microseconds=1), now=NOW).reason, 'future_observation')

    def test_duplicate_and_older(self):
        for observed in (NOW, NOW-timedelta(seconds=1)):
            self.assertEqual(decide_cycle(observed_at=observed, now=NOW,
                last_successful_observed_at=NOW).action, 'duplicate')

    def test_newer_timestamp_previews(self):
        self.assertEqual(decide_cycle(observed_at=NOW, now=NOW,
            last_successful_observed_at=NOW-timedelta(seconds=1)).action, 'preview')

    def test_throttle_boundaries(self):
        start, end = NOW+timedelta(seconds=5), NOW+timedelta(seconds=10)
        self.assertEqual(decide_cycle(observed_at=NOW, now=start, not_before=start, deadline=end).action, 'preview')
        self.assertEqual(decide_cycle(observed_at=NOW, now=start-timedelta(microseconds=1), not_before=start).action, 'defer')

    def test_deadline_boundary_and_expiration(self):
        end = NOW+timedelta(seconds=5)
        self.assertEqual(decide_cycle(observed_at=NOW, now=end, deadline=end).action, 'preview')
        self.assertEqual(decide_cycle(observed_at=NOW, now=end+timedelta(microseconds=1), deadline=end).action, 'stale')

    def test_invalid_and_inconsistent_times_rejected(self):
        for kwargs in (
            {'observed_at': NOW.replace(tzinfo=None), 'now': NOW},
            {'observed_at': NOW, 'now': NOW, 'max_age': timedelta(seconds=-1)},
            {'observed_at': NOW, 'now': NOW, 'not_before': NOW+timedelta(seconds=1), 'deadline': NOW},
            {'observed_at': NOW, 'now': NOW, 'last_successful_observed_at': 'invalid'},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                decide_cycle(**kwargs)

    def test_no_transmit_remains_unconditional(self):
        self.assertEqual(decide_cycle(observed_at=NOW, now=NOW).action, 'preview')
        with self.assertRaises(TransmissionDisabled):
            transmit('synthetic', enabled=True)


if __name__ == '__main__':
    unittest.main()
