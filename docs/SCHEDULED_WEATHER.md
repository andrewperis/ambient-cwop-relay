# Private recurring CWOP relay

This is a separate, request-based Cloud Run entry point: use Gunicorn with one
worker, `--timeout 30`, and the WSGI target `cwop.scheduled_weather:application`.
Use a dedicated service rather than turning a preview endpoint into a transmitter. Use zero minimum
instances, maximum one instance, concurrency one, a 35-second request timeout,
and a dedicated Scheduler OIDC invoker. Never grant the public invoker role.
Use a single five-minute UTC Scheduler job with retry count zero, initially
paused, using `POST /scheduled-weather` without a body and the service URL as
the OIDC audience. Configure the exact short Scheduler job name in
`CWOP_SCHEDULER_JOB_NAME`. Scheduler headers select a slot; IAM, not the
headers, authenticates callers. Signed health and unsigned endpoint-denial
checks should pass before enabling the job.

## Commission and enable

1. Preserve previous commissioning records. The new test mode
   `ws2000_rain_pressure_v2` binds a fresh short-lived permit and the same
   verified fields plus optional station-measured solar radiation to `cwop_commissioning_rain_pressure_v2/<station>` with
   confirmation `I_APPROVE_ONE_FRESH_CWOP_REPORT_WITH_CONNECT_FALLBACK`.
   It never sends the previous sample and only tries a different address from
   the documented CWOP hostname before a weather write can happen. Do not
   rerun an uncertain execution. The existing v1 collection is not reset.
2. Verify the exact v2 fresh observation at an independent receiver. NOAA
   provides a [public MADIS station query](https://madis-data.ncep.noaa.gov/public/sfcdumpguest.html).
   Confirm the timestamp and provider, not just an accessible station page.
3. Keep `CWOP_SERVICE_ENABLED` and `CWOP_DRY_RUN_ENABLED` at 0 in the
   separate service. Configure the same station/device/calibration options as
   commissioning, pinned Ambient secret versions and an explicit `CWOP_STATE_PROJECT` (your own Google Cloud project ID). Only then set
   `CWOP_SCHEDULED_ENABLED=1` and create the control document
   `cwop_scheduled_weather_v1/<station>` with `enabled=true`, the exact
   `binding(settings, scope, project=project_id)`, `commissioning_received_observed_minute` and
   `last_observed_minute` initialized to the verified v2 minute, and
   `last_start` and `last_slot` seeded to prevent immediate duplicate
   scheduling. Use the default mode of the scope for the recurring binding
   (do not set `CWOP_ONE_SHOT_MODE` in the service). Use server-relative UTC
   timestamps. Runtime is update-only, never creates or re-arms.
4. Resume only after confirming the disabled controls reject writes. Verify
   the first signed request and receiver records across at least two distinct
   slot times; record the off switch. Stop by pausing the Scheduler job and
   flipping the document `enabled` flag. An already armed request may have
   already submitted; preserve the observed watermark before resuming. Do not
   reset the state document.

Control claim and observation watermark use exact Firestore update versions.
A missing, old, repeated or late observation, an uncertain claim, a wrong job,
or an already claimed slot cannot write. A GCP restart does not clear dedupe.
Logs report outcome categories, not coordinates, credentials or payloads. Alert
on recurring non-200 results and lack of downstream observation progress.
A socket write is not receiver acceptance.

## Verify live receipt

Look up your registered station in FindU or WXQA. Match the observation timestamp
in UTC, not the Scheduler invocation time. Confirm the report appears once and
that valid wind fields are present if enabled. A receiver record confirms receipt by
that feed, not NOAA MADIS quality control.

## Scope and cost

Two required fields: outdoor temperature and relative humidity. Include verified
hourly rain, local-midnight rain, explicitly supplied rolling 24-hour rain, and
altimeter pressure and measured solar radiation when present; never substitute zero for a missing field.
Some stations do not supply rolling 24-hour rain. Ambient
reports solar in W/m²; APRS uses uppercase L below 1000 and lowercase l at or
above 1000, offset by 1000. Indoor data and UV are not sent.

### Station-native wind policy

Leave `CWOP_WS2000_NATIVE_WIND=0` (or unset) by default. After verifying your WS-2000’s readings and any applicable reporting requirements, set it to `1` to pass through the current, fresh
Ambient `winddir`, `windspeedmph` and `windgustmph`. The console and cloud
comparison verified that these are station-native readings, not independent
one-minute/five-minute aggregates. No averaging, daily gust substitution or
extra polling is performed; all fields come from the same pinned device and
observation. Direction and speed are a validated pair; a missing or invalid
gust remains unknown. APRS positioned speed is encoded in whole knots and
gust in whole mph. The switch changes neither the Firestore binding nor the
cadence; leave slot and observation watermarks intact when rolling back.
Commissioning and offline profiles continue omitting native wind.

Use [request-based Cloud Run pricing](https://cloud.google.com/run/pricing)
rather than recurring Cloud Run Jobs, which have a one-minute minimum charge
per execution. Check billable duration, shared free allowances, egress,
Firestore operations, and Scheduler job count after rollout.
