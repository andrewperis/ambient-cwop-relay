"""Synthetic WSGI contract tests. All preflight callbacks are injected fakes."""
from io import BytesIO
import threading
import unittest
import subprocess
import sys

from cwop.ambient_preflight import PreflightReport
from cwop.service import PreflightApplication, PreflightGate


class ExplodingMapping(dict):
    def get(self, *args, **kwargs):
        raise AssertionError('health route inspected service configuration')


class ServiceTests(unittest.TestCase):
    def call(self, app, method='GET', path='/healthz', query='', length='0', body=b'', stream=None, **extra):
        result = {}
        environ = {
            'REQUEST_METHOD': method, 'PATH_INFO': path, 'QUERY_STRING': query,
            'CONTENT_LENGTH': length, 'wsgi.input': BytesIO(body) if stream is None else stream,
            **extra,
        }
        def start_response(status, headers):
            result['status'] = status
            result['headers'] = dict(headers)
        result['body'] = b''.join(app(environ, start_response))
        return result

    def test_health_get_head_static_no_config_or_callback(self):
        calls = []
        app = PreflightApplication(lambda: calls.append(True), ExplodingMapping())
        get = self.call(app)
        head = self.call(app, 'HEAD')
        self.assertEqual(get['status'], '200 OK')
        self.assertEqual(get['body'], b'{"status":"ok"}')
        self.assertEqual(head['status'], '200 OK')
        self.assertEqual(head['body'], b'')
        self.assertEqual(head['headers']['Content-Length'], str(len(get['body'])))
        self.assertEqual(calls, [])

    def test_explicit_empty_framing_without_body_read(self):
        class NoRead:
            def read(self, *args, **kwargs):
                raise AssertionError('app read WSGI input')
        calls = []
        app = PreflightApplication(lambda: calls.append(1) or PreflightReport('observation_validated', 'fresh_selected_observation'), {'CWOP_SERVICE_ENABLED': '1'})
        response = self.call(app, 'POST', '/preflight', stream=NoRead(), **{'wsgi.input_terminated': True})
        self.assertEqual(response['status'], '200 OK')
        self.assertEqual(calls, [1])

    def test_transfer_encoding_is_rejected_before_callback(self):
        calls = []
        app = PreflightApplication(lambda: calls.append(1), {'CWOP_SERVICE_ENABLED': '1'})
        response = self.call(app, 'POST', '/preflight', HTTP_TRANSFER_ENCODING='chunked')
        self.assertEqual(response['status'], '400 Bad Request')
        self.assertEqual(calls, [])

    def test_cold_service_import_and_health_do_not_load_or_read_preflight_config(self):
        code = """
import sys
from io import BytesIO
from cwop.service import PreflightApplication
assert 'cwop.ambient_preflight' not in sys.modules
class NeverRead(dict):
    def get(self, *args, **kwargs): raise AssertionError('configuration read')
app = PreflightApplication(environ=NeverRead())
response = {}
body = b''.join(app({'REQUEST_METHOD':'GET','PATH_INFO':'/healthz','QUERY_STRING':'','CONTENT_LENGTH':'0','wsgi.input':BytesIO()}, lambda status, headers: response.update(status=status)))
assert response['status'] == '200 OK' and body == b'{\"status\":\"ok\"}'
assert 'cwop.ambient_preflight' not in sys.modules
"""
        completed = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_rejects_paths_methods_queries_and_bodies_before_callback(self):
        calls = []
        app = PreflightApplication(lambda: calls.append(True) or PreflightReport('observation_validated', 'fresh_selected_observation'), {'CWOP_SERVICE_ENABLED': '1'})
        cases = [
            ('POST', '/other', '', '0', b''),
            ('GET', '/preflight', '', '0', b''),
            ('POST', '/preflight', 'x=secret', '0', b''),
            ('POST', '/preflight', '', '1', b'x'),
            ('POST', '/preflight', '', 'nope', b''),
            ('POST', '/preflight', '', None, b''),
        ]
        for method, path, query, length, body in cases:
            result = self.call(app, method, path, query, length, body)
            self.assertNotEqual(result['status'], '200 OK')
        self.assertEqual(calls, [])

    def test_disabled_and_fixed_sanitized_result(self):
        calls = []
        disabled = PreflightApplication(lambda: calls.append(1), {})
        self.assertEqual(self.call(disabled, 'POST', '/preflight')['status'], '403 Forbidden')
        app = PreflightApplication(lambda: calls.append(1) or PreflightReport('observation_validated', 'fresh_selected_observation'), {'CWOP_SERVICE_ENABLED': '1'})
        response = self.call(app, 'POST', '/preflight')
        self.assertEqual(response['status'], '200 OK')
        self.assertEqual(response['body'], b'{"outcome":"observation_validated","reason":"fresh_selected_observation"}')
        self.assertEqual(calls, [1])

    def test_manual_preview_mode_refuses_preflight_before_ambient_callback(self):
        calls = []
        app = PreflightApplication(
            lambda: calls.append("preflight") or
                PreflightReport("observation_validated", "fresh_selected_observation"),
            {"CWOP_SERVICE_ENABLED": "1", "CWOP_MANUAL_PREVIEW_ONLY": "1"},
            dry_run_callback=lambda: calls.append("dry-run"))
        response = self.call(app, "POST", "/preflight")
        self.assertEqual(response["status"], "403 Forbidden")
        self.assertEqual(response["body"],
                         b'{"outcome":"blocked","reason":"manual_preview_only"}')
        self.assertEqual(calls, [])

        # The new mode flag does not alter the existing routes unless opted in.
        ordinary = PreflightApplication(
            lambda: calls.append("ordinary") or
                PreflightReport("observation_validated", "fresh_selected_observation"),
            {"CWOP_SERVICE_ENABLED": "1"})
        self.assertEqual(self.call(ordinary, "POST", "/preflight")["status"], "200 OK")
        self.assertEqual(calls, ["ordinary"])

    def test_does_not_expose_callback_result_or_exception(self):
        app = PreflightApplication(lambda: PreflightReport('blocked', 'API KEY raw body MAC'), {'CWOP_SERVICE_ENABLED': '1'})
        response = self.call(app, 'POST', '/preflight')
        self.assertEqual(response['status'], '503 Service Unavailable')
        self.assertNotIn(b'API KEY', response['body'])
        app = PreflightApplication(lambda: (_ for _ in ()).throw(RuntimeError('secret URL')), {'CWOP_SERVICE_ENABLED': '1'})
        response = self.call(app, 'POST', '/preflight')
        self.assertEqual(response['body'], b'{"outcome":"blocked","reason":"preflight_unavailable"}')

    def test_gate_rate_limit_backward_invalid_and_reserve_on_failure(self):
        times = iter([10.0, 10.5, 11.0, 10.0, float('nan')])
        calls = []
        def callback():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('hidden')
            return PreflightReport('observation_validated', 'fresh_selected_observation')
        gate = PreflightGate(callback, lambda: next(times))
        self.assertEqual(gate.run()[0], 503)  # failure still reserves 10.0
        self.assertEqual(gate.run()[0], 429)  # less than a second
        self.assertEqual(gate.run()[0], 200)  # exactly one second later
        self.assertEqual(gate.run()[0], 503)  # backwards
        self.assertEqual(gate.run()[0], 503)  # invalid
        self.assertEqual(len(calls), 2)

    def test_gate_rejects_concurrent_request_without_waiting(self):
        entered = threading.Event()
        release = threading.Event()
        def callback():
            entered.set()
            release.wait(2)
            return PreflightReport('observation_validated', 'fresh_selected_observation')
        gate = PreflightGate(callback, lambda: 10.0)
        result = []
        worker = threading.Thread(target=lambda: result.append(gate.run()[0]))
        worker.start()
        self.assertTrue(entered.wait(1))
        self.assertEqual(gate.run()[0], 409)
        release.set()
        worker.join(2)
        self.assertEqual(result, [200])


class LauncherTests(unittest.TestCase):
    def test_validates_port_and_uses_argument_vector(self):
        from cwop.service_main import command
        args = command({'PORT': '8081'})
        self.assertEqual(args[0:3], ['gunicorn', '--bind', '0.0.0.0:8081'])
        self.assertIn('--workers', args)
        self.assertEqual(args[args.index('--workers') + 1], '1')
        self.assertEqual(args[args.index('--worker-class') + 1], 'sync')
        self.assertEqual(args[args.index('--threads') + 1], '1')
        self.assertEqual(args[args.index('--access-logfile') + 1], '/dev/null')
        for invalid in ('', '0', '65536', '8080;touch /tmp/x', ' 80', '+80'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                command({'PORT': invalid})


if __name__ == '__main__':
    unittest.main()
