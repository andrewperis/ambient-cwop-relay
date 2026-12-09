"""Synthetic-only evidence checking. Does not derive or fetch measurements."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .core import Observation, ValidationError, utc, validate


@dataclass(frozen=True)
class Coverage:
    """Asserted continuous sensor coverage of [start, end), not sparse samples."""
    start: datetime
    end: datetime
    reset: bool = False


@dataclass(frozen=True)
class Measurement:
    field: str
    value: float
    unit: str
    semantic: str
    measured_at: datetime
    source_id: str = 'synthetic-fixture'
    origin: str = 'synthetic'
    coverage: tuple[Coverage, ...] = ()


@dataclass(frozen=True)
class Omission:
    field: str
    reason: str


@dataclass(frozen=True)
class Adapted:
    observation: Observation
    omitted: tuple[Omission, ...]


# Explicit semantics; Ambient raw names are deliberately not accepted here.
CONTRACTS = {
    'temp_f': ('degF', 'outdoor_temperature', None),
    'humidity_pct': ('percent', 'outdoor_relative_humidity', None),
    'wind_direction_1m_deg': ('degrees_true', 'circular_mean_1m', 60),
    'wind_speed_1m_mph': ('mph', 'mean_1m', 60),
    'gust_peak_5m_mph': ('mph', 'peak_5m', 300),
    'rain_last_60m_in': ('inch', 'accumulation_60m', 3600),
    'rain_rolling_24h_in': ('inch', 'accumulation_rolling_24h', 86400),
    'rain_since_local_midnight_in': ('inch', 'accumulation_local_midnight', 'midnight'),
    'altimeter_hpa': ('hPa', 'direct_altimeter_qnh', None),
}


def coverage_reason(segments, start, end):
    if start == end:
        return 'empty_window'
    if not segments:
        return 'missing_coverage'
    if len(segments) > 4096:
        raise ValidationError('too many coverage segments')
    cursor = start
    for segment in segments:
        if not isinstance(segment, Coverage) or type(segment.reset) is not bool:
            raise ValidationError('invalid coverage evidence')
        left, right = utc(segment.start), utc(segment.end)
        if segment.reset:
            return 'reset_in_window'
        if right <= left:
            return 'invalid_interval'
        # Ordering is intentional: do not sort away overlap/duplicate evidence.
        if left != cursor or right > end:
            return 'incomplete_or_overlapping_coverage'
        cursor = right
    return None if cursor == end else 'incomplete_or_overlapping_coverage'


def adapt_synthetic(observed_at: datetime, measurements: tuple[Measurement, ...], *,
                    now: datetime, timezone_name: str = 'UTC',
                    allow_empty: bool = False) -> Adapted:
    """Validate declared evidence and emit only compatible synthetic measurements.

    Coverage assertions must come from a reviewed adapter in a future implementation;
    declarations here do not prove sensor accuracy or sampling cadence. No conversions,
    means, peaks, rainfall differencing, or pressure reductions are calculated.
    """
    end = utc(observed_at)
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValidationError('valid station IANA timezone required') from exc
    if len(measurements) > 32:
        raise ValidationError('too many measurements')
    values, accepted, omissions, seen = {}, {}, [], set()
    for measurement in measurements:
        if not isinstance(measurement, Measurement):
            raise ValidationError('Measurement required')
        if measurement.origin != 'synthetic' or measurement.source_id != 'synthetic-fixture':
            raise ValidationError('only synthetic-fixture evidence is allowed in this stage')
        name = measurement.field
        if not isinstance(name, str) or name in seen:
            raise ValidationError('invalid or duplicate measurement field')
        seen.add(name)
        if name not in CONTRACTS:
            omissions.append(Omission(name, 'unsupported_field'))
            continue
        unit, semantic, duration = CONTRACTS[name]
        reason = None
        if measurement.unit != unit or measurement.semantic != semantic:
            reason = 'unsupported_unit_or_semantic'
        elif utc(measurement.measured_at) != end:
            reason = 'measurement_time_mismatch'
        elif duration is None:
            if measurement.coverage:
                reason = 'unexpected_coverage'
        else:
            if duration == 'midnight':
                local = end.astimezone(zone)
                start = utc(datetime.combine(local.date(), time.min, tzinfo=zone))
            else:
                start = end - timedelta(seconds=duration)
            reason = coverage_reason(measurement.coverage, start, end)
        if reason:
            omissions.append(Omission(name, reason))
        else:
            values[name] = measurement.value
            accepted[name] = measurement
    # Direction and speed must describe the same one-minute sensor coverage.
    direction, speed = 'wind_direction_1m_deg', 'wind_speed_1m_mph'
    if direction in values and (speed not in values or
            accepted[direction].coverage != accepted[speed].coverage):
        del values[direction]
        omissions.append(Omission(direction, 'unpaired_wind_coverage'))
    obs = Observation(end, **values)
    # Keep evidence omissions available to orchestration even when every declared
    # measurement was unusable and the ambient stage supplies the fallback values.
    # Freshness is an invariant even when orchestration elects to use ambient
    # fallback for an entirely omitted provenance set.
    age = (utc(now) - end).total_seconds()
    if age > 600 or age < -60:
        raise ValidationError('stale observation or future clock skew')
    if values or not allow_empty:
        validate(obs, now)
    return Adapted(obs, tuple(omissions))
