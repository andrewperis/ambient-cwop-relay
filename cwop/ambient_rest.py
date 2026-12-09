"""Bounded Ambient REST response adapter; transport is always caller-injected.

This module has no HTTP client and never constructs a URL or credentials. The
transport contract is ``transport(timeout=seconds) -> (status, body_bytes)``.
"""
import json
import math
import time
from dataclasses import dataclass

from .core import ValidationError
from .device_selection import select_ambient_rest_last_data


@dataclass(frozen=True)
class FetchError(Exception):
    """Safe operational error. Deliberately contains no URL/body/exception."""
    code: str

    def __str__(self):
        return self.code


def fetch_ambient_observation(transport, *, mac_address, now, timeout=3.0,
                              max_bytes=256_000, retries=1, clock=None, normalizer=None):
    """Fetch/validate a mocked ``/v1/devices`` response and select fresh data.

    Retrying is limited to 429, 5xx and timeout exceptions, with at most one
    retry by default. No sleeping/backoff occurs in this offline adapter.
    """
    if not callable(transport):
        raise FetchError('transport_unavailable')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 10:
        raise FetchError('invalid_timeout')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 1_000_000:
        raise FetchError('invalid_size_limit')
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 1:
        raise FetchError('invalid_retry_limit')
    # A streamed injected response is ``(status, read_chunk)``. Its retries and
    # all reads share one monotonic deadline; legacy byte responses remain
    # supported for the existing synthetic fixtures.
    from .bounded_transport import collect_chunks, TransportError
    source_clock = clock if clock is not None else time.monotonic
    previous = [None]

    def checked_clock():
        try:
            sample = source_clock()
            if (isinstance(sample, bool) or not isinstance(sample, (int, float)
                    ) or not math.isfinite(sample)):
                raise ValueError
            if previous[0] is not None and sample < previous[0]:
                raise ValueError
            previous[0] = sample
            return sample
        except Exception:
            raise FetchError('clock_failure') from None

    try:
        start = checked_clock()
        deadline = start + timeout
        if not math.isfinite(deadline):
            raise ValueError
    except Exception:
        raise FetchError('clock_failure') from None
    attempts = retries + 1
    for attempt in range(attempts):
        try:
            # Re-sample even before the first open: setup/scheduling time may
            # have elapsed since the deadline was created.
            before_open = checked_clock()
            # Floating-point addition/subtraction can produce a value a few
            # ulps larger than the original configured timeout.
            remaining = min(timeout, deadline - before_open)
            if remaining <= 0:
                raise FetchError('request_timeout')
            response = transport(timeout=remaining)
        except TimeoutError:
            # Validate the clock even when the opener raises; retries cannot
            # reset the budget or proceed on an invalid/decreasing sample.
            after_error = checked_clock()
            if after_error >= deadline:
                raise FetchError('request_timeout') from None
            if attempt + 1 < attempts:
                continue
            raise FetchError('request_timeout') from None
        except TransportError as error:
            # A concrete transport may report a fixed, sanitized boundary code.
            # Do not let its exception text or cause cross this adapter.
            safe_codes = {
                'clock_failure', 'request_timeout', 'response_too_large',
                'transport_failure', 'invalid_response',
            }
            code = (error.code if type(error.code) is str
                    and error.code in safe_codes else 'transport_failure')
            if code != 'transport_failure':
                raise FetchError(code) from None
            raise FetchError('transport_failure') from None
        except FetchError:
            raise
        except Exception:
            raise FetchError('transport_failure') from None
        # Applies equally to streamed and already-materialized byte responses.
        try:
            after_open = checked_clock()
        except FetchError:
            raise
        if after_open >= deadline:
            raise FetchError('request_timeout')
        if not isinstance(response, tuple) or len(response) != 2:
            raise FetchError('invalid_response')
        status, body = response
        if isinstance(status, bool) or not isinstance(status, int):
            raise FetchError('invalid_response')
        if status == 429 or 500 <= status <= 599:
            if attempt + 1 < attempts:
                continue
            raise FetchError('upstream_unavailable')
        if status != 200:
            raise FetchError('upstream_rejected')
        if callable(body):
            try:
                body = collect_chunks(body, clock=checked_clock, deadline=deadline,
                                      max_bytes=max_bytes)
            except TransportError as error:
                if error.code == 'request_timeout' and attempt + 1 < attempts:
                    continue
                raise FetchError(error.code) from None
        elif not isinstance(body, bytes):
            raise FetchError('invalid_response')
        if len(body) > max_bytes:
            raise FetchError('response_too_large')
        try:
            devices = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise FetchError('malformed_response') from None
        try:
            options = {} if normalizer is None else {'normalizer': normalizer}
            return select_ambient_rest_last_data(devices, mac_address=mac_address, now=now, **options)
        except (ValidationError, TypeError, ValueError, OverflowError):
            raise FetchError('invalid_device_data') from None
    raise FetchError('upstream_unavailable')
