from datetime import datetime, timedelta, timezone
import unittest
from cwop.core import ValidationError, TransmissionDisabled, transmit
from cwop.dry_run import dry_run
from cwop.provenance import Coverage, Measurement

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
RAW = {'dateutc': int(NOW.timestamp()*1000), 'tempf': 70, 'humidity': 50}


def rain(value=0, *, start=None, end=NOW):
    start = start or end-timedelta(hours=1)
    return Measurement('rain_last_60m_in', value, 'inch', 'accumulation_60m', end,
                       coverage=(Coverage(start, end),))


class DryRunTests(unittest.TestCase):
    def test_golden_end_to_end_preview(self):
        result = dry_run(RAW, (rain(.12),), now=NOW)
        self.assertEqual(result.mode, 'OFFLINE_SYNTHETIC_NO_TRANSMIT')
        self.assertEqual(result.packet_preview,
            'TEST01>APRS,TCPXX*:/020304z0000.00N/00000.00E_.../...g...t070r012h50')
        self.assertEqual(result.omitted_fields, ())

    def test_stale_observation_rejected(self):
        old = NOW-timedelta(minutes=11)
        raw = {'dateutc': int(old.timestamp()*1000), 'tempf':70}
        with self.assertRaises(ValidationError):
            dry_run(raw, (), now=NOW)

    def test_incomplete_window_is_omitted_and_packet_has_no_rain(self):
        item = rain(.4, start=NOW-timedelta(minutes=59))
        result = dry_run(RAW, (item,), now=NOW)
        self.assertNotIn('r', result.packet_preview.split('_', 1)[1])
        self.assertEqual(result.omitted_fields, ('rain_last_60m_in',))

    def test_duplicate_measurement_rejected(self):
        with self.assertRaises(ValidationError):
            dry_run(RAW, (rain(), rain()), now=NOW)

    def test_malformed_measurement_rejected(self):
        malformed = Measurement('rain_last_60m_in', float('nan'), 'inch',
                                'accumulation_60m', NOW,
                                coverage=(Coverage(NOW-timedelta(hours=1), NOW),))
        with self.assertRaises(ValidationError):
            dry_run(RAW, (malformed,), now=NOW)

    def test_timestamp_mismatch_rejected(self):
        item = rain(end=NOW-timedelta(seconds=1))
        with self.assertRaises(ValidationError):
            dry_run(RAW, (item,), now=NOW)

    def test_non_measurement_rejected(self):
        with self.assertRaises(ValidationError):
            dry_run(RAW, ('bad',), now=NOW)

    def test_conflicting_temp_evidence_rejected(self):
        temp = Measurement('temp_f', 71, 'degF', 'outdoor_temperature', NOW)
        with self.assertRaises(ValidationError):
            dry_run(RAW, (temp,), now=NOW)

    def test_live_station_values_rejected(self):
        with self.assertRaises(ValidationError):
            dry_run(RAW, (), now=NOW, station_id='REAL-STATION-ID')
        with self.assertRaises(ValidationError):
            dry_run(RAW, (), now=NOW, latitude=12.3)

    def test_no_transmit_option(self):
        result = dry_run(RAW, (), now=NOW)
        self.assertFalse(hasattr(result, 'send'))
        with self.assertRaises(TransmissionDisabled):
            transmit(result.packet_preview, enabled=True)


if __name__ == '__main__':
    unittest.main()
