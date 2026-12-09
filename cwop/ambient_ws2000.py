"""Explicit WS-2000 cloud snapshot profile for discard-only previews."""

from dataclasses import replace
import functools
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import Normalized, StationNativeWind, ValidationError, normalize_ambient, number, validate

INHG_TO_HPA = 33.8638866667
RAIN = frozenset({'hourlyrainin', '24hourrainin', 'dailyrainin'})
WITHHELD_EXTRAS = frozenset({'windgustmph_interval', 'solarradiation', 'uv'})


def _optional(value, name, low, high):
    try:
        return number(value, name, low, high)
    except ValidationError:
        return None


def altimeter_hpa(station_inhg, elevation_m):
    """NWS altimeter setting from absolute station pressure and sensor elevation."""
    p = number(station_inhg, 'absolute station pressure', 23.63, 32.49)
    h = number(elevation_m, 'verified sensor elevation', -500, 3500)
    if p is None or h is None:
        raise ValidationError('pressure and verified elevation required')
    n = 0.190284
    base = p * INHG_TO_HPA - 0.3
    result = base * (1 + (1013.25 ** n * 0.0065 / 288) * h / base ** n) ** (1/n)
    return number(result, 'altimeter setting', 800, 1100)


def normalize_ws2000(raw, *, now, local_reset_zone=None, elevation_m=None):
    """Map verified windows only, retaining zero and omitting invalid optionals."""
    basic = normalize_ambient(raw, now=now)
    obs = basic.observation
    omitted = set(basic.omitted) | (set(raw) & (RAIN | WITHHELD_EXTRAS))
    accepted = {}

    def put(field, source, value):
        if value is not None:
            accepted[field] = value
            omitted.discard(source)

    # WS-2000 manual specifies a rolling 60-minute accumulation (not an
    # instantaneous rate); the Ambient API also exposes a separate 24h total.
    hour = _optional(raw.get('hourlyrainin'), 'hour accumulation', 0, 9.99)
    day = _optional(raw.get('24hourrainin'), 'rolling 24h accumulation', 0, 9.99)
    if hour is None or day is None or hour <= day:
        put('rain_last_60m_in', 'hourlyrainin', hour)
        put('rain_rolling_24h_in', '24hourrainin', day)

    # Console resets can be configured to any hour. Require a separately
    # verified local-midnight setting and a matching reported IANA zone.
    if local_reset_zone is not None and raw.get('tz') == local_reset_zone.key:
        local = obs.observed_at.astimezone(local_reset_zone)
        if local.hour != 0 or local.minute >= 2:
            put('rain_since_local_midnight_in', 'dailyrainin',
                _optional(raw.get('dailyrainin'), 'since midnight', 0, 9.99))

    if elevation_m is not None and raw.get('baromabsin') is not None:
        try:
            corrected = altimeter_hpa(raw['baromabsin'], elevation_m)
        except ValidationError:
            pass
        else:
            put('altimeter_hpa', 'baromabsin', corrected)

    result = replace(obs, **accepted)
    validate(result, now)
    return Normalized(result, tuple(sorted(omitted)))


def preview_normalizer(environ):
    """Return an explicit preview-only normalizer, or None with default settings."""
    profile = environ.get('CWOP_PREVIEW_AMBIENT_PROFILE')
    extra = ('CWOP_WS2000_DAILY_RESET_LOCAL', 'CWOP_WS2000_TIMEZONE',
             'CWOP_WS2000_SENSOR_ELEVATION_M')
    if profile is None and not any(environ.get(key) for key in extra):
        return None
    if profile != 'ws2000':
        raise ValidationError('invalid Ambient preview profile')
    reset, zone_name, height = [environ.get(key) for key in extra]
    zone = None
    if reset is not None or zone_name is not None:
        if reset != '00:00' or not zone_name:
            raise ValidationError('verified midnight reset and station timezone required')
        try:
            zone = ZoneInfo(zone_name)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            raise ValidationError('invalid station timezone') from None
    elevation = None
    if height is not None:
        try:
            elevation = number(float(height), 'verified sensor elevation', -500, 3500)
        except (TypeError, ValueError, OverflowError):
            raise ValidationError('invalid verified sensor elevation') from None
    return functools.partial(normalize_ws2000, local_reset_zone=zone,
                             elevation_m=elevation)


def live_normalizer(environ, *, allow_native_wind=False):
    """Live WS-2000 profile; native wind is opt-in and never re-averaged."""
    base = preview_normalizer(environ)
    if base is None:
        raise ValidationError('verified live WS-2000 profile required')

    native_enabled = environ.get('CWOP_WS2000_NATIVE_WIND', '0') if allow_native_wind else '0'
    if native_enabled not in ('0', '1'):
        raise ValidationError('invalid native wind setting')

    def read(raw, *, now):
        result = base(raw, now=now)
        accepted, used = {}, set()
        solar = _optional(raw.get('solarradiation'), 'solar radiation W/m2', 0, 1999)
        if solar is not None:
            accepted['solar_w_m2'] = solar
            used.add('solarradiation')
        if native_enabled == '1':
            direction = _optional(raw.get('winddir'), 'native wind direction', 0, 360)
            speed = _optional(raw.get('windspeedmph'), 'native wind speed', 0, 250)
            gust = _optional(raw.get('windgustmph'), 'native wind gust', 0, 250)
            if direction is not None and speed is not None:
                accepted['station_native_wind'] = StationNativeWind(direction, speed, gust)
                used.update(('winddir', 'windspeedmph'))
                if gust is not None:
                    used.add('windgustmph')
        observation = replace(result.observation, **accepted)
        validate(observation, now)
        return Normalized(observation, tuple(key for key in result.omitted if key not in used))
    return read
