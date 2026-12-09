"""Fixed-endpoint, one-request HTTPS transport for the opt-in preflight.

This module is intentionally isolated from the synthetic CLI and the core
weather code. It accepts no URL or host override, uses no proxy discovery,
redirect handling, retry, or HTTP fallback, and sanitizes every transport error.
Its synchronous timeout/deadline checks are cooperative: they cannot interrupt
blocking DNS or Python calls already in progress.
"""
import http.client
import math
import ssl
import time
from urllib.parse import urlencode

from .bounded_transport import TransportError, collect_chunks


AMBIENT_HOST = 'rt.ambientweather.net'
AMBIENT_PATH = '/v1/devices'
RESPONSE_CAP_BYTES = 256_000
READ_CHUNK_BYTES = 8_192
CHUNK_LINE_BYTES = 8_192
CHUNK_TRAILER_BYTES = 16_384
CHUNK_TRAILER_LINES = 64
MAX_SINGLE_CHUNK_BYTES = 1_000_000
RESPONSE_HEADER_LINE_BYTES = 8_192
RESPONSE_HEADER_BYTES = 16_384
RESPONSE_HEADER_LINES = 64


class _BoundedHTTPResponse(http.client.HTTPResponse):
    """Bounded HTTP headers and strict chunk framing for sized body reads."""
    def _read_status_line(self):
        line = self.fp.readline(RESPONSE_HEADER_LINE_BYTES + 1)
        if (not line or len(line) > RESPONSE_HEADER_LINE_BYTES
                or not line.endswith(b'\r\n')):
            raise TransportError('invalid_response')
        parts = line[:-2].split(None, 2)
        if len(parts) < 2 or parts[0] not in (b'HTTP/1.0', b'HTTP/1.1'):
            raise TransportError('invalid_response')
        if len(parts[1]) != 3 or not parts[1].isdigit():
            raise TransportError('invalid_response')
        status = int(parts[1])
        if not 100 <= status <= 999:
            raise TransportError('invalid_response')
        reason = parts[2].decode('iso-8859-1') if len(parts) == 3 else ''
        version = '1.1' if parts[0] == b'HTTP/1.1' else '1.0'
        return version, status, reason

    def _read_header_block(self):
        parsed = {}
        total = 0
        token_chars = b"!#$%&'*+-.^_`|~"
        alpha_numeric = b'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
        for _ in range(RESPONSE_HEADER_LINES):
            line = self.fp.readline(min(RESPONSE_HEADER_LINE_BYTES + 1,
                                        RESPONSE_HEADER_BYTES - total + 1))
            if (not line or len(line) > RESPONSE_HEADER_LINE_BYTES
                    or not line.endswith(b'\r\n')):
                raise TransportError('invalid_response')
            total += len(line)
            if total > RESPONSE_HEADER_BYTES:
                raise TransportError('response_too_large')
            if line == b'\r\n':
                return parsed
            name, separator, value = line[:-2].partition(b':')
            if (not separator or not name or any(
                    byte not in alpha_numeric and byte not in token_chars for byte in name)):
                raise TransportError('invalid_response')
            key = name.decode('ascii').lower()
            parsed.setdefault(key, []).append(value.strip(b' \t').decode('iso-8859-1'))
        raise TransportError('response_too_large')

    def begin(self):
        """Parse only small, bounded HTTP/1.x status and header blocks."""
        if self.headers is not None:
            return
        for _ in range(5):
            version, status, reason = self._read_status_line()
            raw_headers = self._read_header_block()
            if status != 100:
                break
        else:
            raise TransportError('invalid_response')

        for name in ('content-length', 'transfer-encoding'):
            if len(raw_headers.get(name, ())) > 1:
                raise TransportError('invalid_response')
        transfer_encoding = raw_headers.get('transfer-encoding', [None])[0]
        content_length = raw_headers.get('content-length', [None])[0]
        if transfer_encoding is not None and content_length is not None:
            raise TransportError('invalid_response')
        if transfer_encoding is not None and transfer_encoding.lower() != 'chunked':
            raise TransportError('invalid_response')

        self.version = 11 if version == '1.1' else 10
        self.status = self.code = status
        self.reason = reason
        self.headers = {name: ', '.join(values) for name, values in raw_headers.items()}
        self.msg = self.headers
        self.chunked = transfer_encoding is not None
        self.chunk_left = None
        if self.chunked:
            self.length = None
        elif content_length is None:
            self.length = None
        else:
            if not content_length.isascii() or not content_length.isdigit():
                raise TransportError('invalid_response')
            if len(content_length) > 10:
                raise TransportError('response_too_large')
            self.length = int(content_length)
            if self.length > MAX_SINGLE_CHUNK_BYTES:
                raise TransportError('response_too_large')
        if (status in (204, 304) or 100 <= status < 200 or self._method == 'HEAD'):
            self.length = 0
        self.will_close = self._check_close()
        if not self.will_close and not self.chunked and self.length is None:
            self.will_close = True

    def _read_next_chunk_size(self):
        line = self.fp.readline(CHUNK_LINE_BYTES + 1)
        if len(line) > CHUNK_LINE_BYTES or not line.endswith(b'\r\n'):
            raise TransportError('invalid_response')
        token = line[:-2].split(b';', 1)[0]
        if not token or len(token) > 6 or any(
                byte not in b'0123456789abcdefABCDEF' for byte in token):
            raise TransportError('invalid_response')
        size = int(token, 16)
        if size > MAX_SINGLE_CHUNK_BYTES:
            raise TransportError('response_too_large')
        return size

    def _get_chunk_left(self):
        """Require the CRLF delimiter after each bounded chunk payload."""
        chunk_left = self.chunk_left
        if chunk_left == 0:
            if self._safe_read(2) != b'\r\n':
                raise TransportError('invalid_response')
            chunk_left = None
        if chunk_left is None:
            chunk_left = self._read_next_chunk_size()
            if chunk_left == 0:
                self._read_and_discard_trailer()
                self._close_conn()
                chunk_left = None
        self.chunk_left = chunk_left
        return chunk_left

    def _read_and_discard_trailer(self):
        total = 0
        for _ in range(CHUNK_TRAILER_LINES):
            line = self.fp.readline(min(CHUNK_LINE_BYTES + 1,
                                        CHUNK_TRAILER_BYTES - total + 1))
            if (not line or len(line) > CHUNK_LINE_BYTES
                    or not line.endswith(b'\r\n')):
                raise TransportError('invalid_response')
            total += len(line)
            if total > CHUNK_TRAILER_BYTES:
                raise TransportError('response_too_large')
            if line == b'\r\n':
                return
        raise TransportError('response_too_large')


