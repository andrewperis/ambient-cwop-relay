"""Minimal opt-in WSGI boundary for preflight and discard-only dry-run."""
import json
import math
import os
import threading
import time

_HEALTH = b'{"status":"ok"}'
_RESULTS = {
    (200, 'ok'): b'{"outcome":"observation_validated","reason":"fresh_selected_observation"}',
    (403, 'disabled'): b'{"outcome":"blocked","reason":"service_disabled"}',
    (403, 'manual_preview_only'): b'{"outcome":"blocked","reason":"manual_preview_only"}',
    (400, 'request'): b'{"outcome":"blocked","reason":"invalid_request"}',
    (404, 'not_found'): b'{"outcome":"blocked","reason":"not_found"}',
    (405, 'method'): b'{"outcome":"blocked","reason":"method_not_allowed"}',
    (409, 'busy'): b'{"outcome":"blocked","reason":"request_in_progress"}',
    (429, 'rate'): b'{"outcome":"blocked","reason":"rate_limited"}',
    (503, 'failure'): b'{"outcome":"blocked","reason":"preflight_unavailable"}',
    (403, 'dry_run_disabled'): b'{"outcome":"blocked","reason":"dry_run_disabled"}',
    (503, 'dry_run_failure'): b'{"outcome":"blocked","reason":"dry_run_unavailable"}',
}


class PreflightGate:
    """Shared per-process admission lock and start-rate guard for Ambient reads."""
    def __init__(self, callback, clock=None):
        self._callback = callback
        self._clock = time.monotonic if clock is None else clock
        self._lock = threading.Lock()
        self._last_start = None
        self._last_sample = None

    def run(self, callback=None, success=None, response_builder=None):
        if not self._lock.acquire(blocking=False):
            return 409, _RESULTS[(409, 'busy')]
        try:
            try:
                now = self._clock()
                if (isinstance(now, bool) or not isinstance(now, (int, float))
                        or not math.isfinite(now)
                        or (self._last_sample is not None and now < self._last_sample)):
                    return 503, _RESULTS[(503, 'failure')]
            except Exception:
                return 503, _RESULTS[(503, 'failure')]
            self._last_sample = now
            if self._last_start is not None and now - self._last_start < 1.0:
                return 429, _RESULTS[(429, 'rate')]
            # Reserve before invoking callback, including when it raises.
            self._last_start = now
            try:
                report = (self._callback if callback is None else callback)()
                if success is None:
                    accepted = (getattr(report, 'outcome', None) == 'observation_validated'
                                and getattr(report, 'reason', None) == 'fresh_selected_observation')
                else:
                    accepted = success(report)
                if accepted:
                    body = (_RESULTS[(200, 'ok')] if response_builder is None
                            else response_builder(report))
                    if not isinstance(body, bytes) or len(body) > 1024:
                        return 503, _RESULTS[(503, 'failure')]
                    return 200, body
            except Exception:
                pass
            return 503, _RESULTS[(503, 'failure')]
        finally:
            self._lock.release()


class PreflightApplication:
    def __init__(self, callback=None, environ=None, monotonic_clock=None,
                 dry_run_callback=None):
        self._callback = _run_preflight if callback is None else callback
        self._environ = environ
        self._gate = PreflightGate(self._callback, monotonic_clock)
        self._dry_run_callback = ((lambda: _run_integrated_dry_run(
            os.environ if environ is None else environ)) if dry_run_callback is None
            else dry_run_callback)

    def __call__(self, environ, start_response):
        method = environ.get('REQUEST_METHOD', '')
        path = environ.get('PATH_INFO', '')
        query = environ.get('QUERY_STRING', '')

        if path == '/healthz':
            if method not in ('GET', 'HEAD'):
                return self._reply(start_response, 405, _RESULTS[(405, 'method')])
            if query:
                return self._reply(start_response, 400, _RESULTS[(400, 'request')])
            return self._reply(start_response, 200, _HEALTH, head=method == 'HEAD')

        if path == '/dry-run':
            if method != 'POST':
                return self._reply(start_response, 405, _RESULTS[(405, 'method')])
            if query or not self._empty_body(environ):
                return self._reply(start_response, 400, _RESULTS[(400, 'request')])
            configuration = os.environ if self._environ is None else self._environ
            if configuration.get('CWOP_SERVICE_ENABLED') != '1':
                return self._reply(start_response, 403, _RESULTS[(403, 'disabled')])
            if configuration.get('CWOP_DRY_RUN_ENABLED') != '1':
                return self._reply(start_response, 403, _RESULTS[(403, 'dry_run_disabled')])
            status, body = self._gate.run(
                self._dry_run_callback,
                success=lambda report: (getattr(report, 'outcome', None) == 'dry_run_complete'
                                        and getattr(report, 'reason', None) == 'fake_sender_invoked_no_delivery'
                                        and type(getattr(report, 'packet_preview', None)) is str
                                        and getattr(report, 'packet_format_verified', None) is True),
                response_builder=lambda report: json.dumps({
                    'outcome': report.outcome,
                    'reason': report.reason,
                    'packet_format_verified': report.packet_format_verified,
                    'packet_preview': report.packet_preview,
                }, separators=(',', ':')).encode('ascii'))
            if status == 503:
                body = _RESULTS[(503, 'dry_run_failure')]
            return self._reply(start_response, status, body)

        if path != '/preflight':
            return self._reply(start_response, 404, _RESULTS[(404, 'not_found')])
        if method != 'POST':
            return self._reply(start_response, 405, _RESULTS[(405, 'method')])
        if query:
            return self._reply(start_response, 400, _RESULTS[(400, 'request')])
        if not self._empty_body(environ):
            return self._reply(start_response, 400, _RESULTS[(400, 'request')])
        # Configuration is deliberately inspected only after request validation.
        configuration = os.environ if self._environ is None else self._environ
        if configuration.get('CWOP_SERVICE_ENABLED') != '1':
            return self._reply(start_response, 403, _RESULTS[(403, 'disabled')])
        if configuration.get('CWOP_MANUAL_PREVIEW_ONLY') == '1':
            return self._reply(start_response, 403, _RESULTS[(403, 'manual_preview_only')])
        status, body = self._gate.run()
        return self._reply(start_response, status, body)

    @staticmethod
    def _empty_body(environ):
        raw_length = environ.get('CONTENT_LENGTH')
        if raw_length != '0':
            return False
        if 'HTTP_TRANSFER_ENCODING' in environ:
            return False
        return True

    @staticmethod
    def _reply(start_response, status, body, head=False):
        phrase = {200: 'OK', 400: 'Bad Request', 403: 'Forbidden', 404: 'Not Found',
                  405: 'Method Not Allowed', 409: 'Conflict', 429: 'Too Many Requests',
                  503: 'Service Unavailable'}[status]
        headers = [('Content-Type', 'application/json; charset=utf-8'),
                   ('Content-Length', str(len(body))), ('Cache-Control', 'no-store')]
        start_response(f'{status} {phrase}', headers)
        return [b'' if head else body]


def _run_preflight():
    # Keep service import/health fully isolated; the preflight module (and its
    # configuration/credential path) is imported only for an enabled valid POST.
    from .ambient_preflight import run_ambient_preflight
    return run_ambient_preflight()


def _run_integrated_dry_run(environ=None):
    # Reader, Firestore SDK/client and credentials load only after both gates.
    from .integrated_dry_run import IntegratedDryRun
    return IntegratedDryRun(environ=environ)()


application = PreflightApplication()
