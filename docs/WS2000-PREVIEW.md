# WS-2000 outdoor observations in private preview

Set `CWOP_PREVIEW_AMBIENT_PROFILE=ws2000` only for a deliberately enabled,
discard-only preview of a pinned device confirmed to be a WS-2000. The default
preflight, standalone commissioning sender, scheduler, and CWOP transmission
are unchanged. No station settings are changed by this adapter.

* Rain: `hourlyrainin` from the WS-2000 console is the trailing hour total,
  built from twelve 5-minute buckets in the vendor manual. `24hourrainin`
  is a separate 24-hour total in the Ambient API. Missing or out-of-range
  values stay blank; observed zero stays zero. If both totals are present
  and the hourly exceeds the 24-hour total, omit both.
* Daily rain: The console lets the owner select a reset hour; the cloud
  field name alone cannot establish midnight. After confirming the console,
  set `CWOP_WS2000_DAILY_RESET_LOCAL=00:00` and the verified IANA
  `CWOP_WS2000_TIMEZONE`. The snapshot must report that same zone. Suppress
  the first two local minutes after midnight to avoid using a stale counter.
* Pressure: After verifying the physical elevation of the sensor above mean
  sea level, configure `CWOP_WS2000_SENSOR_ELEVATION_M`. Convert from
  absolute station pressure (`baromabsin`) using the NWS altimeter-setting
  reduction. Never substitute the console's already-adjusted relative pressure.
* Wind: The station's array normally reports 16-second means and peaks.
  Ambient's cloud update is a snapshot and does not provide 60 seconds of
  continuous ground truth. Do not promote a 2-minute average, 16-second
  peak, 10-minute peak, or maximum daily gust to the APRS wind fields.
  Qualify a higher-cadence source and window provenance before adding wind.
  The older CWOP example's gust window and mean units differ from the APRS
  position specification; do not silently select one convention from a label.
* Indoor/UV/solar fields are not part of this CWOP profile.

References: [WS-2000 manual, rainfall and reset settings](https://ambientweather.com/mwdownloads/download/link/id/1113),
[Ambient API device data](https://github.com/ambient-weather/api-docs/wiki/Device-Data-Specs),
[cloud snapshot timing](https://ambientweather.com/faqs/question/view/id/1951/),
[WS-2000 wind sampling](https://ambientweather.com/faqs/question/view/id/1531/),
[NWS altimeter reduction](https://www.weather.gov/epz/wxcalc_altimetersetting),
[CWOP example](https://www.weather.gov/media/epz/mesonet/CWOP-OfficialGuide.pdf#page=39),
and the [APRS specification](https://www.aprs.org/doc/APRS101.PDF).

Before live commissioning, run a single private preview that checks
the actual pinned device's field availability and agreement with the console.
Do not publish an enabled profile without verifying station settings and
field behavior. An absent field in an otherwise healthy reading is omitted
rather than replaced with an estimate.
