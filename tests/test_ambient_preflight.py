import json
import http.client
import io
import ssl
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cwop.ambient_https import (
    AMBIENT_HOST, AMBIENT_PATH, AmbientCredentials,
    make_ambient_https_transport,
)
from cwop.ambient_preflight import (
    API_KEY_ENVIRONMENT, APPLICATION_KEY_ENVIRONMENT,
    PreflightReport, load_ambient_credentials, load_preflight_settings,
    run_ambient_preflight, validate_preflight_settings,
)
from cwop.ambient_preflight_cli import main as preflight_cli_main
from cwop.bounded_transport import TransportError


NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
MAC = 'aa:bb:cc:dd:ee:ff'
API_SENTINEL = 'private-api-sentinel'
APP_SENTINEL = 'private-application-sentinel'
ENV = {
    API_KEY_ENVIRONMENT: API_SENTINEL,
    APPLICATION_KEY_ENVIRONMENT: APP_SENTINEL,
    'AMBIENT_WEATHER_DEVICE_MAC': MAC,
    'CWOP_MAX_AGE_SECONDS': '120',
    'CWOP_REQUEST_TIMEOUT_SECONDS': '2.5',
}


def body_for(mac=MAC, at=NOW, *, other=()):
    devices = list(other)
    devices.append({
        'macAddress': mac.upper(),
        'info': {'name': 'private device name', 'coords': {'lat': 42, 'lon': -71}},
        'lastData': {'dateutc': int(at.timestamp() * 1000), 'tempf': 42.5,
                     'humidity': 51, 'windgustmph': 99},
    })
    return json.dumps(devices).encode()


class FakeSocket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class FakeResponse:
    def __init__(self, status=200, body=b'', read_error=None):
        self.status = status
        self.body = body
        self.position = 0
        self.read_error = read_error
        self.closed = False
        self.read_sizes = []
        self.length = None

    def read(self, amount):
        self.read_sizes.append(amount)
        if self.read_error is not None:
            raise self.read_error
        chunk = self.body[self.position:self.position + amount]
        self.position += len(chunk)
        if self.position >= len(self.body):
            # Simulate a Content-Length response whose socket is closed at EOF.
            self.closed = True
        return chunk

    def isclosed(self):
        return self.closed

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, response=None, *, connect_error=None, request_error=None,
                 response_error=None, clock=None, connect_advance=0):
        self.response = response or FakeResponse(200, body_for())
        self.connect_error = connect_error
        self.request_error = request_error
        self.response_error = response_error
        self.clock = clock
        self.connect_advance = connect_advance
        self.sock = FakeSocket()
        self.timeout = None
        self.debuglevel = None
        self.request_parts = None
        self.closed = False
        self.connect_calls = 0
        self.request_calls = 0

    def set_debuglevel(self, value):
        self.debuglevel = value

    def connect(self):
        self.connect_calls += 1
        if self.connect_error:
            raise self.connect_error
        if self.clock is not None:
            self.clock.now += self.connect_advance

    def request(self, method, path, *, headers):
        self.request_calls += 1
        self.request_parts = method, path, headers
        if self.request_error:
            raise self.request_error

    def getresponse(self):
        if self.response_error:
            raise self.response_error
        return self.response

    def close(self):
        self.closed = True


class InMemoryRaw:
    def __init__(self, payload, owner):
        self._buffer = io.BytesIO(payload)
        self._sock = owner
        self.read_sizes = []

    def read(self, amount=-1):
        if amount is None or amount < 0:
            raise AssertionError('negative or unbounded body read')
        self.read_sizes.append(amount)
        return self._buffer.read(amount)

    def readline(self, amount=-1):
        return self._buffer.readline(amount)

    def close(self):
        self._buffer.close()


class InMemoryHTTPFile:
    def __init__(self, payload, owner):
        self.raw = InMemoryRaw(payload, owner)

    def read(self, amount=-1):
        return self.raw.read(amount)

    def readline(self, amount=-1):
        return self.raw.readline(amount)

    def close(self):
        self.raw.close()


class InMemoryHTTPSocket(FakeSocket):
    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.file = None

    def makefile(self, mode):
        self.file = InMemoryHTTPFile(self.payload, self)
        return self.file


