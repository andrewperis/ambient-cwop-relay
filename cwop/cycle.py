"""Pure synthetic polling-cycle decision; this does not poll or persist state."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from .core import ValidationError, utc


@dataclass(frozen=True)
class CycleDecision:
    action: str  # preview, defer, stale, duplicate
    reason: str


def decide_cycle(*, observed_at: datetime, now: datetime,
                 last_successful_observed_at: datetime | None = None,
                 max_age: timedelta = timedelta(minutes=10),
                 not_before: datetime | None = None,
                 deadline: datetime | None = None) -> CycleDecision:
    """Classify one candidate timestamp, with fail-closed time validation.

    "successful" is caller-provided process context, not durable state or delivery
    acknowledgement. Preview means eligible for local preview only, never send.
    Age exactly at max_age and times exactly on scheduling boundaries are accepted.
    """
    try:
        current, observed = utc(now), utc(observed_at)
        previous = utc(last_successful_observed_at) if last_successful_observed_at is not None else None
        start = utc(not_before) if not_before is not None else None
        end = utc(deadline) if deadline is not None else None
        if not isinstance(max_age, timedelta) or max_age < timedelta(0):
            raise ValidationError('max_age must be a non-negative timedelta')
        if start is not None and end is not None and start > end:
            raise ValidationError('not_before must not follow deadline')
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError('invalid cycle time configuration') from exc
    age = current - observed
    if age < timedelta(0):
        return CycleDecision('stale', 'future_observation')
    if age > max_age:
        return CycleDecision('stale', 'observation_too_old')
    if previous is not None and observed <= previous:
        return CycleDecision('duplicate', 'not_newer_than_last_success')
    if end is not None and current > end:
        return CycleDecision('stale', 'deadline_passed')
    if start is not None and current < start:
        return CycleDecision('defer', 'before_not_before')
    return CycleDecision('preview', 'eligible_for_local_preview_only')
