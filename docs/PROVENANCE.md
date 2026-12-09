# Synthetic provenance and completeness adapter

`cwop.provenance.adapt_synthetic(observed_at, measurements, now=..., timezone_name=...)`
returns an `Adapted` observation plus structured `(field, reason)` omissions. It accepts
only `origin='synthetic'` and `source_id='synthetic-fixture'`. These tags are scope
checks, not authentication or proof of sensor identity. No network or credentials are
used. The existing raw Ambient adapter remains unchanged and conservative.

Each frozen `Measurement` carries a canonical field, numeric value, exact unit,
semantic label, timestamp and optional tuple of `Coverage` intervals. `CONTRACTS`
lists accepted labels. Raw Ambient names, unsupported units and unverified pressure
reductions cannot silently map into normalized fields. Direct synthetic QNH in hPa
is supported; relative, station and sea-level pressure are omitted. No conversion
formula or pressure derivation is implemented.

Windowed values need continuous sensor-coverage assertions for the full required
interval, ending at the observation timestamp. Intervals are half-open `[start,end)`,
ordered and exactly contiguous. Gaps, overlaps, duplicates, reversed/empty intervals,
window overshoot, truncation or resets omit that field. A list of sparse observation
timestamps does not establish continuous coverage. This adapter checks assertions;
it does not calculate wind averages, gusts, rain totals or infer missing history.
Limits are 32 measurement entries and 4096 coverage segments per checked window.

Rolling windows use elapsed UTC seconds. Rain since local midnight uses an explicit
IANA timezone and the actual UTC instant of that day's local midnight, respecting DST.
An exactly-midnight empty window is omitted rather than inventing zero. A full,
verified synthetic zero accumulation is retained. Deployment environments would need
reviewed timezone data availability; the current cloud computer has the required data.

Wind direction requires compatible mean speed with exactly matching coverage segment
tuples. This is deliberately strict: differently partitioned but equivalent continuous
intervals currently omit direction. Relaxing this or changing the aggregation contract
is a coordinating architecture decision. No sampling cadence, calibration, placement or
instrument capability is established by passing these checks.

Malformed/duplicate evidence, non-synthetic source tags, invalid timezones, invalid
accepted values, stale/future data or no supported measurements raise `ValidationError`.
Incompatible optional fields are omitted with stable reasons; existing core validation
checks remaining values. Required packet slots still use dots; optional fields are absent.

Example (synthetic only):

```python
from datetime import datetime, timedelta, timezone
from cwop.provenance import Coverage, Measurement, adapt_synthetic

end = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
result = adapt_synthetic(end, (
    Measurement('temp_f', 70, 'degF', 'outdoor_temperature', end),
    Measurement('rain_last_60m_in', 0, 'inch', 'accumulation_60m', end,
                coverage=(Coverage(end - timedelta(hours=1), end),)),
), now=end, timezone_name='UTC')
assert result.observation.rain_last_60m_in == 0
```

The no-transmit hold remains unconditional. Adapter output is not permission to fetch
live data, use real metadata, provision anything or send any packet. The authorized
owner must clear the battery readiness hold before a separately authorized transport
stage. CWOP and MADIS ingestion have not been tested.
