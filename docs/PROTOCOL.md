# Protocol and field decisions

References checked 2026-11-08. These are source documents, not live station requests.

1. [APRS Working Group protocol reference 1.0.1](https://www.aprs.org/doc/APRS101.PDF),
   chapter 12 (printed pp. 62–66), and time/position chapters: packet structure,
   missing-data representation and weather encodings.
2. [Ambient-maintained Device Data Specs](https://github.com/ambient-weather/api-docs/wiki/Device-Data-Specs)
   and [REST API blueprint](https://github.com/ambient-weather/api-docs/blob/master/apiary.apib):
   raw field definitions, timing and device identity.
3. [CWOP-authored guide, mirrored PDF](https://manuals.plus/m/eb1340eb4d92e991c37e50a5e7fee85f10029dae24c1ae789dd3d8a251ff8b71.pdf),
   printed pp. 23–24, 39–42: altimeter standard and APRS examples/window discussion.
   This is the authored guide hosted by a third party, not a new third-party protocol.
   The canonical wxqa.com FAQ could not be fetched (timeout/502); current transport
   requirements remain a later verification gate. Legacy endpoints in the guide are
   intentionally not copied into code.
4. [NWS CWOP overview](https://www.weather.gov/fgz/cwop): siting and independent
   CWOP/MADIS checks. No station lookup was performed.

Context7 was available and searched for Ambient Weather API. It returned unrelated
weather products; none was substituted. This slice uses Python's standard library,
no third-party SDK or cloud API. Ambient's maintained source docs were used instead.

## Encoding contract

The generic rules below remain the default. The deliberately opt-in
[WS-2000 recurring station profile](SCHEDULED_WEATHER.md#station-native-wind-policy)
can carry station-native wind without labeling it internally as windowed.

The APRS uncompressed positioned [DIR/SPD extension](https://www.aprs.org/doc/APRS101.PDF#page=37)
uses degrees and whole knots for one-minute mean wind. The verified source value is
kept in mph and converted only at encoding. The separate `g` field remains mph
for the preceding five-minute gust peak. Temperature is in Fahrenheit, rainfall in
hundredths of an inch, humidity in percent (`00` denotes saturation), and pressure
in tenths of hPa. Rain fields describe
the last hour, rolling 24 hours, and local midnight onward separately. Unknown
mandatory slots use dots; optional measurements are omitted.

The preview uses `/ddhhmmz` (UTC, non-messaging position report), uncompressed
latitude/longitude and the weather symbol, preceded by an APRS text header.
Observation time is retained so delayed samples are not relabeled as current.
Decimal rounding is half away from zero; position carries across minute boundaries.
Field overflow rejects rather than truncates or saturates.

## Ambient decisions

| Input | Decision |
| --- | --- |
| `dateutc` | Epoch milliseconds; require integer and timezone-aware comparison. |
| `tempf`, `humidity` | Outdoor measurements; map and validate. |
| `winddir`, `windspeedmph` | Instantaneous, not a one-minute mean; omit. |
| `windspdmph_avg2m`, `winddir_avg2m`, ten-minute averages | Different window; omit. |
| `windgustmph` | API wiki says ten-minute maximum; omit for five-minute APRS gust. |
| `maxdailygust` | Daily window; omit. |
| `hourlyrainin` | API wiki calls it a rate in in/hr; not proven rolling accumulation. Omit. |
| `24hourrainin` | Label alone does not establish complete rolling coverage across outages; omit pending device verification. |
| `dailyrainin` | Midnight/reset/timezone and coverage unverified; omit. |
| `baromrelin` | Relative pressure; not proof of CWOP altimeter/QNH. Omit. |
| `baromabsin` | Absolute pressure; no verified elevation/reduction derivation. Omit. |

CWOP calls for altimeter pressure, distinct from temperature-dependent sea-level
pressure reduction. Do not relabel relative/sea-level pressure as altimeter or
convert without validated station pressure, sensor elevation and a reviewed formula.
Ambient support's upload-protocol page also describes gust differently from the REST
wiki; this reinforces the need to verify the actual device/firmware and data path.

Future accumulation must establish full interval coverage, timezone/DST midnight,
resets and outage handling. Never derive rolling rainfall from daily totals alone.
Sparse five-/30-minute history cannot reconstruct a one-minute wind mean or prove a
five-minute peak. Circular/vector direction averaging requires appropriate samples.

## Local quality policy

Reject ages over 600 seconds or more than 60 seconds in the future; these thresholds
are conservative prototype policy, not claimed network acceptance rules. Validate
finite numeric types (no booleans/strings), representable ranges and coordinates.
Temperature range is -99 to 150°F, humidity 1–100%, wind/gust 0–250 mph, rain 0–9.99 in,
altimeter 800–1100 hPa. These guards do not establish sensor accuracy. Humidity zero
is rejected because it must never become APRS's saturation code. More stringent
station-specific plausibility, stuck-sensor and cross-field QC remain future work.