class AmbientCredentials:
    """In-memory key pair whose representations never reveal either value."""
    __slots__ = ('_api_key', '_application_key')

    def __init__(self, api_key, application_key):
        self._api_key = api_key
        self._application_key = application_key

    def __repr__(self):
        return 'AmbientCredentials(<redacted>)'

    def __str__(self):
        return 'AmbientCredentials(<redacted>)'


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


class _CheckedClock:
    def __init__(self, clock):
        self._clock = clock
        self._previous = None

    def __call__(self):
        try:
            value = self._clock()
        except Exception:
            raise TransportError('clock_failure') from None
        if not _finite_number(value):
            raise TransportError('clock_failure')
        if self._previous is not None and value < self._previous:
            raise TransportError('clock_failure')
        self._previous = value
        return value


def _remaining(clock, deadline):
    try:
        left = deadline - clock()
    except Exception:
        raise TransportError('clock_failure') from None
    if not _finite_number(left):
        raise TransportError('clock_failure')
    if left <= 0:
        raise TransportError('request_timeout')
    return left


def _response_socket(connection, response):
    sock = getattr(connection, 'sock', None)
    if sock is not None:
        return sock
    # CPython's http.client transfers a close-delimited socket to HTTPResponse
    # and clears connection.sock. Its standard-library response owns the socket.
    fp = getattr(response, 'fp', None)
    raw = getattr(fp, 'raw', None)
    sock = getattr(raw, '_sock', None)
    if sock is None:
        raise TransportError('transport_failure')
    return sock


def _check_content_length_complete(response):
    remaining_length = getattr(response, 'length', None)
    if (isinstance(remaining_length, int)
            and not isinstance(remaining_length, bool)
            and remaining_length > 0):
        raise TransportError('invalid_response')


