"""Opt-in integrated dry-run using isolated durable replay state and a fake sender."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
import re
import time

from .cloud_state import DryRunRecord, DryRunSnapshot, FirestoreDryRunStore
from .config_validation import validate_settings
from .core import coordinate, format_packet, positioned_wind_knots, rounded, utc
from .handoff import _committed

PROJECT_ENV = "CWOP_STATE_PROJECT"
COLLECTION_ENV = "CWOP_DRY_RUN_STATE_COLLECTION"
STORE_ID_ENV = "CWOP_DRY_RUN_STORE_ID"
STATION_ENV = "CWOP_STATION_ID"
LAT_ENV = "CWOP_STATION_LATITUDE"
LON_ENV = "CWOP_STATION_LONGITUDE"
_COLLECTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}\Z")
_MAX_CLAIMS = 128


@dataclass(frozen=True)
class DryRunConfig:
    settings: object
    project: str
    collection: str
    store_id: str


@dataclass(frozen=True)
class DryRunReport:
    outcome: str
    reason: str
    packet_preview: str | None = None
    packet_format_verified: bool = False


def load_dry_run_config(environ=None):
    source = os.environ if environ is None else environ
    raw = {
        "station_id": source.get(STATION_ENV),
        "ambient_mac": source.get("AMBIENT_WEATHER_DEVICE_MAC"),
        "latitude": _float(source.get(LAT_ENV)),
        "longitude": _float(source.get(LON_ENV)),
        "max_age_seconds": _float(source.get("CWOP_MAX_AGE_SECONDS")),
        "request_timeout_seconds": _float(source.get("CWOP_REQUEST_TIMEOUT_SECONDS")),
    }
    settings = validate_settings(raw)
    project, collection, store_id = (source.get(PROJECT_ENV), source.get(COLLECTION_ENV),
                                     source.get(STORE_ID_ENV))
    if (type(project) is not str or not project.strip() or len(project) > 128
            or type(collection) is not str or not _COLLECTION.fullmatch(collection)
            or type(store_id) is not str or not re.fullmatch(r"[0-9a-f]{32}\Z", store_id)):
        raise ValueError("invalid dry-run configuration")
    return DryRunConfig(settings, project, collection, store_id)


def _float(value):
    if type(value) is not str:
        return value
    try:
        return float(value)
    except (ValueError, OverflowError):
        return None


def _read_ambient(settings, *, environ=None, utc_clock=None, monotonic_clock=None,
                  normalizer=None):
    """One bounded read through the existing REST selector and normalizer."""
    from .ambient_preflight import load_ambient_credentials
    from .ambient_https import RESPONSE_CAP_BYTES, make_ambient_https_transport
    from .ambient_rest import fetch_ambient_observation

    credentials = load_ambient_credentials(environ)
    now_fn = utc_clock or (lambda: datetime.now(timezone.utc))
    now = utc(now_fn())
    mono = monotonic_clock or time.monotonic
    transport = make_ambient_https_transport(credentials, clock=mono,
                                             max_bytes=RESPONSE_CAP_BYTES)
    extra = {} if normalizer is None else {"normalizer": normalizer}
    selected = fetch_ambient_observation(
        transport, mac_address=settings.ambient_mac, now=now,
        timeout=settings.request_timeout_seconds, max_bytes=RESPONSE_CAP_BYTES,
        retries=0, clock=mono, **extra)
    after = utc(now_fn())
    if after < now or (after - utc(selected.observation.observed_at)).total_seconds() >= settings.max_age_seconds:
        raise ValueError("observation no longer fresh")
    return selected


def _read_preview_ambient(settings, *, environ=None, **options):
    from .ambient_ws2000 import preview_normalizer
    normalizer = preview_normalizer(os.environ if environ is None else environ)
    extra = {} if normalizer is None else {"normalizer": normalizer}
    return _read_ambient(settings, environ=environ, **options, **extra)


def _discard_sender(_packet):
    """Consume no network, disk, or external service side effects."""
    return None


def _propose_dry_run(snapshot, *, observation, fingerprint, now, max_age_seconds):
    """Return a bounded state update with a durable replay watermark/high-water clock."""
    now = utc(now)
    observed_at = utc(observation)
    age = (now - observed_at).total_seconds()
    if age < 0 or age >= max_age_seconds:
        return None, "observation_stale"
    if snapshot.last_clock_at is not None and now < utc(snapshot.last_clock_at):
        return None, "clock_rollback"
    if snapshot.retired_through is not None and observed_at <= utc(snapshot.retired_through):
        return None, "observation_retired"
    for existing in snapshot.claims:
        if utc(existing.observed_at) == observed_at:
            if existing.fingerprint == fingerprint:
                return None, "dry_run_already_recorded"
            return None, "observation_payload_conflict"

    cutoff = now - timedelta(seconds=max_age_seconds)
    watermark = cutoff if snapshot.retired_through is None else max(
        cutoff, utc(snapshot.retired_through))
    retained = tuple(record for record in snapshot.claims
                     if utc(record.observed_at) > watermark)
    if len(retained) >= _MAX_CLAIMS:
        return None, "state_capacity_reached"
    records = tuple(sorted(retained + (DryRunRecord(observed_at, fingerprint, now),),
                           key=lambda item: utc(item.observed_at)))
    return DryRunSnapshot(snapshot.store_id, snapshot.version, records,
                          watermark, now), "dry_run_recorded"


def _preview_replay_marker():
    """Stable schema marker; sample timestamp, not readings/location, keys replay."""
    return hashlib.sha256(b"CWOP_DRY_RUN_REPLAY_RECORD_V1").hexdigest()


def _redact_packet_preview(packet, *, observation, station_id, latitude, longitude):
    """Verify generated packet formatting, then redact identity/location for response."""
    try:
        text = packet.decode("ascii")
    except (AttributeError, UnicodeDecodeError):
        raise ValueError("invalid packet preview") from None
    match = re.fullmatch(
        r"([A-Z0-9]{3,6})>APRS,TCPXX\*:/([0-9]{6}z)"
        r"([0-9]{4}\.[0-9]{2}[NS])/([0-9]{5}\.[0-9]{2}[EW])_"
        r"((?:\.{3}|[0-9]{3})/(?:\.{3}|[0-9]{3})g(?:\.{3}|[0-9]{3})"
        r"t(?:\.{3}|[0-9]{3}|-[0-9]{2})(?:r[0-9]{3})?(?:p[0-9]{3})?"
        r"(?:P[0-9]{3})?(?:h[0-9]{2})?(?:b[0-9]{5})?)",
        text,
    )
    if match is None:
        raise ValueError("invalid packet preview")
    station, timestamp, packet_latitude, packet_longitude, weather = match.groups()
    reconstructed = (
        f"{station}>APRS,TCPXX*:/{timestamp}{packet_latitude}/{packet_longitude}_{weather}"
    )
    if reconstructed.encode("ascii") != packet:
        raise ValueError("packet round-trip failed")
    expected_timestamp = utc(observation.observed_at).strftime("%d%H%Mz")
    if (station != station_id or timestamp != expected_timestamp
            or packet_latitude != coordinate(latitude, latitude=True)
            or packet_longitude != coordinate(longitude, latitude=False)):
        raise ValueError("packet fields differ from observation configuration")
    def field(value, width=3, multiplier=1):
        return "." * width if value is None else f"{rounded(value, multiplier):0{width}d}"
    direction = observation.wind_direction_1m_deg
    if direction is not None:
        direction = rounded(direction) or 360
    expected_weather = (
        f"{field(direction)}/{field(positioned_wind_knots(observation.wind_speed_1m_mph))}"
        f"g{field(observation.gust_peak_5m_mph)}t{field(observation.temp_f)}"
    )
    for prefix, value in (("r", observation.rain_last_60m_in),
                          ("p", observation.rain_rolling_24h_in),
                          ("P", observation.rain_since_local_midnight_in)):
        if value is not None:
            expected_weather += prefix + field(value, multiplier=100)
    if observation.humidity_pct is not None:
        expected_weather += f"h{rounded(observation.humidity_pct) % 100:02d}"
    if observation.altimeter_hpa is not None:
        expected_weather += "b" + field(observation.altimeter_hpa, 5, 10)
    if weather != expected_weather:
        raise ValueError("packet weather fields differ from normalized observation")
    return f"TEST01>APRS,TCPXX*:/{timestamp}[LAT]/[LON]_{weather}"


def run_integrated_dry_run(observation, *, device_id, config, store, sender,
                           utc_clock=None, preloaded_snapshot=None):
    """Persist a dry-run-only replay record before invoking the discard-only sender."""
    try:
        if not callable(sender) or not callable(store.read) or not callable(store.compare_and_swap):
            raise ValueError("invalid dry-run dependency")
        config = validate_settings({
            "station_id": config.station_id, "ambient_mac": config.ambient_mac,
            "latitude": config.latitude, "longitude": config.longitude,
            "max_age_seconds": config.max_age_seconds,
            "request_timeout_seconds": config.request_timeout_seconds,
        })
        if type(device_id) is not str or device_id.lower() != config.ambient_mac:
            raise ValueError("device and configured pin differ")
        device_id = config.ambient_mac
        clock = utc_clock or (lambda: datetime.now(timezone.utc))
        now = utc(clock())
        packet = format_packet(observation, now=now, station_id=config.station_id,
                               latitude=config.latitude, longitude=config.longitude).encode("ascii")
        packet_preview = _redact_packet_preview(
            packet, observation=observation, station_id=config.station_id,
            latitude=config.latitude, longitude=config.longitude)
        fingerprint = _preview_replay_marker()
        snapshot = (store.read(device_id) if preloaded_snapshot is None
                    else preloaded_snapshot)
        if type(snapshot) is not DryRunSnapshot or snapshot.store_id != getattr(store, "store_id", snapshot.store_id):
            raise ValueError("invalid dry-run state")
        proposed, reason = _propose_dry_run(
            snapshot, observation=observation.observed_at, fingerprint=fingerprint,
            now=now, max_age_seconds=config.max_age_seconds)
        if proposed is None:
            return DryRunReport("blocked", reason)
        ack = store.compare_and_swap(device_id, snapshot.version, proposed)
        if not _committed(ack, snapshot.version):
            return DryRunReport("blocked", "state_commit_unconfirmed")
        # Persistence can take long enough for the observation to expire, and the
        # wall clock can move while the write is in flight. Recheck immediately
        # after the confirmed CAS and before the sender; the durable high-water
        # value was advanced by the same CAS, so a rollback is detected even if
        # this request is running in a fresh process.
        post_commit_now = utc(clock())
        if post_commit_now < utc(proposed.last_clock_at):
            return DryRunReport("blocked", "clock_rollback_after_persist")
        if (post_commit_now - utc(observation.observed_at)).total_seconds() >= config.max_age_seconds:
            return DryRunReport("blocked", "observation_stale_after_persist")
        try:
            sender(packet)
        except Exception:
            return DryRunReport("blocked", "dry_run_recorded_sender_failed")
        return DryRunReport(
            "dry_run_complete", "fake_sender_invoked_no_delivery",
            packet_preview, True,
        )
    except Exception:
        return DryRunReport("blocked", "dry_run_unavailable")


class IntegratedDryRun:
    """Lazy production path; reader, state and fake sender are replaceable in tests."""
    def __init__(self, *, environ=None, reader=None, store_factory=None, sender=None,
                 utc_clock=None, monotonic_clock=None):
        self.environ = os.environ if environ is None else environ
        self.reader = reader or _read_preview_ambient
        self.store_factory = store_factory or (lambda project, collection, store_id:
            FirestoreDryRunStore(project=project, collection=collection, store_id=store_id))
        self.sender = sender or _discard_sender
        self.utc_clock, self.monotonic_clock = utc_clock, monotonic_clock

    def __call__(self):
        try:
            config = load_dry_run_config(self.environ)
            device_id = config.settings.ambient_mac
            store = self.store_factory(config.project, config.collection, config.store_id)
            # Validate durable identity before spending an Ambient request. Missing or
            # deleted runtime state must stop; only explicit bootstrap can initialize.
            snapshot = store.read(device_id)
            selected = self.reader(config.settings, environ=self.environ,
                                   utc_clock=self.utc_clock,
                                   monotonic_clock=self.monotonic_clock)
            observation = getattr(selected, "observation", selected)
            return run_integrated_dry_run(
                observation, device_id=device_id, config=config.settings,
                store=store, sender=self.sender, utc_clock=self.utc_clock,
                preloaded_snapshot=snapshot)
        except Exception:
            return DryRunReport("blocked", "dry_run_unavailable")
