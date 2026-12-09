"""Offline-only orchestration for synthetic observations; no transport dependency."""
from dataclasses import dataclass
from typing import Mapping
from .core import ValidationError, format_packet, normalize_ambient, utc
from .provenance import Measurement, adapt_synthetic


@dataclass(frozen=True)
class DryRunResult:
    mode: str
    packet_preview: str
    omitted_fields: tuple[str, ...]


def dry_run(raw: Mapping, measurements: tuple[Measurement, ...], *, now,
            station_id: str = 'TEST01', latitude: float = 0,
            longitude: float = 0, timezone_name: str = 'UTC') -> DryRunResult:
    """Join compatible synthetic stages into a deterministic packet preview.

    All timestamps must refer to the same sample. `station_id` and coordinates default
    to synthetic constants; caller-supplied operational values are rejected.
    """
    if station_id != 'TEST01' or latitude != 0 or longitude != 0:
        raise ValidationError('dry-run accepts synthetic station TEST01 at 0,0 only')
    normalized = normalize_ambient(raw, now=now)
    # A bad provenance timestamp is a stage-integrity failure, not an optional
    # field omission. Check it before adapter validation or fallback can mask it.
    for measurement in measurements:
        if not isinstance(measurement, Measurement):
            raise ValidationError('Measurement required')
        if utc(measurement.measured_at) != utc(normalized.observation.observed_at):
            raise ValidationError('stage timestamp mismatch')
    # When no provenance measurements are supplied, the normalized record itself is
    # the supported measurement set. For nonempty sets, use the strict adapter.
    if measurements:
        try:
            adapted = adapt_synthetic(normalized.observation.observed_at, measurements, now=now,
                                      timezone_name=timezone_name, allow_empty=True)
            b = adapted.observation
            adapted_omissions = adapted.omitted
        except ValidationError:
            raise
    else:
        b = normalized.observation
        adapted_omissions = ()
    a = normalized.observation
    if utc(a.observed_at) != utc(b.observed_at):
        raise ValidationError('stage timestamp mismatch')
    # Provenance adapter owns windowed and direct-QNH fields. Ambient owns only its
    # explicitly mapped temp/humidity values; reconcile equal duplicates, reject conflict.
    fields = ('temp_f', 'humidity_pct')
    values = {}
    for name in fields:
        left, right = getattr(a, name), getattr(b, name)
        if left is not None and right is not None and left != right:
            raise ValidationError(f'conflicting synthetic evidence: {name}')
        values[name] = left if left is not None else right
    from dataclasses import replace
    observation = replace(b, **values)
    packet = format_packet(observation, now=now, station_id='TEST01', latitude=0, longitude=0)
    omissions = tuple(sorted(set(normalized.omitted) |
                             {item.field for item in adapted_omissions}))
    return DryRunResult('OFFLINE_SYNTHETIC_NO_TRANSMIT', packet, omissions)
