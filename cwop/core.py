"""Pure offline APRS weather formatting. No transport, credentials, or API client."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import math
import re
from typing import Mapping


class ValidationError(ValueError):
    pass


class TransmissionDisabled(RuntimeError):
    pass


@dataclass(frozen=True)
class StationNativeWind:
    """Direct station-reported wind. No asserted averaging or peak window."""
    direction_deg: float
    speed_mph: float
    gust_mph: float | None = None


@dataclass(frozen=True)
class Observation:
    observed_at: datetime
    temp_f: float | None = None
    humidity_pct: float | None = None
    # These names are semantic contracts, not raw Ambient field aliases.
    wind_direction_1m_deg: float | None = None
    wind_speed_1m_mph: float | None = None
    gust_peak_5m_mph: float | None = None
    rain_last_60m_in: float | None = None
    rain_rolling_24h_in: float | None = None
    rain_since_local_midnight_in: float | None = None
    altimeter_hpa: float | None = None
    solar_w_m2: float | None = None
    station_native_wind: StationNativeWind | None = None


@dataclass(frozen=True)
class Normalized:
    observation: Observation
    omitted: tuple[str, ...]


def number(value, name, low, high):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f'{name}: expected finite number')
    if not low <= value <= high or not math.isfinite(value):
        raise ValidationError(f'{name}: outside [{low}, {high}]')
    return value


def utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError('timezone-aware datetime required')
    return value.astimezone(timezone.utc)


def validate(obs: Observation, now: datetime):
    age = (utc(now) - utc(obs.observed_at)).total_seconds()
    # Local conservative policy, not a claim about a CWOP acceptance threshold.
    if age > 600 or age < -60:
        raise ValidationError('stale observation or future clock skew')
    ranges = {
        'temp_f': (-99, 150), 'humidity_pct': (1, 100),
        'wind_direction_1m_deg': (0, 360), 'wind_speed_1m_mph': (0, 250),
        'gust_peak_5m_mph': (0, 250), 'rain_last_60m_in': (0, 9.99),
        'rain_rolling_24h_in': (0, 9.99), 'rain_since_local_midnight_in': (0, 9.99),
        'altimeter_hpa': (800, 1100), 'solar_w_m2': (0, 1999),
    }
    for name, (low, high) in ranges.items():
        number(getattr(obs, name), name, low, high)
    if obs.wind_direction_1m_deg is not None and obs.wind_speed_1m_mph is None:
        raise ValidationError('wind direction requires compatible mean speed')
    native = obs.station_native_wind
    if native is not None:
        if (type(native) is not StationNativeWind
                or native.direction_deg is None or native.speed_mph is None
                or any(value is not None for value in (obs.wind_direction_1m_deg,
                    obs.wind_speed_1m_mph, obs.gust_peak_5m_mph))):
            raise ValidationError('incompatible wind sources')
        number(native.direction_deg, 'native wind direction', 0, 360)
        number(native.speed_mph, 'native wind speed', 0, 250)
        number(native.gust_mph, 'native wind gust', 0, 250)
    if native is None and all(getattr(obs, name) is None for name in ranges):
        raise ValidationError('no supported measurements')


def normalize_ambient(raw: Mapping, *, now: datetime) -> Normalized:
    """Accept a single synthetic lastData-shaped record; never infer device identity.

    Windows/pressure reductions require a separately reviewed derivation adapter.
    Raw metadata and unknown fields are discarded, never retained in output.
    """
    timestamp = raw.get('dateutc')
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        raise ValidationError('dateutc must be integer epoch milliseconds')
    try:
        observed_at = datetime.fromtimestamp(timestamp / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValidationError('invalid dateutc') from exc
    obs = Observation(observed_at, temp_f=raw.get('tempf'), humidity_pct=raw.get('humidity'))
    validate(obs, now)
    unsafe = {
        'winddir', 'windspeedmph', 'windgustmph', 'maxdailygust', 'windgustdir',
        'winddir_avg2m', 'windspdmph_avg2m', 'winddir_avg10m', 'windspdmph_avg10m',
        'hourlyrainin', 'dailyrainin', '24hourrainin', 'baromrelin', 'baromabsin',
    }
    return Normalized(obs, tuple(sorted(unsafe.intersection(raw))))


def rounded(value, multiplier=1):
    return int((Decimal(str(value)) * multiplier).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def positioned_wind_knots(speed_mph):
    """Convert the uncompressed DIR/SPD mean; the separate gust stays mph."""
    if speed_mph is None:
        return None
    speed_knots = Decimal(str(speed_mph)) * Decimal('1609.344') / Decimal('1852')
    return rounded(speed_knots)


def coordinate(value, *, latitude):
    limit = 90 if latitude else 180
    number(value, 'coordinate', -limit, limit)
    if value is None:
        raise ValidationError('coordinate required')
    # Integer hundredths of minutes avoids a 59.999 -> 60.00 carry bug.
    total = rounded(abs(value), 6000)
    degrees, minutes = divmod(total, 6000)
    hemisphere = ('N' if value >= 0 else 'S') if latitude else ('E' if value >= 0 else 'W')
    width = 2 if latitude else 3
    return f'{degrees:0{width}d}{minutes // 100:02d}.{minutes % 100:02d}{hemisphere}'


def format_packet(obs: Observation, *, now: datetime, station_id: str,
                  latitude: float, longitude: float,
                  allow_station_native_wind: bool = False) -> str:
    """Encode APRS without transport; native wind requires explicit caller scope.

    Windowed values and station-native values remain separate internally.
    """
    validate(obs, now)
    if not isinstance(station_id, str) or not re.fullmatch(r'[A-Z0-9]{3,6}', station_id):
        raise ValidationError('invalid station ID')
    stamp = utc(obs.observed_at).strftime('%d%H%Mz')
    def field(value, width=3, multiplier=1):
        return '.' * width if value is None else f'{rounded(value, multiplier):0{width}d}'
    direction, speed, gust = (obs.wind_direction_1m_deg, obs.wind_speed_1m_mph,
                              obs.gust_peak_5m_mph)
    if allow_station_native_wind and obs.station_native_wind is not None:
        native = obs.station_native_wind
        direction, speed, gust = native.direction_deg, native.speed_mph, native.gust_mph
    if direction is not None:
        direction = rounded(direction) or 360  # 360 = north; 000 reserved for calm/unknown.
    wind = f'{field(direction)}/{field(positioned_wind_knots(speed))}'
    temp = field(obs.temp_f)
    weather = f'{wind}g{field(gust)}t{temp}'
    for prefix, value in [('r', obs.rain_last_60m_in), ('p', obs.rain_rolling_24h_in),
                          ('P', obs.rain_since_local_midnight_in)]:
        if value is not None:
            weather += prefix + field(value, multiplier=100)
    if obs.humidity_pct is not None:
        weather += f'h{rounded(obs.humidity_pct) % 100:02d}'
    if obs.altimeter_hpa is not None:
        weather += 'b' + field(obs.altimeter_hpa, 5, 10)
    if obs.solar_w_m2 is not None:
        solar = rounded(obs.solar_w_m2)
        weather += (f'L{solar:03d}' if solar < 1000 else f'l{solar - 1000:03d}')
    return (f'{station_id}>APRS,TCPXX*:/{stamp}'
            f'{coordinate(latitude, latitude=True)}/{coordinate(longitude, latitude=False)}_{weather}')


def transmit(*args, **kwargs):
    """Hard stage boundary: no option or environment variable can enable sending."""
    raise TransmissionDisabled('CWOP transmission is not implemented or authorized in this slice')