class RealHTTPResponseConnection(FakeConnection):
    def __init__(self, payload):
        super().__init__()
        self.sock = InMemoryHTTPSocket(payload)
        self.response_socket = self.sock

    def getresponse(self):
        response = self.response_class(self.response_socket)
        response.begin()
        self.response = response
        if response.will_close:
            self.sock = None
        return response


class MutableClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class AmbientPreflightTests(unittest.TestCase):
    def setUp(self):
        self.connection = FakeConnection(response=FakeResponse(body=body_for()))
        self.connections = []

        def factory(host, *, timeout, context):
            self.connections.append((host, timeout, context))
            return self.connection

        self.factory = factory

    def run_preflight(self, *, settings=None, environ=ENV, utc_clock=None,
                      monotonic_clock=None):
        with patch('cwop.ambient_https.http.client.HTTPSConnection', self.factory):
            return run_ambient_preflight(
                settings, environ=environ,
                utc_clock=utc_clock or (lambda: NOW),
                monotonic_clock=monotonic_clock or (lambda: 0.0),
            )

    def test_explicit_opt_in_success_uses_fixed_verified_https_and_one_get(self):
        report = self.run_preflight()
        self.assertEqual(report, PreflightReport('observation_validated', 'fresh_selected_observation'))
        self.assertEqual(len(self.connections), 1)
        host, timeout, context = self.connections[0]
        self.assertEqual(host, 'rt.ambientweather.net')
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 2.5)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.connection.request_calls, 1)
        method, path, headers = self.connection.request_parts
        self.assertEqual(method, 'GET')
        self.assertTrue(path.startswith(AMBIENT_PATH + '?'))
        self.assertIn('apiKey=' + API_SENTINEL, path)
        self.assertIn('applicationKey=' + APP_SENTINEL, path)
        self.assertEqual(headers['Accept-Encoding'], 'identity')
        self.assertEqual(self.connection.debuglevel, 0)
        self.assertTrue(self.connection.closed)
        self.assertTrue(self.connection.response.closed)
        output = repr(report)
        for secret in (API_SENTINEL, APP_SENTINEL, MAC, '42.5', 'private device name',
                       '0000.00', AMBIENT_HOST, 'APRS'):
            self.assertNotIn(secret, output)

    def test_settings_require_explicit_mac_age_and_timeout(self):
        self.assertEqual(load_preflight_settings(ENV).ambient_mac, MAC)
        for mapping in (
            {},
            {'AMBIENT_WEATHER_DEVICE_MAC': MAC},
            {**ENV, 'CWOP_MAX_AGE_SECONDS': 'nan'},
            {**ENV, 'CWOP_REQUEST_TIMEOUT_SECONDS': '0'},
        ):
            with self.subTest(keys=tuple(mapping)), self.assertRaises(Exception):
                load_preflight_settings(mapping)
        report = self.run_preflight(environ={})
        self.assertEqual(report, PreflightReport('blocked', 'invalid_settings'))
        self.assertEqual(self.connections, [])

    def test_explicit_config_conflicting_with_environment_pin_fails_closed(self):
        settings = {'ambient_mac': '02:11:22:33:44:55', 'max_age_seconds': 60,
                    'request_timeout_seconds': 2}
        report = self.run_preflight(settings=settings)
        self.assertEqual(report.reason, 'invalid_settings')
        self.assertEqual(self.connections, [])

    def test_missing_credentials_fail_before_connection(self):
        for environment in (
            {k: v for k, v in ENV.items() if k != API_KEY_ENVIRONMENT},
            {k: v for k, v in ENV.items() if k != APPLICATION_KEY_ENVIRONMENT},
            {**ENV, API_KEY_ENVIRONMENT: ''},
        ):
            with self.subTest(present=tuple(environment)), self.assertRaises(Exception):
                load_ambient_credentials(environment)
            report = self.run_preflight(environ=environment)
            self.assertEqual(report.reason, 'credentials_missing_or_invalid')
        self.assertEqual(self.connections, [])

    def test_env_credentials_are_redacted(self):
        credentials = load_ambient_credentials(ENV)
        self.assertNotIn(API_SENTINEL, repr(credentials))
        self.assertNotIn(APP_SENTINEL, str(credentials))

    def test_transport_rejects_invalid_credentials_before_connection(self):
        opens = []
        with self.assertRaises(TransportError) as caught:
            make_ambient_https_transport(
                AmbientCredentials(' ', APP_SENTINEL), clock=lambda: 0.0,
                connection_factory=lambda *a, **kw: opens.append(True))
        self.assertEqual(caught.exception.code, 'invalid_credentials')
        self.assertEqual(opens, [])

    def test_cli_prints_only_sanitized_report(self):
        report = PreflightReport('observation_validated', 'fresh_selected_observation')
        with patch('cwop.ambient_preflight_cli.run_ambient_preflight', return_value=report), \
             patch('builtins.print') as output:
            self.assertEqual(preflight_cli_main(), 0)
        rendered = output.call_args.args[0]
        self.assertEqual(set(json.loads(rendered)), {'mode', 'outcome', 'reason'})
        self.assertIn('AMBIENT_READ_ONLY_PREFLIGHT_NO_TRANSMIT', rendered)
        self.assertNotIn(API_SENTINEL, rendered)
        self.assertNotIn(MAC, rendered)

    def test_wrong_or_missing_configured_device_is_blocked(self):
        for response_body in (body_for('02:11:22:33:44:55'), b'[]'):
            connection = FakeConnection(response=FakeResponse(200, response_body))
            with patch('cwop.ambient_https.http.client.HTTPSConnection',
                       lambda *a, **kw: connection):
                report = run_ambient_preflight(environ=ENV, utc_clock=lambda: NOW,
                                               monotonic_clock=lambda: 0.0)
            self.assertEqual(report, PreflightReport('blocked', 'device_data_invalid'))
            self.assertTrue(connection.closed)

    def test_explicit_mac_selects_expected_record_among_multiple_devices(self):
        expected = {'macAddress': MAC.upper(),
                    'lastData': {'dateutc': int(NOW.timestamp() * 1000), 'tempf': 50}}
        other = {'macAddress': '02:00:00:00:00:01',
                 'info': {'name': 'misleading'},
                 'lastData': {'dateutc': int(NOW.timestamp() * 1000), 'tempf': 99}}
        payload = json.dumps([other, expected]).encode()
        conn = FakeConnection(response=FakeResponse(body=payload))
        with patch('cwop.ambient_https.http.client.HTTPSConnection',
                   lambda *a, **kw: conn):
            report = run_ambient_preflight(environ=ENV, utc_clock=lambda: NOW,
                                           monotonic_clock=lambda: 0.0)
        self.assertEqual(report.outcome, 'observation_validated')
        self.assertTrue(conn.closed)

    def test_freshness_crossing_and_backward_utc_recheck_fail_closed(self):
        stale_now = NOW + timedelta(seconds=121)
        report = self.run_preflight(utc_clock=iter([NOW, stale_now]).__next__)
        self.assertEqual(report, PreflightReport('blocked', 'observation_too_old'))
        self.connection = FakeConnection(response=FakeResponse(body=body_for()))
        self.connections = []
        backwards = NOW - timedelta(seconds=1)
        report = self.run_preflight(utc_clock=iter([NOW, backwards]).__next__)
        self.assertEqual(report.reason, 'clock_failure')

    def test_future_observation_and_invalid_utc_clock_are_blocked(self):
        report = self.run_preflight(utc_clock=lambda: NOW - timedelta(seconds=1))
        self.assertEqual(report, PreflightReport('blocked', 'future_observation'))
        report = self.run_preflight(utc_clock=lambda: NOW.replace(tzinfo=None))
        self.assertEqual(report.reason, 'clock_failure')

    def test_invalid_utc_recheck_clock_is_blocked(self):
        samples = iter([NOW, NOW.replace(tzinfo=None)])
        report = self.run_preflight(utc_clock=lambda: next(samples))
        self.assertEqual(report, PreflightReport('blocked', 'clock_failure'))

    def test_decreasing_monotonic_clock_prevents_open(self):
        samples = iter([10.0, 9.0])
        report = self.run_preflight(monotonic_clock=lambda: next(samples))
        self.assertEqual(report, PreflightReport('blocked', 'clock_failure'))
        self.assertEqual(self.connections, [])

    def test_timeout_from_connect_is_sanitized_and_closed(self):
        self.connection = FakeConnection(connect_error=TimeoutError(
            f'https://{AMBIENT_HOST}/?apiKey={API_SENTINEL}'))
        report = self.run_preflight()
        self.assertEqual(report, PreflightReport('blocked', 'request_timeout'))
        self.assertTrue(self.connection.closed)
        self.assertNotIn(API_SENTINEL, repr(report))

    def test_response_read_timeout_is_sanitized_and_closed(self):
        self.connection = FakeConnection(response=FakeResponse(
            body=body_for(), read_error=TimeoutError('response URL key=' + APP_SENTINEL)))
        report = self.run_preflight()
        self.assertEqual(report.reason, 'request_timeout')
        self.assertTrue(self.connection.closed)
        self.assertTrue(self.connection.response.closed)
        self.assertNotIn(APP_SENTINEL, repr(report))

    def test_deadline_crossing_during_connect_stops_before_request(self):
        clock = MutableClock()
        self.connection = FakeConnection(clock=clock, connect_advance=0.1)
        self.connections = []
        with patch('cwop.ambient_https.http.client.HTTPSConnection', self.factory):
            report = run_ambient_preflight(
                environ={**ENV, 'CWOP_REQUEST_TIMEOUT_SECONDS': '0.1'},
                utc_clock=lambda: NOW, monotonic_clock=clock)
        self.assertEqual(report.reason, 'request_timeout')
        self.assertEqual(self.connection.request_calls, 0)
        self.assertTrue(self.connection.closed)

    def test_bounded_small_chunk_reads_overflow_without_unbounded_read(self):
        credentials = load_ambient_credentials(ENV)
        response = FakeResponse(body=b'x' * 100)
        connection = FakeConnection(response=response)
        transport = make_ambient_https_transport(
            credentials, clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: connection, max_bytes=10)
        with self.assertRaises(TransportError) as caught:
            transport(timeout=2)
        self.assertEqual(caught.exception.code, 'response_too_large')
        self.assertEqual(response.read_sizes, [11])
        self.assertLessEqual(max(response.read_sizes), 8192)
        self.assertTrue(connection.closed)
        self.assertTrue(response.closed)

    def test_closed_response_with_remaining_content_length_is_rejected(self):
        credentials = load_ambient_credentials(ENV)
        response = FakeResponse(body=b'[]')
        response.closed = True
        response.length = 5
        connection = FakeConnection(response=response)
        transport = make_ambient_https_transport(
            credentials, clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: connection)
        with self.assertRaises(TransportError) as caught:
            transport(timeout=2)
        self.assertEqual(caught.exception.code, 'invalid_response')
        self.assertEqual(response.read_sizes, [])
        self.assertTrue(connection.closed)

    def test_real_httpresponse_supports_bounded_chunked_and_rejects_negative_size(self):
        payload = body_for()
        chunked_wire = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n'
                        b'Connection: close\r\n\r\n'
                        + format(len(payload), 'x').encode() + b'\r\n'
                        + payload + b'\r\n0\r\n\r\n')
        connection = RealHTTPResponseConnection(chunked_wire)
        transport = make_ambient_https_transport(
            load_ambient_credentials(ENV), clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: connection)
        self.assertEqual(transport(timeout=2), (200, payload))
        self.assertTrue(connection.closed)
        self.assertTrue(connection.response.isclosed())
        self.assertTrue(connection.response_socket.file.raw.read_sizes)
        self.assertTrue(all(size > 0 for size in connection.response_socket.file.raw.read_sizes))

        malicious_wire = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n'
                          b'Connection: close\r\n\r\n-1\r\n[]\r\n0\r\n\r\n')
        malicious = RealHTTPResponseConnection(malicious_wire)
        transport = make_ambient_https_transport(
            load_ambient_credentials(ENV), clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: malicious)
        with self.assertRaises(TransportError) as caught:
            transport(timeout=2)
        self.assertEqual(caught.exception.code, 'invalid_response')
        self.assertTrue(malicious.closed)
        # Negative chunk sizes are rejected before a body read can request -1.
        self.assertEqual(malicious.response.fp, None)
        self.assertEqual(malicious.response_socket.file.raw.read_sizes, [])

        # The inherited stdlib parser accepts any two-byte chunk delimiter;
        # this transport must reject malformed framing even around valid JSON.
        bad_delimiter_wire = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n'
                              b'Connection: close\r\n\r\n'
                              + format(len(payload), 'x').encode() + b'\r\n'
                              + payload + b'XX0\r\n\r\n')
        bad_delimiter = RealHTTPResponseConnection(bad_delimiter_wire)
        transport = make_ambient_https_transport(
            load_ambient_credentials(ENV), clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: bad_delimiter)
        with self.assertRaises(TransportError) as caught:
            transport(timeout=2)
        self.assertEqual(caught.exception.code, 'invalid_response')
        self.assertTrue(bad_delimiter.closed)
        self.assertTrue(bad_delimiter.response.isclosed())
        self.assertTrue(all(size > 0
                            for size in bad_delimiter.response_socket.file.raw.read_sizes))

    def test_real_httpresponse_content_length_success_and_truncated_body(self):
        payload = body_for()
        wire = (b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(payload)).encode()
                + b'\r\nConnection: close\r\n\r\n' + payload)
        connection = RealHTTPResponseConnection(wire)
        transport = make_ambient_https_transport(
            load_ambient_credentials(ENV), clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: connection)
        status, result = transport(timeout=2)
        self.assertEqual(status, 200)
        self.assertEqual(result, payload)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.response.isclosed())

        # The body is syntactically valid JSON, but the advertised length is
        # larger. http.client can return b'' rather than raising IncompleteRead.
        truncated_wire = (b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n'
                          b'Connection: close\r\n\r\n[]')
        truncated = RealHTTPResponseConnection(truncated_wire)
        transport = make_ambient_https_transport(
            load_ambient_credentials(ENV), clock=lambda: 0.0,
            connection_factory=lambda *a, **kw: truncated)
        with self.assertRaises(TransportError) as caught:
            transport(timeout=2)
        self.assertEqual(caught.exception.code, 'invalid_response')
        self.assertTrue(truncated.closed)
        self.assertTrue(truncated.response.isclosed())

    def test_https_statuses_and_redirects_are_single_request_and_closed(self):
        for status, reason in ((301, 'upstream_rejected'), (302, 'upstream_rejected'),
                               (401, 'upstream_rejected'), (429, 'upstream_unavailable'),
                               (500, 'upstream_unavailable'), (503, 'upstream_unavailable')):
            response = FakeResponse(status=status, body=b'secret response')
            connection = FakeConnection(response=response)
            with patch('cwop.ambient_https.http.client.HTTPSConnection',
                       lambda *a, **kw: connection):
                report = run_ambient_preflight(environ=ENV, utc_clock=lambda: NOW,
                                               monotonic_clock=lambda: 0.0)
            self.assertEqual(report.reason, reason, status)
            self.assertEqual(connection.request_calls, 1)
            self.assertEqual(response.read_sizes, [])
            self.assertTrue(connection.closed)
            self.assertTrue(response.closed)

    def test_malformed_payload_and_transport_errors_are_sanitized(self):
        for response_body, expected in ((b'{', 'invalid_response'),
                                        (b'[]', 'device_data_invalid')):
            connection = FakeConnection(response=FakeResponse(body=response_body))
            with patch('cwop.ambient_https.http.client.HTTPSConnection',
                       lambda *a, **kw: connection):
                report = run_ambient_preflight(environ=ENV, utc_clock=lambda: NOW,
                                               monotonic_clock=lambda: 0.0)
            self.assertEqual(report.reason, expected)
            self.assertTrue(connection.closed)
        connection = FakeConnection(request_error=RuntimeError(
            f'failed URL /v1/devices?apiKey={API_SENTINEL}&body=private'))
        with patch('cwop.ambient_https.http.client.HTTPSConnection',
                   lambda *a, **kw: connection):
            report = run_ambient_preflight(environ=ENV, utc_clock=lambda: NOW,
                                           monotonic_clock=lambda: 0.0)
        self.assertEqual(report.reason, 'transport_failure')
        self.assertNotIn(API_SENTINEL, repr(report))
        self.assertTrue(connection.closed)

    def test_malformed_settings_and_credentials_do_not_echo_values(self):
        secret_settings = {'ambient_mac': MAC, 'max_age_seconds': True,
                           'request_timeout_seconds': 2}
        with self.assertRaises(Exception) as caught:
            validate_preflight_settings(secret_settings)
        self.assertNotIn(API_SENTINEL, repr(caught.exception))


if __name__ == '__main__':
    unittest.main()
