from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
from cwop.core import ValidationError, TransmissionDisabled, format_packet, transmit
from cwop.provenance import Coverage, Measurement, CONTRACTS, adapt_synthetic

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)


def measurement(field, value, *, end=NOW, seconds=None, **kwargs):
    unit, semantic, duration = CONTRACTS[field]
    span = seconds if seconds is not None else duration
    coverage = (Coverage(end-timedelta(seconds=span), end),) if isinstance(span, int) else ()
    return Measurement(field, value, unit, semantic, end, coverage=coverage, **kwargs)


class ProvenanceTests(unittest.TestCase):
    def adapt(self, *items, end=NOW, **kwargs):
        # Base observation keeps omissions observable without inventing values.
        return adapt_synthetic(end, (measurement('temp_f', 70, end=end),)+items,
                               now=end, **kwargs)

    def test_complete_windows_and_pressure_format(self):
        items = [measurement('humidity_pct', 50), measurement('wind_speed_1m_mph', 4),
                 measurement('wind_direction_1m_deg', 220), measurement('gust_peak_5m_mph', 8),
                 measurement('rain_last_60m_in', .1), measurement('rain_rolling_24h_in', .3),
                 measurement('rain_since_local_midnight_in', .2, seconds=3*3600+4*60),
                 measurement('altimeter_hpa', 1013.2)]
        result = self.adapt(*items)
        self.assertEqual(result.omitted, ())
        packet = format_packet(result.observation, now=NOW, station_id='TEST01', latitude=0, longitude=0)
        self.assertTrue(packet.endswith('_220/003g008t070r010p030P020h50b10132'))

    def test_contiguous_segments(self):
        item = measurement('rain_last_60m_in', .1)
        segments = (Coverage(NOW-timedelta(hours=1), NOW-timedelta(minutes=30)),
                    Coverage(NOW-timedelta(minutes=30), NOW))
        self.assertEqual(self.adapt(replace(item, coverage=segments)).omitted, ())

    def test_gap_overlap_duplicate_out_of_order_and_overshoot(self):
        start = NOW-timedelta(hours=1)
        mid = NOW-timedelta(minutes=30)
        cases = [(Coverage(start, mid), Coverage(mid+timedelta(seconds=1), NOW)),
                 (Coverage(start, mid), Coverage(mid-timedelta(seconds=1), NOW)),
                 (Coverage(start, NOW), Coverage(start, NOW)),
                 (Coverage(mid, NOW), Coverage(start, mid)),
                 (Coverage(start, NOW+timedelta(seconds=1)),),
                 (Coverage(start+timedelta(seconds=1), NOW),),
                 (Coverage(start, NOW-timedelta(seconds=1)),)]
        item = measurement('rain_last_60m_in', .1)
        for segments in cases:
            with self.subTest(segments=segments):
                result = self.adapt(replace(item, coverage=segments))
                self.assertIsNone(result.observation.rain_last_60m_in)
                self.assertEqual(result.omitted[0].reason, 'incomplete_or_overlapping_coverage')

    def test_reset_omits_even_zero(self):
        item = measurement('rain_rolling_24h_in', 0)
        result = self.adapt(replace(item, coverage=(replace(item.coverage[0], reset=True),)))
        self.assertIsNone(result.observation.rain_rolling_24h_in)
        self.assertEqual(result.omitted[0].reason, 'reset_in_window')

    def test_missing_and_invalid_intervals(self):
        item = measurement('gust_peak_5m_mph', 9)
        for segments, reason in [((), 'missing_coverage'),
                                 ((Coverage(NOW, NOW),), 'invalid_interval')]:
            self.assertEqual(self.adapt(replace(item, coverage=segments)).omitted[0].reason, reason)

    def test_wrong_windows_and_semantics(self):
        for field, semantic in [('wind_speed_1m_mph', 'mean_2m'),
                                ('gust_peak_5m_mph', 'peak_10m'),
                                ('rain_last_60m_in', 'rate_per_hour'),
                                ('rain_rolling_24h_in', 'daily_total'),
                                ('altimeter_hpa', 'relative_pressure'),
                                ('altimeter_hpa', 'sea_level_pressure'),
                                ('altimeter_hpa', 'station_pressure')]:
            with self.subTest(field=field, semantic=semantic):
                result = self.adapt(replace(measurement(field, 1), semantic=semantic))
                self.assertEqual(result.omitted[0].reason, 'unsupported_unit_or_semantic')

    def test_units_not_converted(self):
        result = self.adapt(replace(measurement('altimeter_hpa', 30), unit='inHg'))
        self.assertIsNone(result.observation.altimeter_hpa)

    def test_raw_ambient_key_not_accepted(self):
        item = Measurement('baromrelin', 30, 'inHg', 'relative_pressure', NOW)
        self.assertEqual(self.adapt(item).omitted[0].reason, 'unsupported_field')

    def test_all_unsupported_rejected(self):
        with self.assertRaises(ValidationError):
            adapt_synthetic(NOW, (Measurement('hourlyrainin', 0, 'in/hr', 'rate', NOW),), now=NOW)

    def test_allow_empty_still_checks_stale_and_future_timestamps(self):
        omitted = (Measurement('hourlyrainin', 0, 'in/hr', 'rate', NOW),)
        for end in (NOW-timedelta(minutes=11), NOW+timedelta(seconds=61)):
            with self.subTest(end=end), self.assertRaises(ValidationError):
                adapt_synthetic(end, omitted, now=NOW, allow_empty=True)

    def test_measurement_time_must_match(self):
        item = replace(measurement('humidity_pct', 50), measured_at=NOW-timedelta(seconds=1))
        self.assertEqual(self.adapt(item).omitted[0].reason, 'measurement_time_mismatch')

    def test_synthetic_boundary(self):
        for updates in [{'origin':'live'}, {'source_id':'unconfirmed-device'}]:
            with self.subTest(updates=updates), self.assertRaises(ValidationError):
                self.adapt(replace(measurement('humidity_pct', 50), **updates))

    def test_direction_requires_matching_speed_coverage(self):
        direction = measurement('wind_direction_1m_deg', 220)
        self.assertEqual(self.adapt(direction).omitted[0].reason, 'unpaired_wind_coverage')
        speed = measurement('wind_speed_1m_mph', 4)
        split = (Coverage(NOW-timedelta(minutes=1), NOW-timedelta(seconds=30)),
                 Coverage(NOW-timedelta(seconds=30), NOW))
        result = self.adapt(direction, replace(speed, coverage=split))
        self.assertIsNone(result.observation.wind_direction_1m_deg)
        self.assertEqual(result.observation.wind_speed_1m_mph, 4)

    def test_verified_zero_not_missing(self):
        result = self.adapt(measurement('rain_last_60m_in', 0))
        self.assertEqual(result.observation.rain_last_60m_in, 0)

    def test_spring_and_fall_midnight_use_actual_elapsed_time(self):
        for end, elapsed in [(datetime(2026,3,9,3,tzinfo=timezone.utc), 22*3600),
                             (datetime(2026,11,2,4,tzinfo=timezone.utc), 24*3600)]:
            with self.subTest(end=end):
                item = measurement('rain_since_local_midnight_in', .2, end=end, seconds=elapsed)
                self.assertEqual(self.adapt(item, end=end, timezone_name='America/New_York').omitted, ())
                wrong = replace(item, coverage=(Coverage(end-timedelta(hours=23), end),))
                self.assertIsNone(self.adapt(wrong, end=end, timezone_name='America/New_York').observation.rain_since_local_midnight_in)

    def test_midnight_empty_window_omitted(self):
        end = datetime(2026,1,2,tzinfo=timezone.utc)
        result = self.adapt(measurement('rain_since_local_midnight_in', 0, end=end), end=end)
        self.assertEqual(result.omitted[0].reason, 'empty_window')

    def test_invalid_timezone(self):
        with self.assertRaises(ValidationError):
            self.adapt(timezone_name='Not/A_Zone')

    def test_duplicate_and_bad_evidence_rejected(self):
        with self.assertRaises(ValidationError):
            self.adapt(measurement('temp_f', 70))
        with self.assertRaises(ValidationError):
            self.adapt(replace(measurement('gust_peak_5m_mph', 2), coverage=('bad',)))

    def test_stale_naive_and_invalid_values_rejected(self):
        for end, now in [(NOW-timedelta(seconds=601), NOW), (NOW+timedelta(seconds=61), NOW),
                         (NOW.replace(tzinfo=None), NOW)]:
            with self.subTest(end=end), self.assertRaises(ValidationError):
                adapt_synthetic(end, (measurement('temp_f',70,end=end),), now=now)
        with self.assertRaises(ValidationError):
            self.adapt(measurement('humidity_pct', float('nan')))

    def test_no_network_and_no_transmission(self):
        with patch('socket.socket', side_effect=AssertionError('network attempted')):
            self.adapt(measurement('altimeter_hpa', 1013.2))
            with self.assertRaises(TransmissionDisabled):
                transmit('synthetic', enabled=True)

    def test_bounded_inputs(self):
        with self.assertRaises(ValidationError):
            adapt_synthetic(NOW, (measurement('temp_f',70),)*33, now=NOW)
        item = measurement('gust_peak_5m_mph', 5)
        with self.assertRaises(ValidationError):
            self.adapt(replace(item, coverage=item.coverage*4097))


if __name__ == '__main__':
    unittest.main()
