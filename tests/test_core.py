import ast
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch
from cwop.core import (Observation, ValidationError, TransmissionDisabled,
                       normalize_ambient, format_packet, coordinate, transmit)

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)


class OfflineTests(unittest.TestCase):
    def packet(self, obs=None, **kwargs):
        args = dict(now=NOW, station_id='TEST01', latitude=0, longitude=0)
        args.update(kwargs)
        return format_packet(obs or Observation(NOW, temp_f=72.4), **args)

    def test_golden_missing_not_zero(self):
        self.assertEqual(self.packet(),
            'TEST01>APRS,TCPXX*:/020304z0000.00N/00000.00E_.../...g...t072')

    def test_all_verified_fields(self):
        obs = Observation(NOW, -7, 100, 220, 4, 5, .01, .78, .48, 1024.5)
        self.assertTrue(self.packet(obs).endswith('_220/003g005t-07r001p078P048h00b10245'))

    def test_positioned_mean_is_knots_but_gust_stays_mph(self):
        for mph, encoded in ((0, '000'), (23, '020'), (250, '217')):
            with self.subTest(mph=mph):
                obs = Observation(NOW, 70, wind_direction_1m_deg=220,
                                  wind_speed_1m_mph=mph, gust_peak_5m_mph=42)
                self.assertTrue(self.packet(obs).endswith(f'_220/{encoded}g042t070'))

    def test_observation_timestamp_not_execution_time(self):
        self.assertIn('/020259z', self.packet(Observation(NOW-timedelta(minutes=5), temp_f=70)))

    def test_ambient_safe_fields_only(self):
        raw = dict(dateutc=int(NOW.timestamp()*1000), tempf=72, humidity=55,
                   baromrelin=30, baromabsin=29, windspeedmph=8, windgustmph=10,
                   windspdmph_avg2m=7, hourlyrainin=.3, dailyrainin=.4, **{'24hourrainin': .5})
        result = normalize_ambient(raw, now=NOW)
        self.assertEqual(result.observation, Observation(NOW, 72, 55))
        self.assertEqual(len(result.omitted), 8)
        self.assertNotIn('b', self.packet(result.observation).split('_')[1])

    def test_zero_is_preserved_for_temperature_and_rain(self):
        self.assertTrue(self.packet(Observation(NOW, 0, rain_last_60m_in=0)).endswith('t000r000'))

    def test_humidity_zero_not_encoded_as_saturation(self):
        with self.assertRaises(ValidationError):
            self.packet(Observation(NOW, 70, 0))

    def test_rounding(self):
        self.assertTrue(self.packet(Observation(NOW, 72.5, 99.5, rain_last_60m_in=.005)).endswith('t073r001h00'))

    def test_temperature_negative_width(self):
        self.assertTrue(self.packet(Observation(NOW, -99)).endswith('t-99'))

    def test_stale_and_future_rejected(self):
        for delta in [-601, 61]:
            with self.subTest(delta=delta), self.assertRaises(ValidationError):
                self.packet(Observation(NOW+timedelta(seconds=delta), temp_f=70))

    def test_freshness_edges(self):
        for delta in [-600, 60]:
            self.packet(Observation(NOW+timedelta(seconds=delta), temp_f=70))

    def test_naive_time_rejected(self):
        with self.assertRaises(ValidationError):
            self.packet(Observation(NOW.replace(tzinfo=None), temp_f=70))

    def test_invalid_numeric_values(self):
        for value in [True, '70', float('nan'), float('inf'), -100, 151, 10**1000]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.packet(Observation(NOW, value))

    def test_bad_optional_fields_fail_closed(self):
        for key, value in [('rain_last_60m_in', -1), ('rain_rolling_24h_in', 10),
                           ('altimeter_hpa', 1200), ('wind_speed_1m_mph', 300),
                           ('wind_direction_1m_deg', 361), ('gust_peak_5m_mph', True)]:
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.packet(replace(Observation(NOW, 70), **{key:value}))

    def test_empty_rejected(self):
        with self.assertRaises(ValidationError):
            self.packet(Observation(NOW))

    def test_bad_timestamp(self):
        for value in [None, True, '123', 1.5, 10**30]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                normalize_ambient({'dateutc':value, 'tempf':70}, now=NOW)

    def test_identity_not_inferred_from_wu(self):
        with self.assertRaises(ValidationError):
            self.packet(station_id='OPERATIONAL-ID')

    def test_injection_rejected(self):
        for value in ['TEST01\nuser x', 'test01', 'TEST01>APRS', 'REAL-STATION-ID\r']:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.packet(station_id=value)

    def test_coordinate_rounding_and_hemispheres(self):
        self.assertEqual(coordinate(12.999999, latitude=True), '1300.00N')
        self.assertEqual(coordinate(-180, latitude=False), '18000.00W')
        self.assertEqual(coordinate(90, latitude=True), '9000.00N')
        for value in [None, 91, float('nan')]:
            with self.assertRaises(ValidationError):
                coordinate(value, latitude=True)

    def test_north_and_direction_without_speed(self):
        self.assertIn('_360/003', self.packet(Observation(NOW, 70, wind_direction_1m_deg=0, wind_speed_1m_mph=4)))
        with self.assertRaises(ValidationError):
            self.packet(Observation(NOW, 70, wind_direction_1m_deg=30))

    def test_transport_always_disabled(self):
        with patch('socket.socket', side_effect=AssertionError('network attempted')):
            for flags in [{}, {'enabled':True}, {'dry_run':False}]:
                with self.subTest(flags=flags), self.assertRaises(TransmissionDisabled):
                    transmit('synthetic', **flags)

    def test_cli_runs_without_socket(self):
        from cwop.__main__ import main
        with patch('socket.socket', side_effect=AssertionError('network attempted')), patch('builtins.print') as output:
            main()
        self.assertIn('OFFLINE_SYNTHETIC_NO_TRANSMIT', output.call_args.args[0])

    def test_import_boundary_keeps_live_transport_isolated(self):
        synthetic_allowed = {'dataclasses','datetime','decimal','math','re','typing','json','time','core','zoneinfo','provenance','dry_run','runner','cycle','device_selection','ambient_rest','config_validation','configured_runner','bounded_transport'}
        file_additions = {
            'handoff.py': {'hashlib', 'attempts'},
            'ambient_preflight.py': {'collections.abc', 'os', 'ambient_preflight', 'ambient_https'},
            'ambient_https.py': {'http.client', 'ssl', 'urllib.parse', 'bounded_transport'},
            'ambient_preflight_cli.py': {'ambient_preflight'},
            'service.py': {'json', 'math', 'os', 'threading', 'time', 'ambient_preflight', 'integrated_dry_run'},
            'cloud_state.py': {'dataclasses', 'datetime', 'hashlib', 're', 'secrets', 'uuid', 'handoff', 'core', 'google.cloud'},
            'integrated_dry_run.py': {'dataclasses', 'datetime', 'hashlib', 'os', 're', 'time', 'cloud_state', 'config_validation', 'core', 'handoff', 'ambient_preflight', 'ambient_https', 'ambient_rest', 'ambient_ws2000'},
            'service_main.py': {'os', 're', 'sys'},
            'ambient_ws2000.py': {'functools'},
            'scheduled_weather.py': {'hashlib', 'os', 'commissioning', 'service', 'google.cloud', 'ambient_ws2000'},
            'commissioning.py': {'hashlib', 'hmac', 'socket', 'os', 'google.cloud', 'integrated_dry_run', 'ambient_ws2000'},
        }
        for path in Path('cwop').glob('*.py'):
            path_allowed = synthetic_allowed | file_additions.get(path.name, set())
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(alias.name in path_allowed for alias in node.names), path.name)
                elif isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module, path_allowed, path.name)

    def test_default_cli_does_not_import_opt_in_ambient_transport(self):
        import sys
        from cwop.__main__ import main
        with patch.dict(sys.modules, {'cwop.ambient_https': None}), \
             patch('socket.socket', side_effect=AssertionError('network attempted')), \
             patch('builtins.print') as output:
            main()
        self.assertIn('OFFLINE_SYNTHETIC_NO_TRANSMIT', output.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
