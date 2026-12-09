"""Pure, synthetic-only one-cycle orchestration. Never performs transport."""
from dataclasses import dataclass
from typing import Literal

from .core import ValidationError, format_packet
from .cycle import decide_cycle
from .device_selection import select_ambient_rest_last_data


@dataclass(frozen=True)
class CycleResult:
    outcome: Literal['preview', 'skip', 'defer', 'validation_error']
    reason: str
    packet_preview: str | None = None
    omitted_fields: tuple[str, ...] = ()


def run_synthetic_cycle(devices, *, mac_address: str, now,
                        last_successful_observed_at=None, max_age=None,
                        not_before=None, deadline=None) -> CycleResult:
    """Select from an in-memory REST-shaped fixture, classify, then format locally.

    The only produced packet uses TEST01 at 0,0. `skip` means cycle-level
    duplicate/deadline/future; data rejected earlier by normalization is a
    `validation_error` (including >10-minute stale and >60-second future input).
    Inputs are synthetic by caller discipline, not independently attested;
    a preview can include caller-supplied measurements.
    no unsuccessful result contains packet text. Caller owns all input/state.
    """
    try:
        selected = select_ambient_rest_last_data(devices, mac_address=mac_address, now=now)
        kwargs = dict(observed_at=selected.observation.observed_at, now=now,
                      last_successful_observed_at=last_successful_observed_at,
                      not_before=not_before, deadline=deadline)
        if max_age is not None:
            kwargs['max_age'] = max_age
        decision = decide_cycle(**kwargs)
        if decision.action == 'defer':
            return CycleResult('defer', decision.reason)
        if decision.action != 'preview':
            return CycleResult('skip', decision.reason)
        packet = format_packet(selected.observation, now=now, station_id='TEST01',
                               latitude=0, longitude=0)
        return CycleResult('preview', decision.reason, packet, selected.omitted)
    except (ValidationError, TypeError, ValueError, OverflowError):
        # Never echo fixture content, identifiers, exception text, or credentials.
        return CycleResult('validation_error', 'invalid_synthetic_cycle_input')
