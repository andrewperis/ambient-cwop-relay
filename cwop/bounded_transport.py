"""Strictly offline response-stream collector with explicit cooperative bounds.

The reader and monotonic clock are injected. This module has no network client,
URL handling, credentials, retries beyond its generic injected-reader wrapper,
or persistence; callers provide any opener themselves.

IMPORTANT: reads and openers are synchronous and cooperatively bounded only.
Passing ``timeout`` cannot interrupt a blocking caller, and this collector
cannot limit memory allocated by an opener/reader before it returns a chunk.
The byte limit prevents appending oversized returned chunks to this collector's
buffer. This is not a hard-deadline mechanism or a guarantee of live safety.
"""
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class TransportError(Exception):
    """Sanitized failure that never embeds reader exceptions or response data."""
    code: str

    def __str__(self):
        return self.code


class _CheckedClock:
    """Validate finite, nondecreasing samples from an injected monotonic clock."""
    def __init__(self, clock):
        self._clock = clock
        self._previous = None

    def __call__(self):
        try:
            sample = self._clock()
        except Exception:
            raise TransportError('clock_failure') from None
        if not _valid_finite_number(sample):
            raise TransportError('clock_failure')
        if self._previous is not None and sample < self._previous:
            raise TransportError('clock_failure')
        self._previous = sample
        return sample


def _valid_finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def collect_chunks(read_chunk, *, clock, deadline, max_bytes):
    """Collect byte chunks until EOF under an absolute monotonic deadline.

    ``read_chunk(timeout=remaining)`` returns bytes; ``b''`` signals EOF.
    The remaining timeout is recomputed before every read, including the first.
    Limits are checked before appending, so oversized returned content is never
    appended to the collector buffer.

    This is a cooperative bound only: synchronous reads cannot be interrupted,
    and the reader may allocate a returned chunk before this function can check it.
    """
    if not callable(read_chunk) or not callable(clock):
        raise TransportError('invalid_transport')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise TransportError('invalid_size_limit')
    if not _valid_finite_number(deadline):
        raise TransportError('invalid_deadline')
    checked_clock = _CheckedClock(clock)
    result = bytearray()
    while True:
        try:
            remaining = deadline - checked_clock()
        except Exception:
            raise TransportError('clock_failure') from None
        if not _valid_finite_number(remaining):
            raise TransportError('clock_failure')
        if remaining <= 0:
            raise TransportError('request_timeout')
        try:
            chunk = read_chunk(timeout=remaining)
        except TransportError as error:
            safe_codes = {
                'clock_failure', 'request_timeout', 'response_too_large',
                'invalid_response', 'invalid_size_limit', 'invalid_deadline',
                'invalid_transport', 'invalid_timeout', 'invalid_retry_limit',
                'transport_failure',
            }
            supplied_code = error.code
            code = (supplied_code if type(supplied_code) is str
                    and supplied_code in safe_codes else 'transport_failure')
            raise TransportError(code) from None
        except TimeoutError:
            raise TransportError('request_timeout') from None
        except Exception:
            raise TransportError('transport_failure') from None
        try:
            after_read = checked_clock()
        except Exception:
            raise TransportError('clock_failure') from None
        if after_read >= deadline:
            raise TransportError('request_timeout')
        if not isinstance(chunk, bytes):
            raise TransportError('invalid_response')
        if not chunk:
            return bytes(result)
        if len(chunk) > max_bytes - len(result):
            raise TransportError('response_too_large')
        result.extend(chunk)


def collect_with_retries(open_reader, *, clock, total_timeout, max_bytes, retries=1):
    """Open an injected reader and collect under one deadline across retries.

    Only timeout failures are retried. All errors are sanitized. The opener and
    reads are synchronous/cooperative: passed timeouts cannot interrupt blocking
    code or cap allocations that happen inside that code.
    """
    if not callable(open_reader) or not callable(clock):
        raise TransportError('invalid_transport')
    if (not _valid_finite_number(total_timeout)
            or not 0 < total_timeout <= 30):
        raise TransportError('invalid_timeout')
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 2:
        raise TransportError('invalid_retry_limit')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise TransportError('invalid_size_limit')
    checked_clock = _CheckedClock(clock)
    try:
        deadline = checked_clock() + total_timeout
    except Exception:
        raise TransportError('clock_failure') from None
    if not math.isfinite(deadline):
        raise TransportError('invalid_deadline')
    for attempt in range(retries + 1):
        try:
            remaining = deadline - checked_clock()
        except Exception:
            raise TransportError('clock_failure') from None
        if not _valid_finite_number(remaining):
            raise TransportError('clock_failure')
        if remaining <= 0:
            raise TransportError('request_timeout')
        try:
            reader = open_reader(timeout=remaining)
        except TimeoutError:
            if attempt == retries:
                raise TransportError('request_timeout') from None
            continue
        except Exception:
            raise TransportError('transport_failure') from None
        try:
            return collect_chunks(reader, clock=checked_clock, deadline=deadline, max_bytes=max_bytes)
        except TransportError as error:
            if error.code != 'request_timeout' or attempt == retries:
                raise
    raise TransportError('request_timeout')
