from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

from cwop import scheduled_weather as live
from cwop.commissioning import RainPressureScope, validate_settings
from cwop.core import Observation

PROJECT = 'demo-weather-relay'
SLOT = datetime(2026, 1, 2, 19, 25, tzinfo=timezone.utc)
NOW = SLOT + timedelta(seconds=12)
OBS = Observation(observed_at=SLOT, temp_f=72.1, humidity_pct=50,
                  rain_last_60m_in=.12, rain_since_local_midnight_in=.23,
                  rain_rolling_24h_in=.34, altimeter_hpa=1013.2,
                  wind_direction_1m_deg=180, wind_speed_1m_mph=10, gust_peak_5m_mph=14)
SETTINGS = validate_settings(dict(station_id='ZZ1234', ambient_mac='02:11:22:33:44:55',
                              latitude=0.25, longitude=-0.5,
                              max_age_seconds=180, request_timeout_seconds=3))
SCOPE = RainPressureScope('00:00', 'America/New_York', 15.0)
COMMISSIONED = SLOT - timedelta(minutes=10)
JOB = 'projects/demo-weather-relay/locations/us-central1/jobs/cwop-scheduled-weather'


class MemoryLedger:
    def __init__(self, barrier=None):
        self.version = 1
        self.lock = Lock()
        self.barrier = barrier
        self.row = dict(enabled=True, binding=live.binding(SETTINGS, SCOPE, project=PROJECT),
                        commissioning_received_observed_minute=COMMISSIONED,
                        last_observed_minute=COMMISSIONED, last_slot=COMMISSIONED,
                        last_start=COMMISSIONED)
        self.lose = None

    def read(self):
        with self.lock:
            v, r = self.version, dict(self.row)
        if self.barrier:
            self.barrier.wait(2)
        return v, r

    def commissioning_observed(self):
        return COMMISSIONED

    def write(self, version, fields):
        with self.lock:
            if version != self.version:
                raise ValueError('lost CAS')
            self.version += 1
            self.row.update(fields)
            if self.lose in fields:
                raise TimeoutError('committed but response lost')
            return self.version


