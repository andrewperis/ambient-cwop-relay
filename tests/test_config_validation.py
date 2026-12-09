"""Synthetic-only boundary tests for explicit settings validation."""
import unittest

from cwop.config_validation import validate_settings
from cwop.core import ValidationError, Observation, format_packet
from cwop.ambient_rest import fetch_ambient_observation
from datetime import datetime, timezone
import json


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.valid = {
            "station_id": "TEST12",
            "ambient_mac": "aa:bb:cc:dd:ee:ff",
            "latitude": 42.0,
            "longitude": -71.0,
            "max_age_seconds": 600,
            "request_timeout_seconds": 0.1,
        }

    def test_accepts_explicit_settings_and_normalizes_mac(self):
        settings = validate_settings(self.valid)
        self.assertEqual(settings.station_id, "TEST12")
        self.assertEqual(settings.ambient_mac, "aa:bb:cc:dd:ee:ff")
        self.assertEqual(settings.max_age_seconds, 600.0)
        self.assertEqual(validate_settings({**self.valid, "request_timeout_seconds": 10}).request_timeout_seconds, 10.0)

    def test_missing_or_extra_keys_rejected_without_echo(self):
        for values in ({}, {**self.valid, "api_key": "sentinel-secret"}):
            with self.subTest(values=values), self.assertRaises(ValidationError) as caught:
                validate_settings(values)
            self.assertNotIn("sentinel-secret", str(caught.exception))

    def test_rejects_missing_or_malformed_explicit_identities(self):
        for field, value in (("station_id", ""), ("station_id", "guess"), ("station_id", "TEST123"),
                             ("ambient_mac", "unknown")):
            invalid = dict(self.valid)
            invalid[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                validate_settings(invalid)

    def test_numeric_limits_and_finiteness(self):
        bad = (
            ("latitude", -90.01), ("latitude", 90.01),
            ("longitude", -180.01), ("longitude", 180.01),
            ("max_age_seconds", 0), ("max_age_seconds", 600.1),
            ("request_timeout_seconds", 0.099), ("request_timeout_seconds", 10.1),
            ("latitude", float("nan")), ("longitude", float("inf")),
            ("max_age_seconds", True), ("request_timeout_seconds", "5"),
            ("latitude", 10**1000),
        )
        for field, value in bad:
            invalid = dict(self.valid)
            invalid[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                validate_settings(invalid)

    def test_validated_settings_interoperate_with_formatter_and_mock_fetch(self):
        settings = validate_settings({**self.valid, "request_timeout_seconds": 10})
        now = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        packet = format_packet(Observation(now, temp_f=72), now=now,
                               station_id=settings.station_id,
                               latitude=settings.latitude, longitude=settings.longitude)
        self.assertIn("TEST12>APRS", packet)
        data = json.dumps([{"macAddress": settings.ambient_mac,
                            "lastData": {"dateutc": int(now.timestamp() * 1000), "tempf": 72}}]).encode()
        calls = []
        result = fetch_ambient_observation(lambda **kw: (calls.append(kw) or (200, data)),
            mac_address=settings.ambient_mac, now=now, timeout=settings.request_timeout_seconds,
            clock=lambda: 0.0)
        self.assertEqual(result.observation.temp_f, 72)
        self.assertEqual(calls, [{"timeout": 10.0}])

    def test_numeric_endpoints_are_accepted(self):
        settings = validate_settings(self.valid)
        self.assertEqual((settings.latitude, settings.longitude), (42.0, -71.0))


if __name__ == "__main__":
    unittest.main()
