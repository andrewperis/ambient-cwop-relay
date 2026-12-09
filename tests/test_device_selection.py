from datetime import datetime, timezone, timedelta
import unittest

from cwop.core import ValidationError, TransmissionDisabled, transmit
from cwop.device_selection import select_ambient_last_data, select_ambient_rest_last_data

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
FRESH = int(NOW.timestamp() * 1000)


class DeviceSelectionTests(unittest.TestCase):
    def test_rest_selects_only_configured_mac_and_discards_metadata(self):
        devices = [
            {'macAddress': 'AA:BB:CC:DD:EE:01', 'info': {'name': 'PRIVATE'},
             'dateutc': 2, 'deviceId': 'ignored', 'lastData': {'dateutc': FRESH, 'tempf': 42.5}},
            {'macAddress': 'aa:bb:cc:dd:ee:02', 'lastData': {'dateutc': FRESH, 'tempf': 90}},
        ]
        result = select_ambient_rest_last_data(devices, mac_address='aa:bb:cc:dd:ee:01', now=NOW)
        self.assertEqual(result.observation.temp_f, 42.5)
        self.assertNotIn('PRIVATE', repr(result))

    def test_rest_rejects_bad_or_missing_mac_and_ignores_other_identity_fields(self):
        self.assertRaisesRegex(ValidationError, 'MAC', select_ambient_rest_last_data,
                               [{'deviceId': 'AA:BB:CC:DD:EE:01', 'lastData': {'dateutc': FRESH, 'tempf': 1}}],
                               mac_address='AA:BB:CC:DD:EE:01', now=NOW)
        for mac in ('aabbccddeeff', 'AA-BB-CC-DD-EE-FF', 'AA:BB:CC:DD:EE:GG', ''):
            with self.subTest(mac=mac), self.assertRaises(ValidationError):
                select_ambient_rest_last_data([], mac_address=mac, now=NOW)

    def test_rest_rejects_casefold_duplicates_malformed_records_and_stale_data_redacted(self):
        a = {'macAddress': 'AA:BB:CC:DD:EE:FF', 'lastData': {'dateutc': FRESH, 'tempf': 1}}
        b = {'macAddress': 'aa:bb:cc:dd:ee:ff', 'lastData': {'dateutc': FRESH, 'tempf': 2}}
        with self.assertRaisesRegex(ValidationError, 'duplicate'):
            select_ambient_rest_last_data([a, b], mac_address=a['macAddress'], now=NOW)
        for devices in ([{'macAddress': 'private-malformed', 'lastData': {}}],
                        [{'macAddress': a['macAddress'], 'lastData': {'dateutc': FRESH - 601_000, 'tempf': 1}}]):
            with self.subTest(devices=devices), self.assertRaises(ValidationError) as caught:
                select_ambient_rest_last_data(devices, mac_address=a['macAddress'], now=NOW)
            self.assertNotIn(repr(devices), str(caught.exception))

    def test_selects_explicit_synthetic_id_and_discards_metadata(self):
        devices = [
            {'deviceId': 'synthetic-a', 'name': 'PRIVATE A', 'latitude': 55,
             'longitude': 66, 'metadata': {'secret': 'discard'},
             'lastData': {'dateutc': FRESH, 'tempf': 42.5, 'humidity': 50}},
            {'deviceId': 'synthetic-b', 'name': 'PRIVATE B',
             'lastData': {'dateutc': FRESH, 'tempf': 90, 'humidity': 30}},
        ]
        result = select_ambient_last_data(devices, device_id='synthetic-a', now=NOW)
        self.assertEqual(result.observation.temp_f, 42.5)
        self.assertNotIn('PRIVATE', repr(result))
        self.assertNotIn('secret', repr(result))

    def test_empty_and_missing_selection_rejected_without_identity_inference(self):
        for devices in ([], [{'macAddress': 'synthetic-a', 'lastData': {'dateutc': FRESH, 'tempf': 1}}]):
            with self.subTest(devices=devices), self.assertRaisesRegex(ValidationError, 'not found'):
                select_ambient_last_data(devices, device_id='synthetic-a', now=NOW)

    def test_duplicate_rejected(self):
        record = {'deviceId': 'synthetic-a', 'lastData': {'dateutc': FRESH, 'tempf': 1}}
        with self.assertRaisesRegex(ValidationError, 'ambiguous'):
            select_ambient_last_data([record, record], device_id='synthetic-a', now=NOW)

    def test_malformed_inputs_rejected_redacted(self):
        cases = [
            (['raw-private-value'], 'synthetic-a'),
            ([None], 'synthetic-a'),
            ([{'deviceId': 'synthetic-a', 'lastData': None}], 'synthetic-a'),
        ]
        with self.assertRaises(ValidationError):
            select_ambient_last_data([], device_id='', now=NOW)
        for devices, ident in cases:
            with self.subTest(devices=devices), self.assertRaises(ValidationError) as caught:
                select_ambient_last_data(devices, device_id=ident, now=NOW)
            self.assertNotIn(repr(devices), str(caught.exception))

    def test_missing_or_stale_last_data_rejected(self):
        for payload in ({}, {'dateutc': FRESH - 601_000, 'tempf': 42}):
            with self.subTest(payload=payload), self.assertRaises(ValidationError) as caught:
                select_ambient_last_data([{'deviceId': 'x', 'lastData': payload}], device_id='x', now=NOW)
            self.assertNotIn(repr(payload), str(caught.exception))

    def test_selection_does_not_enable_transmission(self):
        select_ambient_last_data([{'deviceId': 'x', 'lastData': {'dateutc': FRESH, 'tempf': 42}}], device_id='x', now=NOW)
        with self.assertRaises(TransmissionDisabled):
            transmit('synthetic')


if __name__ == '__main__':
    unittest.main()