class ScheduleTests(unittest.TestCase):
    def send(self, ledger, *, obs=OBS, fresh=NOW, slot=SLOT, fail=False, project=PROJECT):
        packets = []
        def sender(station, packet, before_weather):
            self.assertEqual(station, SETTINGS.station_id)
            before_weather()
            packets.append(packet)
            if fail:
                raise TimeoutError('ambiguous')
        result = live.run(settings=SETTINGS, project=project, scope=SCOPE, ledger=ledger, slot=slot,
                          reader=lambda: obs, sender=sender, clock=lambda: fresh)
        return result, packets

    def test_schedule_binding_is_project_specific(self):
        ledger = MemoryLedger()
        result, packets = self.send(ledger, project='another-weather-project')
        self.assertEqual((result.reason, packets), ('schedule_not_enabled', []))
        self.assertEqual(ledger.version, 1)

    def test_schedule_requires_valid_explicit_project_before_opening_ledger(self):
        flags = dict(CWOP_SCHEDULED_ENABLED='1', CWOP_SERVICE_ENABLED='0',
                     CWOP_DRY_RUN_ENABLED='0')
        with patch.object(live, 'Ledger') as ledger:
            for config in (flags, flags | {'CWOP_STATE_PROJECT': 'https://example.invalid/'}):
                self.assertEqual(live.invoke(config, SLOT).reason, 'schedule_not_enabled')
            ledger.assert_not_called()

    def test_wire_fields_and_replay(self):
        ledger = MemoryLedger()
        result, packets = self.send(ledger)
        self.assertEqual(result.outcome, 'submitted_unconfirmed')
        self.assertTrue(packets[0].endswith(b'_.../...g...t072r012p034P023h50b10132'))
        self.assertEqual(self.send(ledger)[0].reason, 'schedule_replay')
        delayed = SLOT + timedelta(minutes=5)
        r, ps = self.send(ledger, fresh=delayed, slot=delayed)
        self.assertEqual((r.reason, ps), ('observation_replay', []))

    def test_unknown_never_retries_observation(self):
        ledger = MemoryLedger()
        result, packets = self.send(ledger, fail=True)
        self.assertEqual((result.outcome, len(packets)), ('attempted_unknown', 1))
        self.assertEqual(self.send(ledger)[0].reason, 'schedule_replay')

    def test_no_send_on_lost_writes(self):
        for key in ('last_slot', 'last_observed_minute'):
            ledger = MemoryLedger()
            ledger.lose = key
            self.assertEqual(self.send(ledger)[1], [])
            self.assertEqual(self.send(ledger)[0].reason, 'schedule_replay')

    def test_simultaneous_invocations(self):
        ledger = MemoryLedger(Barrier(2))
        with ThreadPoolExecutor(2) as pool:
            out = list(pool.map(lambda _: self.send(ledger), range(2)))
        self.assertEqual(sum(len(ps) for _, ps in out), 1)

    def test_unbound_late_stale_and_missing_optional(self):
        ledger = MemoryLedger()
        ledger.row['commissioning_received_observed_minute'] -= timedelta(minutes=1)
        self.assertEqual(self.send(ledger)[0].reason, 'commissioning_receipt_not_bound')
        self.assertEqual(self.send(MemoryLedger(), fresh=SLOT + timedelta(minutes=2))[0].reason,
                         'schedule_outside_window')
        self.assertEqual(self.send(MemoryLedger(), obs=replace(OBS, observed_at=SLOT - timedelta(minutes=4)))[1], [])
        o = replace(OBS, rain_since_local_midnight_in=None, rain_rolling_24h_in=None)
        _, packets = self.send(MemoryLedger(), obs=o)
        self.assertTrue(packets[0].endswith(b't072r012h50b10132'))

    def test_optional_solar_format_and_invalid_fields(self):
        from cwop.ambient_ws2000 import live_normalizer
        config = dict(CWOP_PREVIEW_AMBIENT_PROFILE='ws2000')
        read = live_normalizer(config)
        raw = dict(dateutc=int(SLOT.timestamp()*1000), tempf=72, humidity=50, uv=8)
        for value, suffix in ((0, b'L000'), (706.8, b'L707'), (1000, b'l000'),
                               (1999, b'l999'), (None, b'h50'), (True,b'h50'), (2000,b'h50')):
            obs = read(raw | {'solarradiation': value}, now=NOW).observation
            packet = live.packet_for(obs, SETTINGS, NOW)
            self.assertTrue(packet.endswith(suffix), packet)
            with patch.object(live, '_dial_validated_packet') as dial:
                live.send_packet(SETTINGS.station_id, packet, before_weather=lambda: NOW)
                dial.assert_called_once()

    def test_native_wind_through_scheduled_slot_and_wire_guard(self):
        from cwop.ambient_ws2000 import live_normalizer
        from cwop.core import format_packet
        config = dict(CWOP_PREVIEW_AMBIENT_PROFILE='ws2000', CWOP_WS2000_NATIVE_WIND='1')
        raw = dict(dateutc=int(SLOT.timestamp()*1000), tempf=72, humidity=50, solarradiation=750,
                   winddir=156, windspeedmph=23, windgustmph=26.4, maxdailygust=43,
                   winddir_avg2m=43, windspdmph_avg2m=4, winddir_avg10m=330)
        read = live_normalizer(config, allow_native_wind=True)
        normalized = read(raw, now=NOW)
        obs = normalized.observation
        self.assertIsNone(obs.wind_speed_1m_mph)
        self.assertIsNone(obs.gust_peak_5m_mph)
        self.assertEqual(obs.station_native_wind.speed_mph, 23)
        self.assertIn('maxdailygust', normalized.omitted)
        self.assertNotIn('windgustmph', normalized.omitted)
        ledger = MemoryLedger()
        outcome, packets = self.send(ledger, obs=obs)
        self.assertEqual(outcome.outcome, 'submitted_unconfirmed')
        self.assertTrue(packets[0].endswith(b'_156/020g026t072h50L750'))
        self.assertEqual(self.send(ledger, obs=obs)[0].reason, 'schedule_replay')
        with patch.object(live, '_dial_validated_packet') as dial:
            live.send_packet(SETTINGS.station_id, packets[0], before_weather=lambda: NOW)
            for malformed in (b'_361/020g026', b'_156/218g026', b'_156/020g251', b'_.../...g026'):
                with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                    live.send_packet(SETTINGS.station_id,
                        packets[0].replace(b'_156/020g026', malformed), before_weather=lambda: NOW)
            dial.assert_called_once()
        self.assertIn('_.../...g...t072', format_packet(obs, now=NOW,
            station_id=SETTINGS.station_id, latitude=0.25, longitude=-0.5))
        self.assertIsNone(live_normalizer(config)(raw, now=NOW).observation.station_native_wind)
        self.assertIsNone(live_normalizer({'CWOP_PREVIEW_AMBIENT_PROFILE':'ws2000'},
                          allow_native_wind=True)(raw, now=NOW).observation.station_native_wind)

    def test_native_wind_enabled_only_through_the_current_scheduled_config(self):
        config = dict(CWOP_SCHEDULED_ENABLED='1', CWOP_STATE_PROJECT=PROJECT,
                      CWOP_SERVICE_ENABLED='0', CWOP_DRY_RUN_ENABLED='0',
                      CWOP_STATION_ID=SETTINGS.station_id, AMBIENT_WEATHER_DEVICE_MAC=SETTINGS.ambient_mac,
                      CWOP_STATION_LATITUDE='0.25', CWOP_STATION_LONGITUDE='-0.5',
                      CWOP_MAX_AGE_SECONDS='180', CWOP_REQUEST_TIMEOUT_SECONDS='3',
                      CWOP_PREVIEW_AMBIENT_PROFILE='ws2000',
                      CWOP_WS2000_DAILY_RESET_LOCAL='00:00', CWOP_WS2000_TIMEZONE='America/New_York',
                      CWOP_WS2000_SENSOR_ELEVATION_M='15', CWOP_WS2000_NATIVE_WIND='1')
        raw = dict(dateutc=int(SLOT.timestamp()*1000), tempf=71.6, humidity=50,
                   winddir=147, windspeedmph=4.25, windgustmph=6.12, maxdailygust=9.17)
        class Clock:
            @staticmethod
            def now(_):
                return NOW
        def reader(settings, *, environ, normalizer):
            self.assertEqual(settings, SETTINGS)
            self.assertIs(environ, config)
            return normalizer(raw, now=NOW)
        with (patch.object(live, 'datetime', Clock), patch.object(live, 'Ledger', return_value=MemoryLedger()),
              patch.object(live, '_read_ambient', side_effect=reader),
              patch.object(live, '_dial_validated_packet') as dial):
            self.assertEqual(live.invoke(config, SLOT).outcome, 'submitted_unconfirmed')
            self.assertEqual(dial.call_count, 1)
            self.assertIn(b'_147/004g006t072h50', dial.call_args.args[1])

    def test_native_optional_wind_validation_zero_and_bounds(self):
        from cwop.ambient_ws2000 import live_normalizer
        from cwop.core import ValidationError
        config = dict(CWOP_PREVIEW_AMBIENT_PROFILE='ws2000', CWOP_WS2000_NATIVE_WIND='1')
        read = live_normalizer(config, allow_native_wind=True)
        raw = dict(dateutc=int(SLOT.timestamp()*1000), tempf=72, humidity=50, winddir=0,
                   windspeedmph=0, windgustmph=0, maxdailygust=89)
        for change, expect in (
                ({}, b'_360/000g000'), ({'winddir': True}, b'_.../...g...'),
                ({'windspeedmph': None}, b'_.../...g...'), ({'winddir': 361}, b'_.../...g...'),
                ({'windspeedmph': float('nan')}, b'_.../...g...'),
                ({'windgustmph': None}, b'_360/000g...'), ({'windgustmph': -1}, b'_360/000g...'),
                ({'windspeedmph': 250,'windgustmph': 250}, b'_360/217g250')):
            with self.subTest(change=change):
                packet = live.packet_for(read(raw | change, now=NOW).observation, SETTINGS, NOW)
                self.assertIn(expect + b't072', packet)
                with patch.object(live, '_dial_validated_packet') as dial:
                    live.send_packet(SETTINGS.station_id, packet, before_weather=lambda: NOW)
                    dial.assert_called_once()
        with self.assertRaises(ValidationError):
            live_normalizer(config | {'CWOP_WS2000_NATIVE_WIND':'yes'}, allow_native_wind=True)

    def test_wire_guard(self):
        pkt = live.packet_for(OBS, SETTINGS, NOW)
        with patch.object(live, '_dial_validated_packet') as dial:
            live.send_packet(SETTINGS.station_id, pkt, before_weather=lambda: NOW)
            self.assertEqual(dial.call_count, 1)
            with self.assertRaises(ValueError):
                live.send_packet(SETTINGS.station_id, pkt + b'X001', before_weather=lambda: NOW)
            self.assertEqual(dial.call_count, 1)

    def test_scheduler_rfc3339_forms_normalize_to_same_slot(self):
        config = {'CWOP_SCHEDULER_JOB_NAME': JOB}
        for stamp in ('2026-01-02T19:25:00Z', '2026-01-02T19:25:00+00:00',
                      '2026-01-02T14:25:00.000-05:00'):
            result = live.Result('skipped', 'schedule_replay')
            with patch('builtins.print'):
                calls = []
                reply = live.application(dict(PATH_INFO='/scheduled-weather', REQUEST_METHOD='POST',
                    HTTP_X_CLOUDSCHEDULER_JOBNAME=JOB, HTTP_X_CLOUDSCHEDULER_SCHEDULETIME=stamp),
                    lambda status, _: self.assertTrue(status.startswith('200')), config=config,
                    callback=lambda conf, slot: calls.append(slot) or result)
                self.assertEqual(calls, [SLOT])
                self.assertIn(b'schedule_replay', reply[0])

    def test_live_scheduler_jitter_uses_one_canonical_slot(self):
        for first in ('2026-01-02T19:25:01.935995Z',
                      '2026-01-02T14:25:02.123456789-05:00'):
            self.assertEqual(live.parse_scheduler_slot(first), SLOT)
        for invalid in ('2026-01-02T19:26:00Z', '2026-01-02T19:25:60Z',
                        '2026-01-02T19:25:01', '2026-01-32T19:25:01Z'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                live.parse_scheduler_slot(invalid)

    def test_private_entrypoint_guards(self):
        base = dict(PATH_INFO='/scheduled-weather', REQUEST_METHOD='POST',
                    HTTP_X_CLOUDSCHEDULER_JOBNAME=JOB, CONTENT_LENGTH='0',
                    HTTP_X_CLOUDSCHEDULER_SCHEDULETIME='2026-01-02T19:25:00Z')
        with patch.object(live, 'Ledger') as db:
            for change, status in [({'REQUEST_METHOD':'GET'}, '405'), ({'QUERY_STRING':'x=y'}, '400'),
                                   ({'CONTENT_LENGTH':'1'}, '400'), ({'HTTP_X_CLOUDSCHEDULER_JOBNAME':'wrong'}, '403'),
                                   ({'HTTP_X_CLOUDSCHEDULER_SCHEDULETIME':'2026-29-08T19:25:00Z'}, '400'),
                                   ({}, '503')]:
                replies = []
                live.application(dict(base, **change), lambda line, _: replies.append(line),
                                 config={'CWOP_SCHEDULER_JOB_NAME':JOB})
                self.assertTrue(replies[0].startswith(status))
            db.assert_not_called()


if __name__ == '__main__':
    unittest.main()
