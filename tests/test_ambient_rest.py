import json
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from cwop.ambient_rest import FetchError, fetch_ambient_observation
from cwop.bounded_transport import TransportError

NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
DATA = json.dumps([{'macAddress': 'AA:BB:CC:DD:EE:01', 'lastData':
                    {'dateutc': int(NOW.timestamp() * 1000), 'tempf': 42}}]).encode()


class AmbientRestTests(unittest.TestCase):
    def test_mocked_200_selects_and_normalizes(self):
        calls = []
        result = fetch_ambient_observation(lambda **kw: (calls.append(kw) or (200, DATA)),
            mac_address='aa:bb:cc:dd:ee:01', now=NOW, clock=lambda: 0.0)
        self.assertEqual(result.observation.temp_f, 42)
        self.assertEqual(calls, [{'timeout': 3.0}])

    def test_retry_429_5xx_once_then_succeed_or_safe_fail(self):
        for status in (429, 500, 503):
            calls = []
            def transport(**kw):
                calls.append(1)
                return (status, b'secret') if len(calls) == 1 else (200, DATA)
            self.assertEqual(fetch_ambient_observation(transport, mac_address='AA:BB:CC:DD:EE:01', now=NOW).observation.temp_f, 42)
            self.assertEqual(len(calls), 2)
            with self.assertRaises(FetchError) as e:
                fetch_ambient_observation(lambda **kw: (status, b'api_key=SECRET'), mac_address='AA:BB:CC:DD:EE:01', now=NOW)
            self.assertEqual(str(e.exception), 'upstream_unavailable')
            self.assertNotIn('SECRET', str(e.exception))

    def test_timeout_retry_and_redaction(self):
        calls = []
        def transport(**kw):
            calls.append(kw)
            raise TimeoutError('https://example.invalid/?api_key=SECRET')
        with self.assertRaises(FetchError) as e:
            fetch_ambient_observation(transport, mac_address='AA:BB:CC:DD:EE:01', now=NOW)
        self.assertEqual(len(calls), 2)
        self.assertEqual(str(e.exception), 'request_timeout')
        self.assertNotIn('SECRET', repr(e.exception))

    def test_bad_malformed_oversize_and_limits(self):
        cases = [((200, b'{'), 'malformed_response'), ((200, b'[' + b'9' * 5000 + b']'), 'malformed_response'),
                 ((200, b'[' * 2000 + b'0' + b']' * 2000), 'invalid_device_data'),
                 ((200, DATA+b' ' * 20), 'response_too_large'),
                 ((401, b'url?key=SECRET'), 'upstream_rejected')]
        for response, code in cases:
            with self.subTest(code=code), self.assertRaises(FetchError) as e:
                fetch_ambient_observation(lambda **kw: response, mac_address='AA:BB:CC:DD:EE:01', now=NOW, max_bytes=10 if code == 'response_too_large' else 10000)
            # Deeply nested JSON can hit the decoder recursion guard before
            # device validation on some Python versions, and is safely
            # classified as malformed_response there.
            accepted = {'invalid_device_data', 'malformed_response'} if code == 'invalid_device_data' else {code}
            self.assertIn(str(e.exception), accepted)
            self.assertNotIn('SECRET', repr(e.exception))
        for args in ({'timeout': 0}, {'timeout': 11}, {'max_bytes': 0}, {'max_bytes': 1_000_001}, {'retries': 2}):
            with self.assertRaises(FetchError):
                fetch_ambient_observation(lambda **kw: (200, DATA), mac_address='AA:BB:CC:DD:EE:01', now=NOW, **args)

    def test_json_recursion_error_is_sanitized_without_chaining(self):
        secret = 'response secret and URL?api_key=private'
        with patch('cwop.ambient_rest.json.loads', side_effect=RecursionError(secret)):
            with self.assertRaises(FetchError) as caught:
                fetch_ambient_observation(lambda **kw: (200, b'[]'), mac_address='AA:BB:CC:DD:EE:01', now=NOW)
        self.assertEqual(str(caught.exception), 'malformed_response')
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn(secret, repr(caught.exception))

    def test_streamed_reader_transport_error_is_allowlisted_and_chainless(self):
        secret = 'private-sentinel-in-reader-error'

        def read_chunk(*, timeout):
            try:
                raise RuntimeError(secret)
            except RuntimeError as cause:
                raise TransportError(secret) from cause

        with self.assertRaises(FetchError) as caught:
            fetch_ambient_observation(
                lambda **kwargs: (200, read_chunk),
                mac_address='AA:BB:CC:DD:EE:01', now=NOW,
                clock=lambda: 0.0)
        self.assertEqual(str(caught.exception), 'transport_failure')
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertNotIn(secret, repr(caught.exception))

    def test_transport_error_with_non_string_code_is_sanitized(self):
        secret = 'private-sentinel'

        def transport(**kwargs):
            try:
                raise RuntimeError(secret)
            except RuntimeError as cause:
                raise TransportError([secret]) from cause

        with self.assertRaises(FetchError) as caught:
            fetch_ambient_observation(transport, mac_address='AA:BB:CC:DD:EE:01',
                                      now=NOW, clock=lambda: 0.0)
        self.assertEqual(str(caught.exception), 'transport_failure')
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertNotIn(secret, repr(caught.exception))


if __name__ == '__main__':
    unittest.main()
