# How we verified the WS-2000 wind feed

This check compares a station’s local Customized HTTP uploads, the Ambient Weather realtime API, and the Weather Underground live display. The goal is to see whether Ambient passes through the console’s readings, not to infer a sensor sampling window from upload frequency.

## Test setup

1. Run a temporary HTTP receiver on a computer on the same private LAN as the console. Bind it to the computer’s private IPv4 address and use a unique path. Do not open a router port or expose it to the internet.
2. On the WS-2000, open **Settings → Weather Server → Customized → Setup** and record the previous settings. Select **Same As AMBWeather**, enter the receiver’s IP and port, and set the path to `/<test-path>?` and the upload interval to **16 seconds**. The trailing question mark was needed on this console. Leave the standard Ambient and Weather Underground feeds alone. See the [WS-2000 manual](https://ambientweather.com/mwdownloads/download/link/id/1113#page=41).
3. Collect source timestamps, actual arrival times, and only the weather fields needed for comparison. Subscribe to the [Ambient realtime API](https://github.com/ambient-weather/api-docs/blob/master/apiary.apib#group-ambient-realtime-api) for the same station. Compare nearby arrivals as well as nominal timestamps; the cloud minute label is not an exact capture time. Read the live Weather Underground display for your own station at the same time. Keep the live display separate from its coarser, sometimes delayed archive.
4. Restore the prior Customized setting when finished and stop the receiver. No router change or local receiver is needed for the live relay. The numerical capture in this test was temporary; station identifiers and credentials were not written to it.

## Run the receiver

Use the standard-library utility [`tools/ws2000_wind_probe.py`](../tools/ws2000_wind_probe.py)
from the repository root. Substitute your receiver’s own LAN address and use a
unique path. Enter the same path **with** a trailing `?` on the console, but leave
the `?` **off** the command-line argument.

```sh
python3.14 tools/ws2000_wind_probe.py --bind 192.168.50.10 --port 18107 \
  --path /wind-test-example --seconds 600
```

By default the utility reports only field counts and gaps. To compare actual
readings, add `--capture-jsonl /path/to/new/private/wind.jsonl`. The probe
creates a new owner-only file and refuses to overwrite an existing one. Its
whitelist includes only wind, outdoor temperature, relative humidity, and
timestamps. A missing source timestamp is recorded as null, not replaced with
the arrival time. Remove the capture after comparison, and never commit it.
The probe does not fetch either cloud feed or send anything to CWOP.

## Compare results

For each Ambient report, look at nearby console uploads and compare direction,
speed, and gust together. Count both exact matches and unmatched reports; do
not force an alignment. A browser view may round values. Treat its live view
and historical archive as separate sources.

| Synthetic example (not a real station) | Direction | Speed | Gust |
| --- | ---: | ---: | ---: |
| Console Customized upload | 147° | 4.25 mph | 6.12 mph |
| Ambient realtime API | 147° | 4.25 mph | 6.12 mph |
| Weather Underground live display | 147° | 4.3 mph | 6.1 mph |

In the original comparison, most Ambient realtime reports matched a nearby
console upload across all three wind fields. An overlapping live display
agreed at its displayed precision; the archive was not interchangeable with
realtime samples. This supports using station-native values without averaging
them again; it does **not** establish a raw sensor sample interval, a
one-minute mean, or a five-minute gust maximum.

The [scheduled relay](SCHEDULED_WEATHER.md#station-native-wind-policy) uses
the Ambient REST observation, not a persistent websocket or the LAN utility.
Compare your REST report too before enabling station-native wind. Independently
check receipt and remember that a receiver entry does not establish NOAA
quality control.
