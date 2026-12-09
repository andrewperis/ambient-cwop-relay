"""End-to-end offline integration of config, injected response, and cycle."""
import json
import unittest
from datetime import datetime, timezone, timedelta

from cwop.configured_runner import run_configured_synthetic_cycle


class ConfiguredRunnerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        self.settings = {
            'station_id': 'OTHER9', 'ambient_mac': 'aa:bb:cc:dd:ee:ff',
            'latitude': 42, 'longitude': -71, 'max_age_seconds': 120,
            'request_timeout_seconds': 2.5,
        }
        self.body = json.dumps([{
            'macAddress': 'AA:BB:CC:DD:EE:FF',
            'lastData': {'dateutc': int(self.now.timestamp() * 1000), 'tempf': 72},
        }]).encode()

    def test_configured_cycle_is_bounded_and_preview_identity_stays_fixed(self):
        calls = []
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (calls.append(kwargs) or (200, self.body)), now=self.now,
            monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'preview')
        self.assertIn('TEST01>APRS', result.packet_preview)
        self.assertNotIn('OTHER9', result.packet_preview)
        self.assertIn('0000.00N/00000.00E', result.packet_preview)
        self.assertEqual(calls, [{'timeout': 2.5}])

    def test_configured_max_age_and_duplicate_state_fail_closed(self):
        stale = dict(self.settings, max_age_seconds=30)
        result = run_configured_synthetic_cycle(
            stale, lambda **kwargs: (200, self.body), now=self.now + timedelta(seconds=31))
        self.assertEqual(result.outcome, 'skip')
        self.assertIsNone(result.packet_preview)
        duplicate = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body), now=self.now,
            last_successful_observed_at=self.now)
        self.assertEqual(duplicate.outcome, 'skip')
        self.assertIsNone(duplicate.packet_preview)

    def test_sanitizes_transport_and_configuration_failures_end_to_end(self):
        secret = 'sentinel-private-api-key'
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (_ for _ in ()).throw(RuntimeError(secret)), now=self.now)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertNotIn(secret, repr(result))
        bad = dict(self.settings, api_key=secret)
        result = run_configured_synthetic_cycle(bad, lambda **kwargs: (200, self.body), now=self.now)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertNotIn(secret, repr(result))
        malformed = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, secret.encode()), now=self.now)
        self.assertEqual(malformed.outcome, 'validation_error')
        self.assertNotIn(secret, repr(malformed))

    def test_defer_does_not_leak_packet(self):
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body), now=self.now,
            not_before=self.now + timedelta(seconds=1))
        self.assertEqual(result.outcome, 'defer')
        self.assertIsNone(result.packet_preview)

    def test_configured_stream_uses_injected_chunk_reader(self):
        ticks = iter([0.0] * 20)
        chunks = iter([self.body[:12], self.body[12:], b''])
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (200, lambda **rk: next(chunks)), now=self.now,
            monotonic_clock=lambda: next(ticks))
        self.assertEqual(result.outcome, 'preview')
        self.assertIn('TEST01>APRS', result.packet_preview)

    def test_configured_stream_retries_timeout(self):
        calls = []
        ticks = iter([0.0] * 40)
        def transport(**kw):
            calls.append(kw['timeout'])
            if len(calls) == 1:
                raise TimeoutError('secret timeout detail')
            chunks = iter([self.body, b''])
            return 200, lambda **rk: next(chunks)
        result = run_configured_synthetic_cycle(
            self.settings, transport, now=self.now, monotonic_clock=lambda: next(ticks))
        self.assertEqual(result.outcome, 'preview')
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(calls[1], calls[0])

    def test_configured_stream_rejects_oversize_without_preview(self):
        ticks = iter([0.0] * 20)
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (200, lambda **rk: b'x' * 8), now=self.now,
            max_bytes=4, monotonic_clock=lambda: next(ticks))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertIsNone(result.packet_preview)

    def test_configured_stream_timeout_is_sanitized(self):
        class Clock:
            now = 0.0
            def __call__(self): return self.now
        clock = Clock()
        def read(**kw):
            clock.now = 3.0
            return self.body
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (200, read), now=self.now,
            monotonic_clock=clock)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertNotIn(self.body.decode(), repr(result))

    def test_shared_clock_rejects_decreasing_sample_before_transport(self):
        samples = iter([10.0, 0.0, 0.0])
        called = []
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (called.append(True) or (200, self.body)),
            now=self.now, monotonic_clock=lambda: next(samples))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertEqual(called, [])

    def test_shared_clock_rejects_nan_before_legacy_bytes_transport(self):
        samples = iter([0.0, float('nan')])
        called = []
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (called.append(True) or (200, self.body)),
            now=self.now, monotonic_clock=lambda: next(samples))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertEqual(called, [])

    def test_legacy_bytes_response_returned_after_shared_deadline_is_rejected(self):
        samples = iter([0.0, 0.0, 3.0])
        calls = []
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kw: (calls.append(kw) or (200, self.body)), now=self.now,
            monotonic_clock=lambda: next(samples))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertEqual(len(calls), 1)
        self.assertIsNone(result.packet_preview)

    def test_decreasing_clock_across_timeout_retry_fails_closed(self):
        samples = iter([0.0, 1.0, 0.5])
        calls = []
        def transport(**kw):
            calls.append(kw['timeout'])
            raise TimeoutError('private')
        result = run_configured_synthetic_cycle(
            self.settings, transport, now=self.now,
            monotonic_clock=lambda: next(samples))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertEqual(len(calls), 1)

    def test_retry_timeout_never_exceeds_configured_timeout_due_to_rounding(self):
        settings = dict(self.settings, request_timeout_seconds=10.0)
        # Binary floating-point gives (6.1 + 10.0) - 6.1 ==
        # 10.000000000000002, so an unclamped retry exceeds its configured cap.
        calls = []
        def transport(*, timeout):
            calls.append(timeout)
            return (503, b'') if len(calls) == 1 else (200, self.body)
        result = run_configured_synthetic_cycle(
            settings, transport, now=self.now, monotonic_clock=lambda: 6.1)
        self.assertEqual(result.outcome, 'preview')
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(value <= 10.0 for value in calls))

    def test_deadline_is_rechecked_before_first_transport_open(self):
        settings = dict(self.settings, request_timeout_seconds=2.5)
        samples = iter([0.0, 3.0])
        calls = []
        result = run_configured_synthetic_cycle(
            settings, lambda **kw: (calls.append(kw) or (200, self.body)),
            now=self.now, monotonic_clock=lambda: next(samples))
        self.assertEqual(result.outcome, 'validation_error')
        self.assertEqual(calls, [])


    def test_observation_expiring_during_fetch_is_rejected_before_preview(self):
        stale = dict(self.settings, max_age_seconds=30)
        later = self.now + timedelta(seconds=31)
        result = run_configured_synthetic_cycle(
            stale, lambda **kwargs: (200, self.body), now=self.now,
            utc_clock=lambda: later, monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'skip')
        self.assertEqual(result.reason, 'observation_too_old')
        self.assertIsNone(result.packet_preview)

    def test_observation_still_fresh_after_fetch_keeps_observed_timestamp(self):
        later = self.now + timedelta(seconds=90)
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body), now=self.now,
            utc_clock=lambda: later, monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'preview')
        self.assertIn(self.now.strftime('%d%H%Mz'), result.packet_preview)
        self.assertNotIn(later.strftime('%d%H%Mz'), result.packet_preview)



    def test_backward_utc_recheck_fails_closed(self):
        earlier = self.now - timedelta(seconds=1)
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body), now=self.now,
            utc_clock=lambda: earlier, monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertIsNone(result.packet_preview)

    def test_utc_recheck_clock_exception_fails_closed(self):
        def broken_clock():
            raise RuntimeError('private clock detail')
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body), now=self.now,
            utc_clock=broken_clock, monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertNotIn('private clock detail', repr(result))
        self.assertIsNone(result.packet_preview)

    def test_invalid_or_naive_utc_timestamps_fail_closed(self):
        invalid_rechecks = ('not-a-datetime', self.now.replace(tzinfo=None))
        for bad_time in invalid_rechecks:
            with self.subTest(bad_time=bad_time):
                result = run_configured_synthetic_cycle(
                    self.settings, lambda **kwargs: (200, self.body), now=self.now,
                    utc_clock=lambda: bad_time, monotonic_clock=lambda: 0.0)
                self.assertEqual(result.outcome, 'validation_error')
                self.assertIsNone(result.packet_preview)
        result = run_configured_synthetic_cycle(
            self.settings, lambda **kwargs: (200, self.body),
            now=self.now.replace(tzinfo=None), monotonic_clock=lambda: 0.0)
        self.assertEqual(result.outcome, 'validation_error')
        self.assertIsNone(result.packet_preview)

if __name__ == '__main__':
    unittest.main()
