"""WS-2000 model-specific preview; all input is synthetic and no network is used."""
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from cwop.ambient_ws2000 import INHG_TO_HPA, altimeter_hpa, normalize_ws2000, preview_normalizer
from cwop.config_validation import validate_settings
from cwop.core import ValidationError, format_packet
from cwop.integrated_dry_run import _read_ambient, _read_preview_ambient

NOW = datetime(2026, 1, 2, 17, 0, tzinfo=timezone.utc)
ZONE = ZoneInfo('America/New_York')
MAC = '00:11:22:33:44:55'
PROFILE = {'CWOP_PREVIEW_AMBIENT_PROFILE': 'ws2000'}


def raw(at=NOW, **kw):
    return dict(dateutc=int(at.timestamp()*1000), tempf=72, humidity=55) | kw


class WeatherPreviewTests(unittest.TestCase):
    def test_inch_totals_and_zero_map_to_correct_aprs_fields(self):
        obs = normalize_ws2000(raw(hourlyrainin=0, dailyrainin=.12,
                                   tz=ZONE.key, **{'24hourrainin': .25}), now=NOW,
                               local_reset_zone=ZONE).observation
        packet = format_packet(obs, now=NOW, station_id='TEST01', latitude=0, longitude=0)
        self.assertTrue(packet.endswith('_.../...g...t072r000p025P012h55'))

    def test_gaps_implausible_or_non_numeric_optionals_are_omitted(self):
        for first, last in ((.4, .3), (False, '0.8'), (-.01, float('nan')), (10, 999)):
            with self.subTest(first=first,last=last):
                result = normalize_ws2000(raw(hourlyrainin=first,
                                              **{'24hourrainin': last}), now=NOW)
                self.assertIsNone(result.observation.rain_last_60m_in)
                self.assertIsNone(result.observation.rain_rolling_24h_in)
                self.assertEqual(result.observation.temp_f, 72)
                self.assertIn('hourlyrainin', result.omitted)

    def test_daily_uses_confirmed_zone_and_excludes_midnight_transition(self):
        for zone, reported, at in ((None, ZONE.key, NOW), (ZONE, 'UTC', NOW),
                                   (ZONE, None, NOW),
                                   (ZONE, ZONE.key, NOW.replace(hour=5, minute=1))):
            value = normalize_ws2000(raw(at, tz=reported, dailyrainin=.15), now=at,
                                     local_reset_zone=zone)
            self.assertIsNone(value.observation.rain_since_local_midnight_in)
        summer = NOW.replace(month=7, hour=4, minute=2)
        result = normalize_ws2000(raw(summer, tz=ZONE.key, dailyrainin=0), now=summer,
                                 local_reset_zone=ZONE)
        self.assertEqual(result.observation.rain_since_local_midnight_in, 0)

    def test_nws_reference_altimeter_uses_absolute_pressure_not_relative(self):
        # NWS altimetry example: 26.00 inHg at 4,964 ft gives 31.15 inHg.
        height = 4964 * 0.3048
        self.assertAlmostEqual(altimeter_hpa(26, height)/INHG_TO_HPA, 31.15, delta=.02)
        fixture = raw(baromabsin=26, baromrelin=31.01)
        self.assertIsNone(normalize_ws2000(fixture, now=NOW).observation.altimeter_hpa)
        corrected = normalize_ws2000(fixture, now=NOW, elevation_m=height)
        self.assertIn('baromrelin', corrected.omitted)
        self.assertNotIn('baromabsin', corrected.omitted)
        self.assertAlmostEqual(corrected.observation.altimeter_hpa/INHG_TO_HPA, 31.15, delta=.02)
        self.assertIsNone(normalize_ws2000(raw(baromrelin=29.9), now=NOW,
                                           elevation_m=height).observation.altimeter_hpa)

    def test_wind_snapshot_and_unqualified_optional_sensors_remain_omitted(self):
        fixture = raw(windspeedmph=9, winddir=220, winddir_avg2m=190,
                      windspdmph_avg2m=23, windgustmph=25, windgustmph_interval=26,
                      solarradiation=170, uv=3)
        result = normalize_ws2000(fixture, now=NOW)
        self.assertIsNone(result.observation.wind_direction_1m_deg)
        self.assertIsNone(result.observation.wind_speed_1m_mph)
        self.assertIsNone(result.observation.gust_peak_5m_mph)
        self.assertIn('windgustmph_interval', result.omitted)
        self.assertIn('solarradiation', result.omitted)

    def test_explicit_profile_and_invalid_calibration_fail_closed(self):
        self.assertIsNone(preview_normalizer({}))
        for opts in ({'CWOP_WS2000_SENSOR_ELEVATION_M': '17'},
                     PROFILE | {'CWOP_WS2000_SENSOR_ELEVATION_M': 'nan'},
                     PROFILE | {'CWOP_WS2000_SENSOR_ELEVATION_M': 'inf'},
                     PROFILE | {'CWOP_WS2000_DAILY_RESET_LOCAL': '07:00',
                                'CWOP_WS2000_TIMEZONE': ZONE.key},
                     PROFILE | {'CWOP_WS2000_DAILY_RESET_LOCAL': '00:00',
                                'CWOP_WS2000_TIMEZONE': '../../secrets'}):
            with self.subTest(opts=opts), self.assertRaises(ValidationError):
                preview_normalizer(opts)

    def test_preview_hook_reads_the_pinned_device_and_standard_path_stays_baseline(self):
        settings = validate_settings(dict(station_id='TEST01', ambient_mac=MAC,
                                          latitude=0, longitude=0, max_age_seconds=600,
                                          request_timeout_seconds=2))
        packet = json.dumps([dict(macAddress='00:11:22:33:44:00',
                                  lastData=raw(hourlyrainin=8)),
                             dict(macAddress=MAC, lastData=raw(hourlyrainin=.2))]).encode()
        with patch('cwop.ambient_preflight.load_ambient_credentials'), \
             patch('cwop.ambient_https.make_ambient_https_transport',
                   return_value=lambda *, timeout: (200, packet)), \
             patch('socket.socket', side_effect=AssertionError('network attempted')):
            extended = _read_preview_ambient(settings, environ=PROFILE, utc_clock=lambda: NOW)
            baseline = _read_ambient(settings, environ=PROFILE, utc_clock=lambda: NOW)
        self.assertEqual(extended.observation.rain_last_60m_in, .2)
        self.assertIsNone(baseline.observation.rain_last_60m_in)
