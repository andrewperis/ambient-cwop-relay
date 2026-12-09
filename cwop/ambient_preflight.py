"""Explicit, read-only Ambient Weather observation preflight.

This opt-in boundary validates a pinned Ambient MAC and freshness/timeout
limits, reads the two documented credentials from process environment, and
performs exactly one request. Its sanitized report never includes device
metadata, credentials, packet text, MACs, or station/location values. A
successful observation check is not CWOP readiness or delivery confirmation.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import os
import time

from .ambient_rest import FetchError, fetch_ambient_observation
from .core import ValidationError, utc
from .cycle import decide_cycle
from .device_selection import _MAC


SETTING_ENVIRONMENT = {
    'ambient_mac': 'AMBIENT_WEATHER_DEVICE_MAC',
    'max_age_seconds': 'CWOP_MAX_AGE_SECONDS',
    'request_timeout_seconds': 'CWOP_REQUEST_TIMEOUT_SECONDS',
}
API_KEY_ENVIRONMENT = 'AMBIENT_WEATHER_API_KEY'
APPLICATION_KEY_ENVIRONMENT = 'AMBIENT_WEATHER_APPLICATION_KEY'


@dataclass(frozen=True)
class PreflightSettings:
    """Explicit preflight-only settings; no station ID or coordinates needed."""
    ambient_mac: str
    max_age_seconds: float
    request_timeout_seconds: float


@dataclass(frozen=True)
class PreflightReport:
    """Safe two-field report. It carries no observation or operational identity."""
    outcome: str
    reason: str

    def as_dict(self):
        return {'outcome': self.outcome, 'reason': self.reason}


class _CredentialError(Exception):
    pass


class _CheckedMonotonicClock:
    """Shared finite, nondecreasing clock for the adapter and HTTPS transport."""
    def __init__(self, source):
        self._source = source
        self._previous = None

    def __call__(self):
        try:
            sample = self._source()
        except Exception:
            raise ValueError from None
        if isinstance(sample, bool) or not isinstance(sample, (int, float)):
            raise ValueError
        try:
            finite = math.isfinite(sample)
        except (OverflowError, TypeError, ValueError):
            finite = False
        if not finite or (self._previous is not None and sample < self._previous):
            raise ValueError
        self._previous = sample
        return sample


def _numeric_setting(value, *, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError('invalid Ambient preflight settings')
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ValidationError('invalid Ambient preflight settings') from None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValidationError('invalid Ambient preflight settings')
    return number


def validate_preflight_settings(values):
    """Validate only the explicit, preflight-relevant settings."""
    required = {'ambient_mac', 'max_age_seconds', 'request_timeout_seconds'}
    if isinstance(values, PreflightSettings):
        values = {
            'ambient_mac': values.ambient_mac,
            'max_age_seconds': values.max_age_seconds,
            'request_timeout_seconds': values.request_timeout_seconds,
        }
    if not isinstance(values, Mapping) or set(values) != required:
        raise ValidationError('invalid Ambient preflight settings')
    mac = values.get('ambient_mac')
    if not isinstance(mac, str) or not _MAC.fullmatch(mac):
        raise ValidationError('invalid Ambient preflight settings')
    return PreflightSettings(
        ambient_mac=mac.lower(),
        max_age_seconds=_numeric_setting(values.get('max_age_seconds'), minimum=1, maximum=600),
        request_timeout_seconds=_numeric_setting(values.get('request_timeout_seconds'), minimum=0.1, maximum=10),
    )


def _environment(environ):
    if environ is None:
        return os.environ
    if not isinstance(environ, Mapping):
        raise ValidationError('invalid Ambient preflight settings')
    return environ


def load_preflight_settings(environ=None):
    """Load required settings by named environment variables, without defaults."""
    source = _environment(environ)
    raw = {'ambient_mac': source.get(SETTING_ENVIRONMENT['ambient_mac'])}
    for field in ('max_age_seconds', 'request_timeout_seconds'):
        value = source.get(SETTING_ENVIRONMENT[field])
        try:
            raw[field] = float(value) if isinstance(value, str) else value
        except (OverflowError, TypeError, ValueError):
            raise ValidationError('invalid Ambient preflight settings') from None
    return validate_preflight_settings(raw)


def load_ambient_credentials(environ=None):
    """Read required process secrets without logging or returning their values."""
    source = _environment(environ)
    api_key = source.get(API_KEY_ENVIRONMENT)
    application_key = source.get(APPLICATION_KEY_ENVIRONMENT)
    values = (api_key, application_key)
    if any(type(value) is not str or not value.strip()
           or len(value) > 512
           or any(ord(character) < 32 or ord(character) == 127 for character in value)
           for value in values):
        raise _CredentialError
    # Imported only by this explicit preflight call path. The type's repr is
    # redacted in case a caller accidentally inspects it while testing.
    from .ambient_https import AmbientCredentials
    return AmbientCredentials(api_key, application_key)


def _safe_reason(error):
    code = error.code
    if type(code) is not str:
        return 'preflight_failed'
    return {
        'clock_failure': 'clock_failure',
        'request_timeout': 'request_timeout',
        'response_too_large': 'response_too_large',
        'upstream_rejected': 'upstream_rejected',
        'upstream_unavailable': 'upstream_unavailable',
        'malformed_response': 'invalid_response',
        'invalid_device_data': 'device_data_invalid',
        'transport_failure': 'transport_failure',
        'invalid_response': 'invalid_response',
    }.get(code, 'preflight_failed')


def run_ambient_preflight(settings=None, *, environ=None, utc_clock=None,
                          monotonic_clock=None):
    """Perform one explicitly requested read-only check and return safe status.

    ``settings`` may be a complete mapping with exactly the three preflight
    fields. If omitted, those same fields must be present in process environment.
    Credentials are read only from the two documented environment variables.
    No retry, storage, packet formatting, CWOP connection, or side effect follows.
    """
    try:
        source = _environment(environ)
        config = (load_preflight_settings(source) if settings is None
                  else validate_preflight_settings(settings))
        configured_pin = source.get(SETTING_ENVIRONMENT['ambient_mac'])
        if configured_pin is not None:
            if (not isinstance(configured_pin, str)
                    or not _MAC.fullmatch(configured_pin)
                    or configured_pin.lower() != config.ambient_mac):
                raise ValidationError('conflicting Ambient device pin')
    except Exception:
        return PreflightReport('blocked', 'invalid_settings')
    try:
        credentials = load_ambient_credentials(source)
    except Exception:
        return PreflightReport('blocked', 'credentials_missing_or_invalid')

    wall_clock = utc_clock if utc_clock is not None else lambda: datetime.now(timezone.utc)
    try:
        initial_now = wall_clock()
        utc(initial_now)
    except Exception:
        return PreflightReport('blocked', 'clock_failure')

    source_monotonic = monotonic_clock if monotonic_clock is not None else time.monotonic
    checked_monotonic = _CheckedMonotonicClock(source_monotonic)
    try:
        from .ambient_https import RESPONSE_CAP_BYTES, make_ambient_https_transport
        transport = make_ambient_https_transport(
            credentials, clock=checked_monotonic, max_bytes=RESPONSE_CAP_BYTES)
        selected = fetch_ambient_observation(
            transport,
            mac_address=config.ambient_mac,
            now=initial_now,
            timeout=config.request_timeout_seconds,
            max_bytes=RESPONSE_CAP_BYTES,
            retries=0,
            clock=checked_monotonic,
        )
        try:
            final_now = wall_clock()
            if utc(final_now) < utc(initial_now):
                return PreflightReport('blocked', 'clock_failure')
        except Exception:
            return PreflightReport('blocked', 'clock_failure')
        decision = decide_cycle(
            observed_at=selected.observation.observed_at,
            now=final_now,
            max_age=timedelta(seconds=config.max_age_seconds),
        )
        if decision.action != 'preview':
            return PreflightReport('blocked', decision.reason)
        return PreflightReport('observation_validated', 'fresh_selected_observation')
    except FetchError as error:
        return PreflightReport('blocked', _safe_reason(error))
    except Exception:
        return PreflightReport('blocked', 'preflight_failed')
