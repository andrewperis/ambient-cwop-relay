# Ambient Weather → CWOP relay

Send observations from an Ambient Weather WS-2000 to the [Citizen Weather Observer Program (CWOP)](https://www.weather.gov/fgz/cwop). This Python 3.14 relay reads a single configured station, encodes its observations as APRS weather packets, and uses durable state to avoid submitting the same observation twice. It can run every five minutes on Google Cloud without an always-on computer at home.

## Try it without a station

```sh
python3.14 -B -m cwop
python3.14 -B -m unittest discover -s tests -v
```

The first command prints a **synthetic packet preview**. It does not use credentials, connect to Ambient Weather, or send anything to CWOP. The basic test suite uses synthetic data and loopback sockets; the pinned SDK and emulator suites are described in [CI](.github/workflows/ci.yml).

## What it sends

| Measurement | Treatment |
| --- | --- |
| Outdoor temperature and humidity | Required for a scheduled report. |
| Wind direction, speed and gust | Opt-in station-native WS-2000 values from the same observation, without additional averaging. The positioned packet encodes direction in degrees, speed in whole knots, and gust in whole mph. |
| Rain | Last hour; since verified local midnight; rolling 24-hour rain only when explicitly supplied by the source. |
| Pressure and solar | Altimeter pressure derived from absolute station pressure and verified sensor elevation; measured solar radiation when available. |

Missing optional values are omitted, not fabricated as zero. No indoor measurements, UV, or daily maximum gust are sent. See [field mapping and APRS encoding](docs/PROTOCOL.md).

## Set up your own station

1. Register with CWOP and verify your station identifier and location. **Live reports are public and include your station ID, coordinates, observation time, and outdoor measurements.** This is a transmitter, not a way to keep those details private.
2. [Check your Ambient reading without transmitting](docs/SERVICE.md). Use a separately configured device identifier, Ambient API and application keys, and your own Google Cloud project. Keep these values out of Git.
3. [Commission one report](docs/COMMISSIONING.md), then follow the [private Cloud Run and Cloud Scheduler runbook](docs/SCHEDULED_WEATHER.md). The included [Pulumi example](infra/pulumi/README.md) is for preview and dry-run resources, not automatic live provisioning.
4. Verify receipt by searching for your own station on FindU or WXQA. Compare the observation time in UTC. A successful socket write does not establish receipt or NOAA quality control.

The scheduled path is **Cloud Scheduler → private Cloud Run → Ambient Weather and CWOP**, with Firestore recording the slot and observation before transmission. Uncertain sends are not retried. The normal container entry point is a non-transmitting preview; live publishing is separately configured and defaults off.

## Reproduce the wind check

The [WS-2000 wind walkthrough](docs/WIND_VERIFICATION.md) shows how to compare the console’s **Customized** HTTP uploads with Ambient realtime and a Weather Underground live view. It includes a small [LAN receiver](tools/ws2000_wind_probe.py) and a clearly labeled synthetic example. The check compares values; it does not infer a sampling window from upload intervals.

This is an independent project, not an official Ambient Weather or CWOP product. Released under the [MIT License](LICENSE).