def make_ambient_https_transport(credentials, *, clock=None,
                                 connection_factory=None,
                                 max_bytes=RESPONSE_CAP_BYTES):
    """Return a single-use-compatible transport for ``fetch_ambient_observation``.

    The factory parameter is private-test support, not a host/URL selector. A
    production caller uses the fixed stdlib HTTPSConnection and verified TLS.
    Each invocation performs one HTTPS GET and reads only a bounded 200 body.
    """
    if not isinstance(credentials, AmbientCredentials):
        raise TransportError('invalid_transport')
    secret_values = (credentials._api_key, credentials._application_key)
    if any(type(value) is not str or not value.strip() or len(value) > 512
           or any(ord(character) < 32 or ord(character) == 127 for character in value)
           for value in secret_values):
        raise TransportError('invalid_credentials')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 1_000_000:
        raise TransportError('invalid_size_limit')
    source_clock = clock if clock is not None else time.monotonic
    factory = connection_factory if connection_factory is not None else http.client.HTTPSConnection

    def transport(*, timeout):
        if not _finite_number(timeout) or not 0 < timeout <= 10:
            raise TransportError('invalid_timeout')
        checked_clock = _CheckedClock(source_clock)
        try:
            deadline = checked_clock() + timeout
        except Exception:
            raise TransportError('clock_failure') from None
        if not _finite_number(deadline):
            raise TransportError('clock_failure')

        connection = None
        response = None
        try:
            remaining = _remaining(checked_clock, deadline)
            context = ssl.create_default_context()
            if context.check_hostname is not True or context.verify_mode != ssl.CERT_REQUIRED:
                raise TransportError('transport_failure')
            remaining = _remaining(checked_clock, deadline)
            query = urlencode((
                ('apiKey', credentials._api_key),
                ('applicationKey', credentials._application_key),
            ))
            path = AMBIENT_PATH + '?' + query
            connection = factory(AMBIENT_HOST, timeout=remaining, context=context)
            # Keep each blocking socket operation within the remaining budget.
            connection.set_debuglevel(0)
            connection.response_class = _BoundedHTTPResponse
            remaining = _remaining(checked_clock, deadline)
            connection.timeout = remaining
            connection.connect()
            remaining = _remaining(checked_clock, deadline)
            connection.sock.settimeout(remaining)
            connection.timeout = remaining
            connection.request('GET', path, headers={
                'Accept': 'application/json',
                'Accept-Encoding': 'identity',
                'User-Agent': 'cwop-readonly-preflight/1.0',
            })
            remaining = _remaining(checked_clock, deadline)
            connection.sock.settimeout(remaining)
            connection.timeout = remaining
            response = connection.getresponse()
            remaining = _remaining(checked_clock, deadline)
            if response.status != 200:
                # Do not inspect or return error headers or body. Redirects are
                # rejected like every other non-200 response, never followed.
                return response.status, b''

            received = [0]

            def read_chunk(*, timeout):
                if not _finite_number(timeout) or timeout <= 0:
                    raise TimeoutError
                is_closed = getattr(response, 'isclosed', None)
                if callable(is_closed) and is_closed():
                    _check_content_length_complete(response)
                    return b''
                try:
                    remaining_time = min(timeout, _remaining(checked_clock, deadline))
                    _response_socket(connection, response).settimeout(remaining_time)
                    amount = min(READ_CHUNK_BYTES, max_bytes - received[0] + 1)
                    chunk = response.read(amount)
                except TransportError:
                    raise
                except TimeoutError:
                    raise
                except Exception:
                    raise RuntimeError from None
                if not isinstance(chunk, bytes) or len(chunk) > amount:
                    raise TransportError('invalid_response')
                if not chunk:
                    # http.client may signal premature Content-Length EOF as
                    # b'' rather than IncompleteRead. Do not parse truncated,
                    # but otherwise-valid JSON as a complete response.
                    _check_content_length_complete(response)
                received[0] += len(chunk)
                return chunk

            body = collect_chunks(read_chunk, clock=checked_clock,
                                  deadline=deadline, max_bytes=max_bytes)
            return response.status, body
        except TransportError:
            raise
        except TimeoutError:
            raise TransportError('request_timeout') from None
        except Exception:
            # http.client errors may contain the complete query string.
            raise TransportError('transport_failure') from None
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    return transport
