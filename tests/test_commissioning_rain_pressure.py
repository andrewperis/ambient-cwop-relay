"""Offline commissioning checks for the separate richer scope."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import socket
import threading
import unittest
from unittest.mock import Mock, patch

from cwop.commissioning import (CONFIRMATION, EXTENDED_COLLECTION,
    EXTENDED_CONFIRMATION, EXTENDED_MODE, FirestorePermit, RainPressureScope,
    authorization_binding, commission, run_once, send_cwop_once)
from test_commissioning import NOW, OBS, PERMIT, SETTINGS, STATION, WIRE

SCOPE = RainPressureScope('00:00', 'America/New_York', 15.0)
OBSERVATION = replace(OBS, rain_last_60m_in=.03, rain_since_local_midnight_in=.42,
                      altimeter_hpa=1015.3)
PACKET = WIRE.replace(b't070h50', b't070r003P042h50b10153')


class RainPressureTests(unittest.TestCase):
    def setUp(self):
        from datetime import timedelta
        self.permit = dict(state='armed', binding=authorization_binding(
            SETTINGS, PERMIT,project='demo-weather-relay', scope=SCOPE), approved_at=NOW-timedelta(minutes=1),
            expires_at=NOW+timedelta(minutes=1))
        self.ledger = Mock()
        self.ledger.read.side_effect = lambda: (NOW, self.permit.copy())
        self.ledger.consume.side_effect = self.consume
        self.reader = Mock(return_value=OBSERVATION)
        self.sender = Mock()

    def consume(self, version, intent_at, observed_at):
        if self.permit['state'] != 'armed':
            return False
        self.assertEqual((version,intent_at,observed_at),(NOW,NOW,OBS.observed_at))
        self.permit['state'] = 'attempted_unknown'
        return True

    def attempt(self):
        return run_once(settings=SETTINGS, project="demo-weather-relay", permit=PERMIT, ledger=self.ledger,
                        read_observation=self.reader, sender=self.sender, clock=lambda: NOW,
                        scope=SCOPE)

    def test_public_weather_allowlist_and_no_replay(self):
        self.reader.return_value = replace(OBSERVATION, wind_speed_1m_mph=18,
                                           rain_rolling_24h_in=1.7)
        self.assertEqual(self.attempt().outcome,'submitted_unconfirmed')
        self.assertEqual(self.sender.call_args.args,(STATION,PACKET))
        self.assertEqual(self.sender.call_args.kwargs['scope'], SCOPE)
        self.assertEqual(self.attempt().outcome,'blocked')
        self.sender.assert_called_once()
        self.reader.assert_called_once()

    def test_first_report_permit_and_wrong_elevation_never_authorize(self):
        for bad in (None,replace(SCOPE,elevation_m=16)):
            self.permit['binding']=authorization_binding(SETTINGS,PERMIT,project='demo-weather-relay',scope=bad)
            self.assertEqual(self.attempt().outcome,'blocked')
        self.reader.assert_not_called()
        self.ledger.consume.assert_not_called()
        self.sender.assert_not_called()

    def test_unqualified_optional_field_blocks_this_specific_richer_test(self):
        for name in ('rain_last_60m_in','rain_since_local_midnight_in','altimeter_hpa'):
            self.reader.return_value=replace(OBSERVATION,**{name:None})
            self.assertEqual(self.attempt().reason,'verified_rain_or_pressure_unavailable')
        self.ledger.consume.assert_not_called()
        self.sender.assert_not_called()

    def test_two_contenders_with_same_permit_can_write_once(self):
        barrier=threading.Barrier(2,timeout=4)
        lock=threading.Lock()
        def read_then_race():
            snapshot=self.permit.copy()
            barrier.wait()
            return NOW,snapshot
        def atomic_consume(*args):
            with lock:
                return self.consume(*args)
        self.ledger.read.side_effect=read_then_race
        self.ledger.consume.side_effect=atomic_consume
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(lambda _:self.attempt().outcome,range(2)))
        self.assertCountEqual(outcomes,['submitted_unconfirmed','blocked'])
        self.sender.assert_called_once()

    def test_richer_config_and_ledger_require_own_scope(self):
        env=dict(CWOP_ONE_SHOT_MODE=EXTENDED_MODE,CWOP_ONE_SHOT_CONFIRM=CONFIRMATION,
                 CWOP_ONE_SHOT_PERMIT=PERMIT,CWOP_SERVICE_ENABLED='0',CWOP_DRY_RUN_ENABLED='0',
                 CWOP_STATE_PROJECT='demo-weather-relay',CWOP_STATION_ID=STATION,
                 AMBIENT_WEATHER_DEVICE_MAC=SETTINGS.ambient_mac,CWOP_STATION_LATITUDE='0',
                 CWOP_STATION_LONGITUDE='0',CWOP_MAX_AGE_SECONDS='600',CWOP_REQUEST_TIMEOUT_SECONDS='5')
        with patch('cwop.commissioning.FirestorePermit') as store:
            self.assertEqual(commission(env).reason,'not_armed')
            self.assertEqual(commission(env|{'CWOP_ONE_SHOT_CONFIRM': EXTENDED_CONFIRMATION}).reason,
                             'commissioning_not_ready')
            store.assert_not_called()
        client=Mock()
        FirestorePermit(STATION,scope=SCOPE,client=client)
        client.collection.assert_called_once_with(EXTENDED_COLLECTION)

    def test_actual_tcp_wire_and_out_of_scope_rejection(self):
        with socket.socket() as server:
            server.settimeout(2)
            server.bind(('127.0.0.1',0))
            server.listen(1)
            def receiver():
                with server.accept()[0] as c:
                    c.settimeout(2)
                    with c.makefile('rb') as f:
                        c.sendall(b'# local\r\n')
                        self.assertIn(b'user ZZ1234',f.readline(512))
                        c.sendall(b'# logresp ZZ1234 unverified, server TEST01\r\n')
                        return f.readline(512), f.readline(512)
            fixture_dns=[(socket.AF_INET,socket.SOCK_STREAM,0,'',server.getsockname())]
            with ThreadPoolExecutor(max_workers=1) as pool:
                task=pool.submit(receiver)
                with patch('cwop.commissioning.socket.getaddrinfo',return_value=fixture_dns):
                    send_cwop_once(STATION,PACKET,before_weather=lambda:None,scope=SCOPE)
                self.assertEqual(task.result(timeout=3),(PACKET+b'\r\n',b''))
        with patch('cwop.commissioning.socket.getaddrinfo') as dns:
            for packet,scope in ((PACKET,None),(WIRE,SCOPE),
                                 (PACKET.replace(b'P042',b'p120P042'),SCOPE),
                                 (PACKET.replace(b'.../...',b'180/005'),SCOPE)):
                with self.assertRaises(ValueError):
                    send_cwop_once(STATION,packet,before_weather=lambda:None,scope=scope)
            dns.assert_not_called()
