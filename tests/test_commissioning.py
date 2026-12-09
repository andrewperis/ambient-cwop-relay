"""Synthetic commissioning coverage. No real permit or network destination."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import socket
import unittest
from unittest.mock import Mock, patch

from cwop.commissioning import (DESTINATION, FirestorePermit, authorization_binding,
                               commission, run_once, send_cwop_once)
from cwop.config_validation import RelaySettings
from cwop.core import Observation

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
STATION = 'ZZ1234'  # fixture only; no real resolver is used
SETTINGS = RelaySettings(STATION, '00:00:00:00:00:00', 0, 0, 500, 5)
PERMIT = '42' * 16
OBS = Observation(NOW - timedelta(seconds=5), 70, 50)
WIRE = b'ZZ1234>APRS,TCPIP*:/020303z0000.00N/00000.00E_.../...g...t070h50'


class CommissioningTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Mock()
        self.row = dict(state='armed', binding=authorization_binding(SETTINGS, PERMIT, project='demo-weather-relay'),
                        approved_at=NOW - timedelta(minutes=1),
                        expires_at=NOW + timedelta(minutes=1))
        self.ledger.read.side_effect = lambda: (NOW, self.row.copy())
        self.reader = Mock(return_value=OBS)
        self.sender = Mock()
        self.clock = Mock(return_value=NOW)
        self.ledger.consume.side_effect = self.consume

    def consume(self, version, at, observed_at):
        self.assertEqual(version, NOW)
        self.assertEqual(observed_at, OBS.observed_at)
        self.assertEqual(at, NOW)
        self.row['state'] = 'attempted_unknown'
        return True

    def run_once(self, **kw):
        args = dict(settings=SETTINGS, project="demo-weather-relay", permit=PERMIT, ledger=self.ledger,
                    read_observation=self.reader, sender=self.sender, clock=self.clock)
        args.update(kw)
        return run_once(**args)

    def test_durable_intent_before_send_and_no_second_attempt(self):
        def check(station, packet, *, before_weather):
            self.assertEqual((station, packet), (STATION, WIRE))
            self.assertEqual(self.row['state'], 'attempted_unknown')
            before_weather()
        self.sender.side_effect = check
        self.assertEqual(self.run_once().outcome, 'submitted_unconfirmed')
        self.assertEqual(self.run_once().outcome, 'blocked')
        self.sender.assert_called_once()
        self.ledger.consume.assert_called_once()
        self.reader.assert_called_once()

    def test_missing_expired_or_wrong_binding_never_reads_ambient(self):
        original = self.row.copy()
        for patch_row in ({'state': 'attempted_unknown'}, {'binding': '0' * 64},
                          {'expires_at': NOW}, {'expires_at': NOW + timedelta(hours=1)}):
            self.row = original | patch_row
            self.assertEqual(self.run_once().outcome, 'blocked')
        self.ledger.read.side_effect = ValueError()
        self.assertEqual(self.run_once().outcome, 'blocked')
        self.reader.assert_not_called()
        self.sender.assert_not_called()

    def test_permit_cannot_be_replayed_in_another_project(self):
        self.assertEqual(self.run_once(project='another-weather-project').outcome, 'blocked')
        self.reader.assert_not_called()
        self.ledger.consume.assert_not_called()
        self.sender.assert_not_called()

    def test_unconfirmed_commit_never_sends(self):
        for side_effect, retval in [(None, False), (TimeoutError(), True)]:
            self.ledger.consume.side_effect = side_effect
            self.ledger.consume.return_value = retval
            self.assertEqual(self.run_once().reason, 'intent_unconfirmed_review_required')
        self.sender.assert_not_called()

    def test_stale_future_or_unqualified_weather_does_not_consume(self):
        for obs in (replace(OBS, observed_at=NOW - timedelta(seconds=300)),
                    replace(OBS, observed_at=NOW + timedelta(seconds=1)),
                    replace(OBS, humidity_pct=None),
                    replace(OBS, wind_speed_1m_mph=23)):
            self.reader.return_value = obs
            self.assertEqual(self.run_once().outcome, 'blocked')
        self.ledger.consume.assert_not_called()
        self.sender.assert_not_called()

    def test_expiry_before_packet_and_transport_timeout_require_review(self):
        def expire(station, wire, *, before_weather):
            self.clock.return_value = self.row['expires_at']
            before_weather()
            self.fail('weather incorrectly authorized after expiry')
        self.sender.side_effect = expire
        self.assertEqual(self.run_once().outcome, 'attempted_unknown')
        self.assertEqual(self.row['state'], 'attempted_unknown')
        self.sender.assert_called_once()

    def test_default_and_emulator_configuration_inert(self):
        with patch('cwop.commissioning.FirestorePermit') as factory:
            self.assertEqual(commission({}).reason, 'not_armed')
            self.assertEqual(commission({'CWOP_ONE_SHOT_PERMIT': PERMIT,
                                         'FIRESTORE_EMULATOR_HOST': '127.0.0.1:8080'}).reason,
                             'not_armed')
            factory.assert_not_called()

    def test_firestore_update_has_exact_version_and_disables_retries(self):
        client = Mock()
        store = FirestorePermit(STATION, client=client)
        client.collection.assert_called_once_with('cwop_commissioning_v1')
        doc = client.collection.return_value.document.return_value
        doc.get.return_value = Mock(exists=True, update_time=NOW)
        doc.get.return_value.to_dict.return_value = self.row
        self.assertEqual(store.read(), (NOW, self.row))
        doc.get.assert_called_once_with(retry=None, timeout=3.0)
        doc.update.return_value.update_time = NOW + timedelta(microseconds=1)
        self.assertTrue(store.consume(NOW, NOW, OBS.observed_at))
        client.write_option.assert_called_once_with(last_update_time=NOW)
        doc.update.assert_called_once_with(
            dict(state='attempted_unknown', intent_at=NOW, observed_at=OBS.observed_at),
            option=client.write_option.return_value, retry=None, timeout=3.0)
        doc.set.assert_not_called()
        doc.create.assert_not_called()


class WireTests(unittest.TestCase):
    def run_receiver(self, ack, *, allowed=True):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.settimeout(2)
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)

            def receive():
                with listener.accept()[0] as conn:
                    conn.settimeout(2)
                    with conn.makefile('rb') as stream:
                        conn.sendall(b'# local CWOP simulator\r\n')
                        login = stream.readline(512)
                        conn.sendall(ack)
                        return login, stream.readline(512), stream.readline(512)

            guard = Mock()
            if not allowed:
                guard.side_effect = [None, ValueError('expired')]

            address = (socket.AF_INET, socket.SOCK_STREAM, 0, '', listener.getsockname())
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(receive)
                with patch('cwop.commissioning.socket.getaddrinfo', return_value=[address]) as dns:
                    if not allowed or b'OTHER1' in ack:
                        with self.assertRaises(ValueError):
                            send_cwop_once(STATION, WIRE, before_weather=guard)
                    else:
                        send_cwop_once(STATION, WIRE, before_weather=guard)
                    dns.assert_called_once_with(*DESTINATION, family=socket.AF_INET,
                                                type=socket.SOCK_STREAM)
                return task.result(timeout=2)

    def test_candidate_sender_writes_one_packet_on_local_tcp(self):
        result = self.run_receiver(b'# logresp ZZ1234 unverified, server CWOP0\r\n')
        self.assertEqual(result, (b'user ZZ1234 pass -1 vers CWOPRelay 1.0\r\n', WIRE+b'\r\n', b''))

    def test_wrong_ack_or_expired_permission_never_writes_weather(self):
        for ack, allowed in ((b'# logresp OTHER1 verified, server CWOP0\r\n', True),
                             (b'# logresp ZZ1234 unverified, server CWOP0\r\n', False)):
            with self.subTest(ack=ack, allowed=allowed):
                self.assertEqual(self.run_receiver(ack, allowed=allowed)[1:], (b'', b''))

    def test_mismatched_station_or_injection_rejected_before_dns(self):
        with patch('cwop.commissioning.socket.getaddrinfo') as dns:
            for packet in (WIRE.replace(b'ZZ1234', b'AA4567'), WIRE+b'\r\nextra',
                           WIRE.replace(b'.../...', b'200/020')):
                with self.assertRaises(ValueError):
                    send_cwop_once(STATION, packet, before_weather=lambda: None)
            dns.assert_not_called()
