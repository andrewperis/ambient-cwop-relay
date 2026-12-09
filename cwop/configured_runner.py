"""One bounded synthetic cycle joining validated settings and mock response IO.

There is deliberately no default transport. Callers must inject a transport
that honors the timeout and response-size contract. This remains preview-only.
"""
from datetime import timedelta

from .ambient_rest import FetchError, fetch_ambient_observation
from .config_validation import validate_settings
from .core import format_packet, utc
from .cycle import decide_cycle
from .runner import CycleResult


def run_configured_synthetic_cycle(settings, transport, *, now, utc_clock=None,
                                   last_successful_observed_at=None,
                                   not_before=None, deadline=None,
                                   max_bytes=256_000, retries=1,
                                   monotonic_clock=None):
    """Fetch one injected fixture response and return a TEST01/0,0 preview.

    Settings must be the complete mapping accepted by ``validate_settings``.
    Their MAC, timeout, and age bound govern this one adapter call/cycle. Validated
    station/location values are intentionally not used for previews; previews are
    fixed to TEST01 at (0, 0). All failures are reduced to fixed safe reasons.
    Nothing is persisted, transmitted, or retried beyond the adapter's one retry.
    """
    try:
        config = validate_settings(settings)
        selected = fetch_ambient_observation(
            transport,
            mac_address=config.ambient_mac,
            now=now,
            timeout=config.request_timeout_seconds,
            max_bytes=max_bytes,
            retries=retries,
            clock=monotonic_clock,
        )
        # Fetch/parse time can age an observation beyond its allowed maximum.
        # Re-sample UTC after fetching and fail closed before producing a preview.
        decision_now = utc_clock() if utc_clock is not None else now
        # A broken or reversed wall clock must never make an older sample look
        # younger. utc() also rejects naive/non-datetime timestamps fail-closed.
        if utc(decision_now) < utc(now):
            raise ValueError('UTC clock moved backwards')
        decision = decide_cycle(
            observed_at=selected.observation.observed_at,
            now=decision_now,
            last_successful_observed_at=last_successful_observed_at,
            max_age=timedelta(seconds=config.max_age_seconds),
            not_before=not_before,
            deadline=deadline,
        )
        if decision.action == 'defer':
            return CycleResult('defer', decision.reason)
        if decision.action != 'preview':
            return CycleResult('skip', decision.reason)
        packet = format_packet(selected.observation, now=decision_now, station_id='TEST01',
                               latitude=0, longitude=0)
        return CycleResult('preview', decision.reason, packet, selected.omitted)
    except FetchError:
        return CycleResult('validation_error', 'synthetic_fetch_failed')
    except Exception:
        # No exception text or input values may cross the integration boundary.
        return CycleResult('validation_error', 'invalid_synthetic_cycle_input')
