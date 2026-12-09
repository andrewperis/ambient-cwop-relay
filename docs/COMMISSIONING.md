# One-shot CWOP commissioning (not enabled)

The normal Cloud Run service and dry-run path never import the one-shot sender.
The scheduler remains off. The only entry point is a deliberately armed,
private job with one task, **zero retries**, and a hard task timeout. Its
default invocation performs no I/O. There is no recurring/live mode here.

Before commissioning: verify the registered CWOP ID, the Ambient device pin,
the exact coordinates approved for public reporting, and that no other
uploader is submitting for that station. Use the dedicated non-ham CWOP
endpoint documented by [NWS](https://www.weather.gov/media/epz/mesonet/CWOP-Cumulus.pdf),
not an ordinary APRS-IS server. The first report contains only fresh outdoor
temperature and humidity, the station ID, observation time and coordinates.
Wind, gust, rain, and pressure stay omitted.

An operator with separate create permission may arm **one existing-purpose**
document in `cwop_commissioning_v1/<station>` only after permission to send that
report. The initial document fields are `state: armed`, `binding` (from
`authorization_binding(settings, permit, project=project_id)` with the exact settings and a fresh
32-hex permit held securely), `approved_at` and `expires_at` (UTC, at most
15 minutes apart). Runtime is update-only and never arms, resets, creates, or
deletes a document. A missing or malformed document stops before Ambient.
The private job must supply both approval environment values, configure `CWOP_STATE_PROJECT` with your own
Google Cloud project ID, and keep the web
and dry-run flags set to 0. Never put the permit, credentials or packet in
command history, logs, source, or a review comment.

The job reads one eligible observation and must confirm an exact-version
Firestore update to `attempted_unknown` before it resolves the CWOP address
or opens TCP. It checks recency and permit expiry again immediately before the
single weather write. A lost Firestore acknowledgement, timeout, bad
acknowledgement, or process failure is not retried. Preserve the consumed
document and do not re-arm it to clear an apparent failure. Watch for the
report in [CWOP or MADIS](https://www.weather.gov/fgz/cwop) and correlate station,
observation time and measurements. Even a successful socket write is **not**
receipt or NOAA ingestion. If there is no independent match, review the
outcome rather than sending again. Continuous operation is a separate design
and approval, with replay state, monitoring and a cost check.

## Separately approved rain-and-pressure report

The first report's permit cannot authorize a richer report. Use a new
authorization only after the first report has been reviewed. The
`ws2000_rain_pressure_v1` mode uses the distinct
`cwop_commissioning_rain_pressure_v1/<station>` ledger and the
`I_APPROVE_ONE_CWOP_VERIFIED_RAIN_PRESSURE_REPORT` confirmation, with
`CWOP_ONE_SHOT_MODE=ws2000_rain_pressure_v1`. Bind the approved reset,
IANA timezone, and verified sensor elevation using
`authorization_binding(settings, permit, project=project_id, scope=RainPressureScope.from_config(environ))`.
The original ledger stays untouched. Never reuse a prior permit for this mode.

A qualified packet contains temperature and humidity plus the trailing hour
of rain, rain since verified local midnight, and corrected altimeter pressure.
If any is unavailable, stop before consuming the permit. Wind and rolling
24-hour rain are excluded even if the provider starts supplying them.
Retry and receipt rules are unchanged. This private job is not itself a recurring deployment.

## Fresh confirmation for the scheduled relay

Before enabling recurring publishing, use the separately armed
`ws2000_rain_pressure_v2` mode described in the [scheduled runbook](SCHEDULED_WEATHER.md).
Use the same project ID, exact settings, station and calibration, a new permit,
and the v2 scope when computing its binding. The v2 job requires a prior
consumed v1 record and a fresh observation at least five minutes newer. It can
try another address for the documented CWOP host only before a weather write;
it never retries an ambiguous write. Confirm the v2 report independently before
initializing the recurring watermark.
