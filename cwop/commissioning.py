"""Separately armed CWOP commissioning attempt; never invoked by the web service."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import socket
from time import monotonic

from .ambient_ws2000 import live_normalizer, preview_normalizer
from .config_validation import validate_settings
from .core import Observation, format_packet, utc
from .integrated_dry_run import _float, _read_ambient, _read_preview_ambient

DESTINATION = ('cwop.aprs.net', 14580)
_PROJECT_ID = re.compile(r'[a-z][a-z0-9-]{4,28}[a-z0-9]\Z')


def valid_project(project):
    return isinstance(project, str) and _PROJECT_ID.fullmatch(project) is not None

COLLECTION = 'cwop_commissioning_v1'
CONFIRMATION = 'I_APPROVE_ONE_CWOP_COMMISSIONING_REPORT'
EXTENDED_CONFIRMATION = 'I_APPROVE_ONE_CWOP_VERIFIED_RAIN_PRESSURE_REPORT'
EXTENDED_COLLECTION = 'cwop_commissioning_rain_pressure_v1'
EXTENDED_MODE = 'ws2000_rain_pressure_v1'
RECHECK_MODE = 'ws2000_rain_pressure_v2'
RECHECK_COLLECTION = 'cwop_commissioning_rain_pressure_v2'
RECHECK_CONFIRMATION = 'I_APPROVE_ONE_FRESH_CWOP_REPORT_WITH_CONNECT_FALLBACK'
EXTRA_FIELDS = ('rain_last_60m_in', 'rain_since_local_midnight_in', 'altimeter_hpa')
UNQUALIFIED = ('wind_direction_1m_deg', 'wind_speed_1m_mph', 'gust_peak_5m_mph',
               'rain_rolling_24h_in', 'solar_w_m2')
STATION = re.compile(r'[A-Z]{2}[0-9]{4}\Z')
PERMIT = re.compile(r'[0-9a-f]{32}\Z')
MAX_LINE = 512
MAX_PERMIT_AGE = timedelta(minutes=15)


@dataclass(frozen=True)
class Result:
    outcome: str
    reason: str


@dataclass(frozen=True)
class RainPressureScope:
    reset: str
    timezone_name: str
    elevation_m: float
    mode: str = EXTENDED_MODE

    @property
    def collection(self):
        return {EXTENDED_MODE: EXTENDED_COLLECTION, RECHECK_MODE: RECHECK_COLLECTION}[self.mode]

    @classmethod
    def from_config(cls, environ):
        if environ.get('CWOP_PREVIEW_AMBIENT_PROFILE') != 'ws2000':
            raise ValueError('WS-2000 profile required')
        reset = environ.get('CWOP_WS2000_DAILY_RESET_LOCAL')
        zone = environ.get('CWOP_WS2000_TIMEZONE')
        elevation = environ.get('CWOP_WS2000_SENSOR_ELEVATION_M')
        if reset != '00:00' or not zone or elevation is None:
            raise ValueError('verified console and pressure settings required')
        preview_normalizer(environ)
        return cls(reset, zone, float(elevation), environ.get('CWOP_ONE_SHOT_MODE', EXTENDED_MODE))


def authorization_binding(settings, permit, *, project, scope=None):
    """Bind the supported field set, preserving existing first-report permits."""
    collection = COLLECTION if scope is None else scope.collection
    if not valid_project(project):
        raise ValueError('explicit Google Cloud project ID required')
    parts = [project, collection, settings.station_id, settings.ambient_mac,
             settings.latitude, settings.longitude, settings.max_age_seconds, DESTINATION]
    if scope is not None:
        parts.extend((scope.mode, scope.reset, scope.timezone_name, scope.elevation_m))
    return hmac.new(bytes.fromhex(permit), json.dumps(
        parts, separators=(',', ':')).encode('ascii'), hashlib.sha256).hexdigest()


class FirestorePermit:
    """Update-only, version-checked one-shot state; no reset/create in runtime."""

    def __init__(self, station, *, scope=None, client=None, project=None):
        if not STATION.fullmatch(station):
            raise ValueError('invalid commissioning station')
        if client is None:
            if not valid_project(project):
                raise ValueError('explicit Google Cloud project ID required')
            from google.cloud import firestore
            client = firestore.Client(project=project)
        self.client = client
        collection = COLLECTION if scope is None else scope.collection
        self.document = client.collection(collection).document(station)

    def read(self):
        snap = self.document.get(retry=None, timeout=3.0)
        if not snap.exists or snap.update_time is None:
            raise ValueError('commissioning permit missing')
        return snap.update_time, snap.to_dict()

    def consume(self, previous, now, observation_time):
        response = self.document.update({
            'state': 'attempted_unknown',
            'intent_at': now,
            'observed_at': observation_time,
        }, option=self.client.write_option(last_update_time=previous),
            retry=None, timeout=3.0)
        timestamp = getattr(response, 'update_time', None)
        return timestamp is not None and timestamp > previous


def _verify_permit(row, binding, now):
    if (type(row) is not dict or set(row) != {'state', 'binding', 'approved_at', 'expires_at'}
            or row['state'] != 'armed' or type(row['binding']) is not str
            or not re.fullmatch(r'[0-9a-f]{64}', row['binding'])
            or not hmac.compare_digest(row['binding'], binding)):
        raise ValueError('permit not armed')
    created, expires = utc(row['approved_at']), utc(row['expires_at'])
    if not created <= now < expires or expires - created > MAX_PERMIT_AGE:
        raise ValueError('permit expired or invalid')
    return expires


def run_once(*, settings, permit, ledger, read_observation, sender, clock, project, scope=None):
    """One normalized report; commit before opening a socket, no retries."""
    consumed = False
    try:
        if not STATION.fullmatch(settings.station_id) or not PERMIT.fullmatch(permit):
            return Result('blocked', 'invalid_commissioning_configuration')
        now = utc(clock())
        version, row = ledger.read()
        expires = _verify_permit(row, authorization_binding(settings, permit, project=project, scope=scope), now)
        observation = read_observation()
        if (type(observation) is not Observation
                or observation.temp_f is None or observation.humidity_pct is None):
            return Result('blocked', 'unsupported_commissioning_observation')
        if scope is None:
            if any(getattr(observation, field) is not None for field in EXTRA_FIELDS + UNQUALIFIED):
                return Result('blocked', 'unsupported_commissioning_observation')
        else:
            if any(getattr(observation, field) is None for field in EXTRA_FIELDS):
                return Result('blocked', 'verified_rain_or_pressure_unavailable')
            # A provider may start supplying other values; the permit excludes them.
            scope_fields = EXTRA_FIELDS + (('solar_w_m2',) if scope.mode == RECHECK_MODE else ())
            observation = Observation(
                observed_at=observation.observed_at, temp_f=observation.temp_f,
                humidity_pct=observation.humidity_pct,
                **{field: getattr(observation, field) for field in scope_fields})
        observed = utc(observation.observed_at)
        age_limit = timedelta(seconds=min(settings.max_age_seconds, 300))

        previous = now

        def fresh():
            nonlocal previous
            recent = utc(clock())
            if recent < previous or recent >= expires or not timedelta(0) <= recent - observed < age_limit:
                raise ValueError('no longer safe to send')
            previous = recent
            return recent

        intent_time = fresh()
        packet = format_packet(observation, now=intent_time, station_id=settings.station_id,
                               latitude=settings.latitude, longitude=settings.longitude)
        prefix = f'{settings.station_id}>APRS,TCPXX*:'
        if not packet.startswith(prefix):
            return Result('blocked', 'packet_header_invalid')
        wire = (f'{settings.station_id}>APRS,TCPIP*:' + packet[len(prefix):]).encode('ascii')
        try:
            acknowledged = ledger.consume(version, intent_time, observed)
        except Exception:
            return Result('blocked', 'intent_unconfirmed_review_required')
        if acknowledged is not True:
            return Result('blocked', 'intent_unconfirmed_review_required')
        consumed = True

        fresh()
        extra = {} if scope is None else {'scope': scope}
        sender(settings.station_id, wire, before_weather=fresh, **extra)
        return Result('submitted_unconfirmed', 'verify_independent_cwop_receipt')
    except Exception:
        return Result('attempted_unknown' if consumed else 'blocked',
                      'review_required_no_retry' if consumed else 'commissioning_not_ready')


def _read_line(conn, deadline):
    line = bytearray()
    while len(line) < MAX_LINE:
        conn.settimeout(_remaining(deadline))
        byte = conn.recv(1)
        if not byte:
            break
        line += byte
        if line.endswith(b'\r\n'):
            return bytes(line)
    raise ValueError('CWOP response unavailable')


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError('CWOP operation expired')
    return seconds


def _handshake(conn, station, deadline):
    if not _read_line(conn, deadline).startswith(b'# '):
        raise ValueError('invalid CWOP greeting')
    conn.settimeout(_remaining(deadline))
    conn.sendall(f'user {station} pass -1 vers CWOPRelay 1.0\r\n'.encode('ascii'))
    # Dedicated CWOP servers accept non-ham (-1) weather senders. Do not
    # generalize their unverified acknowledgement to the ordinary APRS-IS pool.
    pattern = (rb'# logresp ' + station.encode('ascii')
               + rb' (?:verified|unverified), server [A-Za-z0-9._-]+\r\n')
    if not re.fullmatch(pattern, _read_line(conn, deadline), flags=re.IGNORECASE):
        raise ValueError('unexpected CWOP login acknowledgement')


def send_cwop_once(station, packet, *, before_weather, scope=None):
    # Validate before resolution. No generic destination, passcode, or payloads.
    if not STATION.fullmatch(station):
        raise ValueError('invalid station')
    header = f'{station}>APRS,TCPIP*:'.encode('ascii')
    weather = (rb'/[0-9]{6}z[0-9]{4}\.[0-9]{2}[NS]/[0-9]{5}\.[0-9]{2}[EW]'
               rb'_\.\.\./\.\.\.g\.\.\.t(?:[0-9]{3}|-[0-9]{2})')
    if scope is not None:
        weather += rb'r[0-9]{3}P[0-9]{3}'
    weather += rb'h[0-9]{2}'
    if scope is not None:
        weather += rb'b[0-9]{5}'
        if scope.mode == RECHECK_MODE:
            weather += rb'(?:[Ll][0-9]{3})?'
    if (type(packet) is not bytes or len(packet) + 2 > MAX_LINE
            or not re.fullmatch(re.escape(header) + weather, packet)):
        raise ValueError('commissioning packet rejected')
    _dial_validated_packet(station, packet, before_weather=before_weather)


def _dial_validated_packet(station, packet, *, before_weather):
    deadline = monotonic() + 8
    # Candidates are IPv4 addresses returned for the one official host. Allow
    # failover only before attempting the weather write, never during or after.
    found = socket.getaddrinfo(*DESTINATION, family=socket.AF_INET, type=socket.SOCK_STREAM)
    candidates = list(dict.fromkeys((f, k, p, a) for f, k, p, _, a in found))[:6]
    last = None
    for family, kind, proto, address in candidates:
        before_weather()
        connect_deadline = min(deadline, monotonic() + 1.5)
        with socket.socket(family, kind, proto) as conn:
            try:
                conn.settimeout(_remaining(connect_deadline))
                conn.connect(address)
                handshake_deadline = min(deadline, monotonic() + 1.5)
                _handshake(conn, station, handshake_deadline)
            except OSError as exc:
                last = exc
                continue
            # No fallback for a malformed acknowledgement, expired permit, or
            # ambiguous weather send; those exceptions escape immediately.
            before_weather()
            conn.settimeout(_remaining(deadline))
            conn.sendall(packet + b'\r\n')
            return
    raise OSError('no reachable CWOP address before weather write') from last

def commission(environ):
    """Dedicated one-shot entry path, inert without a short-lived durable permit."""
    permit = environ.get('CWOP_ONE_SHOT_PERMIT', '')
    project = environ.get('CWOP_STATE_PROJECT')
    mode = environ.get('CWOP_ONE_SHOT_MODE')
    if mode not in (None, EXTENDED_MODE, RECHECK_MODE):
        return Result('blocked', 'not_armed')
    confirmation = {None: CONFIRMATION, EXTENDED_MODE: EXTENDED_CONFIRMATION,
                    RECHECK_MODE: RECHECK_CONFIRMATION}[mode]
    if (environ.get('CWOP_ONE_SHOT_CONFIRM') != confirmation or not PERMIT.fullmatch(permit)
            or environ.get('CWOP_SERVICE_ENABLED') != '0'
            or environ.get('CWOP_DRY_RUN_ENABLED') != '0'
            or not valid_project(project)
            or environ.get('FIRESTORE_EMULATOR_HOST')):
        return Result('blocked', 'not_armed')
    try:
        settings = validate_settings({
            'station_id': environ.get('CWOP_STATION_ID'),
            'ambient_mac': environ.get('AMBIENT_WEATHER_DEVICE_MAC'),
            'latitude': _float(environ.get('CWOP_STATION_LATITUDE')),
            'longitude': _float(environ.get('CWOP_STATION_LONGITUDE')),
            'max_age_seconds': _float(environ.get('CWOP_MAX_AGE_SECONDS')),
            'request_timeout_seconds': _float(environ.get('CWOP_REQUEST_TIMEOUT_SECONDS')),
        })
        scope = None if mode is None else RainPressureScope.from_config(environ)
        reader = _read_ambient if scope is None else _read_preview_ambient
        ledger = FirestorePermit(settings.station_id, scope=scope, project=project)
        def observe():
            prior = None
            if mode == RECHECK_MODE:
                first = (ledger.client.collection(EXTENDED_COLLECTION).document(settings.station_id)
                         .get(retry=None, timeout=2.5).to_dict())
                if type(first) is not dict or first.get('state') != 'attempted_unknown':
                    raise ValueError('previous commissioning record required')
                prior = utc(first['observed_at'])
            if mode == RECHECK_MODE:
                obs = _read_ambient(settings, environ=environ, normalizer=live_normalizer(environ)).observation
            else:
                obs = reader(settings, environ=environ).observation
            if prior is not None and utc(obs.observed_at) - prior < timedelta(minutes=5):
                raise ValueError('previous observation cannot be replayed')
            return obs
        return run_once(
            settings=settings, permit=permit, ledger=ledger, project=project,
            read_observation=observe,
            sender=send_cwop_once, clock=lambda: datetime.now(timezone.utc), scope=scope)
    except Exception:
        return Result('blocked', 'commissioning_not_ready')


if __name__ == '__main__':
    import os
    result = commission(os.environ)
    print(json.dumps(vars(result), separators=(',', ':')), flush=True)
    raise SystemExit(0 if result.outcome == 'submitted_unconfirmed' else 2)
