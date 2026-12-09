"""Private scheduler target; disabled until independently confirmed commissioning."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re

from .commissioning import (
    DESTINATION, RECHECK_COLLECTION, STATION, RainPressureScope, valid_project,
    Result, _dial_validated_packet, _float, _read_ambient, utc, validate_settings,
)
from .ambient_ws2000 import live_normalizer
from .core import Observation, format_packet
from .service import PreflightApplication

COLLECTION = 'cwop_scheduled_weather_v1'
CADENCE = timedelta(minutes=5)
MAX_DELIVERY_DELAY = timedelta(minutes=2)
MAX_OBSERVATION_AGE = timedelta(minutes=5)


def binding(settings, scope, *, project):
    if not valid_project(project):
        raise ValueError('explicit Google Cloud project ID required')
    fields = [project, COLLECTION, settings.station_id, settings.ambient_mac,
              settings.latitude, settings.longitude, settings.max_age_seconds,
              DESTINATION, scope.reset, scope.timezone_name, scope.elevation_m]
    return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode('ascii')).hexdigest()


def minute(value):
    return utc(value).replace(second=0, microsecond=0)


class Ledger:
    def __init__(self, station, client=None, *, project=None):
        if not STATION.fullmatch(station):
            raise ValueError('invalid station')
        if client is None:
            if not valid_project(project):
                raise ValueError('explicit Google Cloud project ID required')
            from google.cloud import firestore
            client = firestore.Client(project=project)
        self.client = client
        self.doc = client.collection(COLLECTION).document(station)
        self.commission = client.collection(RECHECK_COLLECTION).document(station)

    def read(self):
        snap = self.doc.get(retry=None, timeout=2.5)
        return snap.update_time, snap.to_dict()

    def commissioning_observed(self):
        row = self.commission.get(retry=None, timeout=2.5).to_dict()
        if type(row) is not dict or row.get('state') != 'attempted_unknown':
            raise ValueError('commissioning not complete')
        return minute(row['observed_at'])

    def write(self, version, fields):
        response = self.doc.update(fields,
            option=self.client.write_option(last_update_time=version),
            retry=None, timeout=2.5)
        changed = getattr(response, 'update_time', None)
        if changed is None or changed <= version:
            raise ValueError('state write unconfirmed')
        return changed


def packet_for(obs, settings, now):
    if type(obs) is not Observation or obs.temp_f is None or obs.humidity_pct is None:
        raise ValueError('missing outdoor temperature or humidity')
    obs = replace(obs, wind_direction_1m_deg=None, wind_speed_1m_mph=None,
                  gust_peak_5m_mph=None)
    raw = format_packet(obs, now=now, station_id=settings.station_id,
                        latitude=settings.latitude, longitude=settings.longitude,
                        allow_station_native_wind=True)
    source = f'{settings.station_id}>APRS,TCPXX*:'
    if not raw.startswith(source):
        raise ValueError('unexpected header')
    return (f'{settings.station_id}>APRS,TCPIP*:' + raw[len(source):]).encode('ascii')


def send_packet(station, packet, *, before_weather):
    header = f'{station}>APRS,TCPIP*:'.encode('ascii')
    obs = (rb'/[0-9]{6}z[0-9]{4}\.[0-9]{2}[NS]/[0-9]{5}\.[0-9]{2}[EW]'
           rb'_(?:\.\.\./\.\.\.g\.\.\.|'
           rb'(?:00[1-9]|0[1-9][0-9]|[12][0-9]{2}|3[0-5][0-9]|360)/'
           rb'(?:[01][0-9]{2}|20[0-9]|21[0-7])g(?:[01][0-9]{2}|2[0-4][0-9]|250|\.\.\.))'
           rb't(?:[0-9]{3}|-[0-9]{2})'
           rb'(?:r[0-9]{3})?(?:p[0-9]{3})?(?:P[0-9]{3})?h[0-9]{2}(?:b[0-9]{5})?(?:[Ll][0-9]{3})?')
    if (not STATION.fullmatch(station) or type(packet) is not bytes
            or not re.fullmatch(re.escape(header) + obs, packet)):
        raise ValueError('packet outside schedule scope')
    _dial_validated_packet(station, packet, before_weather=before_weather)


def run(*, settings, scope, ledger, slot, reader, sender, clock, project):
    sent_possible = False
    try:
        start = utc(clock())
        if (slot != minute(slot) or slot.minute % 5 != 0
                or not timedelta(0) <= start - slot < MAX_DELIVERY_DELAY):
            return Result('skipped', 'schedule_outside_window')
        version, row = ledger.read()
        if (version is None or type(row) is not dict or row.get('enabled') is not True
                or row.get('binding') != binding(settings, scope, project=project)):
            return Result('blocked', 'schedule_not_enabled')
        confirmed = minute(row['commissioning_received_observed_minute'])
        as_of = minute(row['last_observed_minute'])
        last_slot = utc(row['last_slot'])
        if slot <= last_slot:
            return Result('skipped', 'schedule_replay')
        last_start = utc(row['last_start'])
        if start - last_start < CADENCE - timedelta(seconds=30):
            return Result('skipped', 'cadence_guard')
        if confirmed != ledger.commissioning_observed() or as_of < confirmed:
            return Result('blocked', 'commissioning_receipt_not_bound')
        version = ledger.write(version, {'last_slot': slot, 'last_start': start})
        obs = reader()
        observed_at = utc(obs.observed_at)
        observed_minute = minute(observed_at)
        if observed_minute <= as_of:
            return Result('skipped', 'observation_replay')
        last_clock = start
        def fresh():
            nonlocal last_clock
            now = utc(clock())
            limit = min(MAX_OBSERVATION_AGE, timedelta(seconds=settings.max_age_seconds))
            if (now < last_clock or not timedelta(0) <= now - observed_at < limit
                    or not timedelta(0) <= now - slot < MAX_DELIVERY_DELAY):
                raise ValueError('expired observation or schedule window')
            last_clock = now
            return now
        now = fresh()
        packet = packet_for(obs, settings, now)
        # Save the observation watermark durably before any CWOP connection.
        ledger.write(version, {'last_observed_minute': observed_minute,
                               'last_intent_at': now})
        sent_possible = True
        sender(settings.station_id, packet, before_weather=fresh)
        return Result('submitted_unconfirmed', 'verify_receiver_separately')
    except Exception:
        return Result('attempted_unknown' if sent_possible else 'blocked',
                      'no_retry_delivery_unknown' if sent_possible else 'no_retry_not_ready')


def invoke(config, slot):
    project = config.get('CWOP_STATE_PROJECT')
    if (config.get('CWOP_SCHEDULED_ENABLED') != '1'
            or not valid_project(project)
            or config.get('CWOP_SERVICE_ENABLED') != '0'
            or config.get('CWOP_DRY_RUN_ENABLED') != '0'
            or config.get('FIRESTORE_EMULATOR_HOST')):
        return Result('blocked', 'schedule_not_enabled')
    try:
        settings = validate_settings(dict(
            station_id=config.get('CWOP_STATION_ID'),
            ambient_mac=config.get('AMBIENT_WEATHER_DEVICE_MAC'),
            latitude=_float(config.get('CWOP_STATION_LATITUDE')),
            longitude=_float(config.get('CWOP_STATION_LONGITUDE')),
            max_age_seconds=_float(config.get('CWOP_MAX_AGE_SECONDS')),
            request_timeout_seconds=_float(config.get('CWOP_REQUEST_TIMEOUT_SECONDS'))))
        scope = RainPressureScope.from_config(config)
        return run(settings=settings, scope=scope, ledger=Ledger(settings.station_id, project=project),
                   project=project,
                   slot=slot, reader=lambda: _read_ambient(settings, environ=config,
                       normalizer=live_normalizer(config, allow_native_wind=True)).observation,
                   sender=send_packet, clock=lambda: datetime.now(timezone.utc))
    except Exception:
        return Result('blocked', 'no_retry_not_ready')


def parse_scheduler_slot(stamp):
    """Map a real Scheduler dispatch timestamp to its canonical UTC slot."""
    if not re.fullmatch(
            r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:[0-5]\d'
            r'(?:[.]\d{1,9})?(?:Z|[+-]\d{2}:\d{2})', stamp, re.ASCII):
        raise ValueError('invalid schedule time')
    # Cloud Scheduler can allocate a timestamp shortly after the cron boundary.
    # Limit acceptance to the first minute after a five-minute boundary; the
    # handler still enforces its wall-clock window and durable per-slot CAS.
    sent_at = utc(datetime.fromisoformat(stamp))
    if sent_at.minute % 5 != 0:
        raise ValueError('not a scheduled five-minute slot')
    return minute(sent_at)


def application(environ, start_response, *, config=None, callback=invoke):
    # Cloud Run IAM authenticates the dedicated OIDC invoker. The Scheduler
    # headers select a delivery slot; they are not an authentication mechanism.
    config = os.environ if config is None else config
    status, result = 404, Result('blocked', 'not_found')
    path = environ.get('PATH_INFO')
    if path == '/healthz' and environ.get('REQUEST_METHOD') == 'GET':
        return PreflightApplication._reply(start_response, 200, b'{"status":"ok"}')
    if path == '/scheduled-weather':
        if environ.get('REQUEST_METHOD') != 'POST':
            status, result = 405, Result('blocked', 'method_not_allowed')
        elif (environ.get('QUERY_STRING') or 'HTTP_TRANSFER_ENCODING' in environ
              or environ.get('CONTENT_LENGTH') not in ('0', '', None)):
            status, result = 400, Result('blocked', 'invalid_request')
        elif (not config.get('CWOP_SCHEDULER_JOB_NAME')
              or environ.get('HTTP_X_CLOUDSCHEDULER_JOBNAME') != config['CWOP_SCHEDULER_JOB_NAME']):
            status, result = 403, Result('blocked', 'unexpected_scheduler_job')
        else:
            stamp = environ.get('HTTP_X_CLOUDSCHEDULER_SCHEDULETIME', '')
            try:
                slot = parse_scheduler_slot(stamp)
            except ValueError:
                status, result = 400, Result('blocked', 'invalid_schedule_time')
            else:
                result = callback(config, slot)
                status = 200 if result.outcome in ('submitted_unconfirmed', 'skipped') else 503
    print(json.dumps(vars(result), separators=(',', ':')), flush=True)
    return PreflightApplication._reply(start_response, status,
        json.dumps(vars(result), separators=(',', ':')).encode('ascii'))
