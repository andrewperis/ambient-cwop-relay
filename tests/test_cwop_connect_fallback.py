from unittest import TestCase
from unittest.mock import MagicMock, patch
import socket

from cwop.commissioning import (
    EXTENDED_COLLECTION, FirestorePermit, RECHECK_COLLECTION, RECHECK_MODE,
    _dial_validated_packet, authorization_binding,
)
from dataclasses import replace
from test_commissioning import PERMIT, SETTINGS, STATION, WIRE
from test_commissioning_rain_pressure import SCOPE

A=(socket.AF_INET,socket.SOCK_STREAM,0,'',('192.0.2.1',14580))
B=(socket.AF_INET,socket.SOCK_STREAM,0,'',('192.0.2.2',14580))

def sock(connect_error=None, write_error=None):
    ctx=MagicMock()
    ctx.__enter__.return_value.connect.side_effect=connect_error
    ctx.__enter__.return_value.sendall.side_effect=write_error
    return ctx

class FallbackTests(TestCase):
    def test_fresh_port_probe_permit_cannot_reuse_prior_binding(self):
        old, fresh = SCOPE, replace(SCOPE, mode=RECHECK_MODE)
        client = MagicMock()
        FirestorePermit(STATION, scope=old, client=client)
        client.collection.assert_called_once_with(EXTENDED_COLLECTION)
        client.reset_mock()
        FirestorePermit(STATION, scope=fresh, client=client)
        client.collection.assert_called_once_with(RECHECK_COLLECTION)
        self.assertNotEqual(authorization_binding(SETTINGS, PERMIT,project='demo-weather-relay', scope=old),
                            authorization_binding(SETTINGS, PERMIT,project='demo-weather-relay', scope=fresh))

    def test_connect_failure_uses_next_address_and_writes_once(self):
        first, second=sock(TimeoutError()),sock()
        with patch('cwop.commissioning.socket.getaddrinfo',return_value=[A,A,B]), \
             patch('cwop.commissioning.socket.socket',side_effect=[first,second]), \
             patch('cwop.commissioning._handshake') as handshake:
            _dial_validated_packet(STATION,WIRE,before_weather=lambda:None)
        first.__enter__.return_value.sendall.assert_not_called()
        second.__enter__.return_value.connect.assert_called_once_with(B[4])
        second.__enter__.return_value.sendall.assert_called_once_with(WIRE+b'\r\n')
        handshake.assert_called_once()

    def test_uncertain_wire_write_never_falls_back(self):
        first=sock(write_error=TimeoutError())
        with patch('cwop.commissioning.socket.getaddrinfo',return_value=[A,B]), \
             patch('cwop.commissioning.socket.socket',return_value=first) as dial, \
             patch('cwop.commissioning._handshake'):
            with self.assertRaises(TimeoutError):
                _dial_validated_packet(STATION,WIRE,before_weather=lambda:None)
        self.assertEqual(dial.call_count,1)
        first.__enter__.return_value.sendall.assert_called_once_with(WIRE+b'\r\n')

    def test_bad_logresp_does_not_retry_or_write_weather(self):
        a=sock()
        with patch('cwop.commissioning.socket.getaddrinfo',return_value=[A,B]), \
             patch('cwop.commissioning.socket.socket',return_value=a) as dial, \
             patch('cwop.commissioning._handshake',side_effect=ValueError('bad logresp')):
            with self.assertRaises(ValueError):
                _dial_validated_packet(STATION,WIRE,before_weather=lambda:None)
        a.__enter__.return_value.sendall.assert_not_called()
        dial.assert_called_once()
