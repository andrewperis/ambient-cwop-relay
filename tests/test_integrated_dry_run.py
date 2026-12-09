from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from types import SimpleNamespace
import threading
import unittest
import uuid
from unittest.mock import patch

from cwop.cloud_state import (
    DryRunRecord, DryRunSnapshot, FirestoreDryRunStore, StateError,
    _decode_snapshot, _encode_snapshot,
)
from cwop.config_validation import validate_settings
from cwop.core import Observation, format_packet
from cwop.handoff import CommitResult
from cwop.integrated_dry_run import (
    DryRunConfig, DryRunReport, IntegratedDryRun, _propose_dry_run,
    _preview_replay_marker, _redact_packet_preview, load_dry_run_config,
    run_integrated_dry_run,
)
from cwop.service import PreflightApplication
from cwop.ambient_preflight import PreflightReport

NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
DEVICE = "aa:bb:cc:dd:ee:ff"
STORE_ID = "a" * 32
OBS = Observation(NOW - timedelta(seconds=1), temp_f=51, humidity_pct=45)
SETTINGS = validate_settings({
    "station_id": "TEST12", "ambient_mac": DEVICE, "latitude": 12.3,
    "longitude": -45.6, "max_age_seconds": 600, "request_timeout_seconds": 2,
})
CONFIG = DryRunConfig(SETTINGS, "cwop-test", "cwop_dry_run_state", STORE_ID)


class FakeDoc:
    def __init__(self, data):
        self._data = deepcopy(data)
        self.exists = data is not None

    def to_dict(self):
        return deepcopy(self._data)


class FakeTransaction:
    def __init__(self, client):
        self.client = client
        self._id = None
        self._write_pbs = []
        self.reads = {}

    @property
    def in_progress(self):
        return self._id is not None

    def _options_protobuf(self, retry_id):
        return None

    def set(self, ref, data):
        self._write_pbs.append(("set", ref, deepcopy(data)))

    def update(self, ref, data):
        self._write_pbs.append(("update", ref, deepcopy(data)))

    def create(self, ref, data):
        self._write_pbs.append(("create", ref, deepcopy(data)))

    def _clean_up(self):
        self._id = None
        self._write_pbs = []


class FakeRef:
    def __init__(self, client, collection, key):
        self.client, self.collection, self.key = client, collection, key

    @property
    def address(self):
        return self.collection, self.key

    def get(self, *, transaction=None, retry=None, timeout=None):
        self.client.read_calls.append((transaction is not None, retry, timeout))
        if transaction is not None:
            if not transaction.in_progress:
                raise ValueError("transaction not active")
            transaction.reads[self.address] = self.client.docs.get(self.address, {}).get("version")
        with self.client.lock:
            return FakeDoc(self.client.docs.get(self.address))


class FakeCollection:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def document(self, key):
        return FakeRef(self.client, self.name, key)


class FakeFirestoreApi:
    def __init__(self, client):
        self.client = client
        self.begin_calls, self.commit_calls = [], []
        self.write_operations = []

    def begin_transaction(self, *, request, metadata, retry, timeout):
        self.begin_calls.append((retry, timeout))
        txn_id = uuid.uuid4().hex.encode("ascii")
        txn = self.client.pending_transactions[txn_id] = self.client.last_transaction
        txn._id = txn_id
        return SimpleNamespace(transaction=txn_id)

    def commit(self, *, request, metadata, retry, timeout):
        self.commit_calls.append((retry, timeout))
        txn_id = request["transaction"]
        txn = self.client.pending_transactions[txn_id]
        with self.client.lock:
            for address, expected in txn.reads.items():
                actual = self.client.docs.get(address, {}).get("version")
                if actual != expected:
                    raise RuntimeError("transaction conflict")
            for operation, ref, data in request["writes"]:
                exists = ref.address in self.client.docs
                if operation == "create" and exists:
                    raise RuntimeError("already exists")
                if operation == "set":
                    raise RuntimeError("unconditional set requires create permission")
                if operation == "update" and not exists:
                    raise RuntimeError("missing update target")
                self.write_operations.append(operation)
                self.client.docs[ref.address] = deepcopy(data)
        return SimpleNamespace(write_results=[])

    def rollback(self, *, request, metadata, retry, timeout):
        self.client.rollback_calls.append((retry, timeout))
        return None


class FakeFirestoreClient:
    def __init__(self):
        self._database_string = "projects/offline/databases/(default)"
        self._rpc_metadata = ()
        self.docs = {}
        self.lock = threading.Lock()
        self.pending_transactions = {}
        self.last_transaction = None
        self.read_calls = []
        self.rollback_calls = []
        self._firestore_api = FakeFirestoreApi(self)

    def collection(self, name):
        return FakeCollection(self, name)

    def transaction(self, max_attempts=5):
        transaction = FakeTransaction(self)
        self.last_transaction = transaction
        return transaction


class MemoryDryRunStore:
    """Persistent-shaped fake used to exercise process and request behavior."""
    def __init__(self, backing=None, *, store_id=STORE_ID, lock=None):
        self.store_id = store_id
        self.backing = {} if backing is None else backing
        self.lock = threading.Lock() if lock is None else lock

    def read(self, device_id):
        with self.lock:
            if device_id not in self.backing:
                raise StateError("state_unavailable")
            return deepcopy(self.backing[device_id])

    def compare_and_swap(self, device_id, expected, proposed):
        with self.lock:
            current = self.backing.get(device_id)
            if current is None or current.version != expected:
                return CommitResult("conflict")
            version = uuid.uuid4().hex
            self.backing[device_id] = replace(proposed, version=version)
            return CommitResult("committed", version)

    def bootstrap(self, device_id, *, last_clock=NOW - timedelta(minutes=1)):
        self.backing[device_id] = DryRunSnapshot(self.store_id, uuid.uuid4().hex,
                                                  (), None, last_clock)


def run(store, sender, *, observed=OBS, now=NOW):
    return run_integrated_dry_run(observed, device_id=DEVICE, config=SETTINGS,
        store=store, sender=sender, utc_clock=lambda: now)


class IntegratedDryRunTests(unittest.TestCase):
    def test_wsgi_dry_run_composes_reader_packet_durable_state_and_discard_sender(self):
        """Exercise the actual HTTP route through the full offline dry-run pipeline.

        Only external edges are replaced: the Ambient reader returns a synthetic
        observation, Firestore is an in-memory conditional store, and the sender is
        a local recorder. The WSGI route, configuration, formatter, replay logic,
        and response sanitization are the production implementations.
        """
        env = {
            "CWOP_SERVICE_ENABLED": "1", "CWOP_DRY_RUN_ENABLED": "1",
            "CWOP_STATION_ID": "TEST12", "AMBIENT_WEATHER_DEVICE_MAC": DEVICE,
            "CWOP_STATION_LATITUDE": "12.3", "CWOP_STATION_LONGITUDE": "-45.6",
            "CWOP_MAX_AGE_SECONDS": "600", "CWOP_REQUEST_TIMEOUT_SECONDS": "2",
            "CWOP_STATE_PROJECT": "offline-test",
            "CWOP_DRY_RUN_STATE_COLLECTION": "cwop_dry_run_state",
            "CWOP_DRY_RUN_STORE_ID": STORE_ID,
        }
        backing = {}
        store = MemoryDryRunStore(backing)
        current = datetime.now(timezone.utc)
        store.bootstrap(DEVICE, last_clock=current - timedelta(seconds=2))
        observation = Observation(current - timedelta(seconds=1), temp_f=51,
                                  humidity_pct=45)
        sent_packets = []
        sender_calls = []
        mono = iter((10.0, 11.0))

        def request(app):
            response = {}
            environ = {
                "REQUEST_METHOD": "POST", "PATH_INFO": "/dry-run",
                "QUERY_STRING": "", "CONTENT_LENGTH": "0",
            }
            body = b"".join(app(environ, lambda status, headers:
                                 response.update(status=status, headers=dict(headers))))
            return response, body

        app = PreflightApplication(environ=env, monotonic_clock=lambda: next(mono))
        stdout, stderr = StringIO(), StringIO()
        with (
            redirect_stdout(stdout), redirect_stderr(stderr),
            patch("cwop.integrated_dry_run._read_ambient",
                  return_value=SimpleNamespace(observation=observation)) as reader,
            patch("cwop.integrated_dry_run.FirestoreDryRunStore", return_value=store),
            patch("cwop.integrated_dry_run._discard_sender",
                  side_effect=lambda packet: (sender_calls.append(True), sent_packets.append(packet))),
        ):
            first, first_body = request(app)
            replay, replay_body = request(app)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

        self.assertEqual(first["status"], "200 OK")
        preview = json.loads(first_body)
        self.assertEqual(preview['outcome'], 'dry_run_complete')
        self.assertEqual(preview['reason'], 'fake_sender_invoked_no_delivery')
        self.assertIs(preview['packet_format_verified'], True)
        self.assertRegex(preview['packet_preview'],
                         r'^TEST01>APRS,TCPXX\*:/[0-9]{6}z\[LAT\]/\[LON\]_\.\.\./\.\.\.g\.\.\.t051h45$')
        self.assertNotIn('TEST12', first_body.decode())
        self.assertNotIn('1218.00N', first_body.decode())
        self.assertNotIn('04536.00W', first_body.decode())
        self.assertEqual(replay["status"], "503 Service Unavailable")
        self.assertEqual(replay_body,
                         b'{"outcome":"blocked","reason":"dry_run_unavailable"}')
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(len(sender_calls), 1)
        self.assertEqual(len(sent_packets), 1)
        self.assertTrue(sent_packets[0].startswith(b"TEST12>APRS,TCPXX*:/"))
        self.assertEqual(len(backing[DEVICE].claims), 1)
        self.assertIn(b"APRS,TCPXX*", first_body)
        self.assertNotIn(b"APRS", replay_body)

    def test_dry_run_persists_isolated_record_before_fake_sender(self):
        backing = {}
        store = MemoryDryRunStore(backing)
        store.bootstrap(DEVICE)
        sent = []
        report = run(store, sent.append)
        self.assertEqual(report.outcome, "dry_run_complete")
        self.assertEqual(report.reason, "fake_sender_invoked_no_delivery")
        self.assertEqual(
            sent[0],
            b"TEST12>APRS,TCPXX*:/161159z1218.00N/04536.00W_.../...g...t051h45",
        )
        self.assertEqual(
            report.packet_preview,
            "TEST01>APRS,TCPXX*:/161159z[LAT]/[LON]_.../...g...t051h45",
        )
        self.assertNotIn("TEST12", report.packet_preview)
        self.assertNotIn("1218.00N", report.packet_preview)
        self.assertNotIn("04536.00W", report.packet_preview)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith(b"TEST12>APRS"))
        record = backing[DEVICE].claims[0]
        self.assertIsInstance(record, DryRunRecord)
        self.assertEqual(record.fingerprint, _preview_replay_marker())
        self.assertFalse(hasattr(record, "attempt_intent_at"))
        self.assertFalse(hasattr(record, "transmitted"))

    def test_packet_format_preview_checks_negative_missing_zero_upper_bound_and_malformed(self):
        def fixture_packet(temp):
            observation = replace(OBS, temp_f=temp)
            return observation, format_packet(
                observation, now=NOW, station_id=SETTINGS.station_id,
                latitude=SETTINGS.latitude, longitude=SETTINGS.longitude).encode("ascii")

        for temp, encoded in ((-1, "t-01"), (-99, "t-99"), (None, "t..."),
                              (0, "t000"), (150, "t150")):
            with self.subTest(temp=temp):
                observation, packet = fixture_packet(temp)
                preview = _redact_packet_preview(
                    packet, observation=observation, station_id=SETTINGS.station_id,
                    latitude=SETTINGS.latitude, longitude=SETTINGS.longitude)
                self.assertIn(encoded, preview)
                self.assertIn("[LAT]/[LON]", preview)

        observation, valid_packet = fixture_packet(0)
        for malformed in (b"t--1", b"t-100", b"t151", b"t1x0"):
            packet = valid_packet.replace(b"t000", malformed)
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                _redact_packet_preview(
                    packet, observation=observation, station_id=SETTINGS.station_id,
                    latitude=SETTINGS.latitude, longitude=SETTINGS.longitude)

        wrong_observation, _ = fixture_packet(150)
        with self.assertRaisesRegex(ValueError, "weather fields"):
            _redact_packet_preview(
                valid_packet, observation=wrong_observation,
                station_id=SETTINGS.station_id, latitude=SETTINGS.latitude,
                longitude=SETTINGS.longitude)

    def test_positioned_wind_preview_rejects_old_mph_encoding(self):
        obs = replace(OBS, wind_direction_1m_deg=220, wind_speed_1m_mph=23,
                      gust_peak_5m_mph=42)
        config = dict(station_id=SETTINGS.station_id, latitude=SETTINGS.latitude,
                      longitude=SETTINGS.longitude)
        packet = format_packet(obs, now=NOW, **config).encode('ascii')
        self.assertIn(b'_220/020g042', packet)
        self.assertIn('_220/020g042',
                      _redact_packet_preview(packet, observation=obs, **config))
        with self.assertRaisesRegex(ValueError, 'weather fields'):
            _redact_packet_preview(packet.replace(b'/020g', b'/023g'),
                                   observation=obs, **config)

    def test_expiry_during_persistence_blocks_sender_after_commit(self):
        backing = {}
        store = MemoryDryRunStore(backing)
        store.bootstrap(DEVICE)
        calls = iter((NOW, NOW + timedelta(seconds=601)))
        sent = []
        report = run_integrated_dry_run(
            OBS, device_id=DEVICE, config=SETTINGS, store=store, sender=sent.append,
            utc_clock=lambda: next(calls))
        self.assertEqual(report.reason, "observation_stale_after_persist")
        self.assertEqual(sent, [])
        # The confirmed write remains as replay protection; the operation is not
        # retried or reported as a completed dry run.
        self.assertEqual(len(backing[DEVICE].claims), 1)
        self.assertEqual(backing[DEVICE].last_clock_at, NOW)

    def test_clock_rollback_during_persistence_blocks_sender_after_commit(self):
        backing = {}
        store = MemoryDryRunStore(backing)
        store.bootstrap(DEVICE)
        calls = iter((NOW, NOW - timedelta(seconds=1)))
        sent = []
        report = run_integrated_dry_run(
            OBS, device_id=DEVICE, config=SETTINGS, store=store, sender=sent.append,
            utc_clock=lambda: next(calls))
        self.assertEqual(report.reason, "clock_rollback_after_persist")
        self.assertEqual(sent, [])
        self.assertEqual(backing[DEVICE].last_clock_at, NOW)

    def test_replay_is_blocked_across_new_store_instance(self):
        backing = {}
        MemoryDryRunStore(backing).bootstrap(DEVICE)
        first_sender = []
        self.assertEqual(run(MemoryDryRunStore(backing), first_sender.append).outcome,
                         "dry_run_complete")
        second_sender = []
        restarted = MemoryDryRunStore(backing)
        report = run(restarted, second_sender.append)
        self.assertEqual(report.reason, "dry_run_already_recorded")
        self.assertEqual(len(first_sender), 1)
        self.assertEqual(second_sender, [])

    def test_timestamp_marker_allows_distinct_samples_and_blocks_same_sample(self):
        backing = {}
        store = MemoryDryRunStore(backing)
        store.bootstrap(DEVICE)
        sent = []
        first = run_integrated_dry_run(
            OBS, device_id=DEVICE, config=SETTINGS, store=store, sender=sent.append,
            utc_clock=lambda: NOW)
        distinct = replace(OBS, observed_at=OBS.observed_at - timedelta(minutes=1))
        second = run_integrated_dry_run(
            distinct, device_id=DEVICE, config=SETTINGS, store=store, sender=sent.append,
            utc_clock=lambda: NOW)
        same_timestamp_changed_reading = replace(OBS, temp_f=52)
        replay = run_integrated_dry_run(
            same_timestamp_changed_reading, device_id=DEVICE, config=SETTINGS,
            store=store, sender=sent.append, utc_clock=lambda: NOW)
        self.assertEqual(first.outcome, "dry_run_complete")
        self.assertEqual(second.outcome, "dry_run_complete")
        self.assertEqual(replay.reason, "dry_run_already_recorded")
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(backing[DEVICE].claims), 2)

    def test_concurrent_duplicate_yields_at_most_one_fake_sender(self):
        backing = {}
        shared_lock = threading.Lock()
        MemoryDryRunStore(backing, lock=shared_lock).bootstrap(DEVICE)
        senders = [[], []]
        barrier = threading.Barrier(2, timeout=5)
        versions = [None, None]

        def invoke(index):
            class RacingStore(MemoryDryRunStore):
                def read(self, device_id):
                    snapshot = super().read(device_id)
                    versions[index] = snapshot.version
                    barrier.wait()  # Both contenders have the same old version.
                    return snapshot

            return run(RacingStore(backing, lock=shared_lock), senders[index].append)

        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(invoke, range(2)))
        self.assertIsNotNone(versions[0])
        self.assertEqual(versions[0], versions[1])
        self.assertEqual(sum(len(items) for items in senders), 1)
        self.assertEqual(sum(report.outcome == "dry_run_complete" for report in reports), 1)
        self.assertEqual(len(backing[DEVICE].claims), 1)

    def test_persisted_clock_rollback_blocks_different_observation(self):
        backing = {}
        store = MemoryDryRunStore(backing)
        store.bootstrap(DEVICE, last_clock=NOW + timedelta(minutes=5))
        newer_observation = Observation(NOW - timedelta(seconds=10), temp_f=52)
        sent = []
        report = run(store, sent.append, observed=newer_observation, now=NOW)
        self.assertEqual(report.reason, "clock_rollback")
        self.assertEqual(sent, [])

    def test_retention_advances_watermark_prunes_stale_and_rejects_replay(self):
        previous = DryRunSnapshot(STORE_ID, "1" * 32,
            (DryRunRecord(NOW - timedelta(hours=2), "a" * 64, NOW - timedelta(hours=2)),),
            None, NOW - timedelta(minutes=1))
        proposed, reason = _propose_dry_run(previous, observation=OBS.observed_at,
            fingerprint="b" * 64, now=NOW, max_age_seconds=600)
        self.assertEqual(reason, "dry_run_recorded")
        self.assertEqual(len(proposed.claims), 1)
        self.assertEqual(proposed.retired_through, NOW - timedelta(seconds=600))
        replay, reason = _propose_dry_run(proposed,
            observation=NOW - timedelta(minutes=30), fingerprint="c" * 64,
            now=NOW + timedelta(seconds=1), max_age_seconds=600)
        self.assertIsNone(replay)
        self.assertEqual(reason, "observation_stale")

    def test_retired_watermark_rejects_replay_that_is_still_fresh(self):
        snapshot = DryRunSnapshot(STORE_ID, "3" * 32, (),
            NOW - timedelta(seconds=5), NOW - timedelta(seconds=1))
        proposed, reason = _propose_dry_run(snapshot,
            observation=NOW - timedelta(seconds=7), fingerprint="d" * 64,
            now=NOW, max_age_seconds=600)
        self.assertIsNone(proposed)
        self.assertEqual(reason, "observation_retired")

    def test_capacity_fails_closed_while_claims_are_fresh(self):
        claims = tuple(DryRunRecord(NOW - timedelta(seconds=500 - i), f"{i:064x}", NOW)
                       for i in range(128))
        snapshot = DryRunSnapshot(STORE_ID, "2" * 32, claims, None, NOW - timedelta(seconds=1))
        proposed, reason = _propose_dry_run(snapshot, observation=NOW - timedelta(seconds=1),
            fingerprint="f" * 64, now=NOW, max_age_seconds=600)
        self.assertIsNone(proposed)
        self.assertEqual(reason, "state_capacity_reached")

    def test_explicit_config_requires_separate_dry_run_collection_and_store_id(self):
        env = {"CWOP_STATION_ID":"TEST12", "AMBIENT_WEATHER_DEVICE_MAC":DEVICE,
            "CWOP_STATION_LATITUDE":"12.3", "CWOP_STATION_LONGITUDE":"-45.6",
            "CWOP_MAX_AGE_SECONDS":"600", "CWOP_REQUEST_TIMEOUT_SECONDS":"2",
            "CWOP_STATE_PROJECT":"cwop-test", "CWOP_DRY_RUN_STATE_COLLECTION":"cwop_dry_run_state",
            "CWOP_DRY_RUN_STORE_ID":STORE_ID}
        parsed = load_dry_run_config(env)
        self.assertEqual(parsed.collection, "cwop_dry_run_state")
        self.assertEqual(parsed.store_id, STORE_ID)
        del env["CWOP_DRY_RUN_STORE_ID"]
        with self.assertRaises(Exception):
            load_dry_run_config(env)

    def test_runtime_missing_identity_or_device_fails_without_reader(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        with self.assertRaises(StateError):
            store.read(DEVICE)
        reader_calls = []
        service = IntegratedDryRun(environ={
            "CWOP_STATION_ID":"TEST12", "AMBIENT_WEATHER_DEVICE_MAC":DEVICE,
            "CWOP_STATION_LATITUDE":"12.3", "CWOP_STATION_LONGITUDE":"-45.6",
            "CWOP_MAX_AGE_SECONDS":"600", "CWOP_REQUEST_TIMEOUT_SECONDS":"2",
            "CWOP_STATE_PROJECT":"offline", "CWOP_DRY_RUN_STATE_COLLECTION":"dryrun",
            "CWOP_DRY_RUN_STORE_ID":STORE_ID},
            reader=lambda *args, **kwargs: reader_calls.append("read"),
            store_factory=lambda *args: store)
        self.assertEqual(service().reason, "dry_run_unavailable")
        self.assertEqual(reader_calls, [])

    def test_bootstrap_requires_confirmation_and_only_initializes_all_missing_state(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        with self.assertRaises(ValueError):
            store.bootstrap_empty_device(DEVICE, confirm="yes", initialized_at=NOW)
        confirmation = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{STORE_ID}"
        self.assertEqual(store.bootstrap_empty_device(DEVICE, confirm=confirmation,
                                                      initialized_at=NOW), "initialized")
        self.assertEqual(len(store.read(DEVICE).claims), 0)
        self.assertEqual(store.bootstrap_empty_device(DEVICE, confirm=confirmation,
                                                      initialized_at=NOW), "already_initialized")
        state_ref = client.collection("dryrun").document(store._device_key(DEVICE))
        del client.docs[state_ref.address]
        with self.assertRaises(StateError):
            store.read(DEVICE)
        with self.assertRaises(StateError):
            store.bootstrap_empty_device(DEVICE, confirm=confirmation, initialized_at=NOW)

    def test_deletion_of_identity_marker_or_device_document_never_creates_state(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        confirm = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{STORE_ID}"
        store.bootstrap_empty_device(DEVICE, confirm=confirm, initialized_at=NOW)
        marker_ref, state_ref = store._refs(DEVICE)
        del client.docs[marker_ref.address]
        with self.assertRaises(StateError):
            store.read(DEVICE)
        # Restoring just the marker cannot repair a deleted device replay record.
        client.docs[marker_ref.address] = {"schema":1, "store_id":STORE_ID,
                                          "device_key":store._device_key(DEVICE)}
        del client.docs[state_ref.address]
        with self.assertRaises(StateError):
            store.read(DEVICE)
        result = store.compare_and_swap(DEVICE, "1" * 32,
            DryRunSnapshot(STORE_ID, "1" * 32, (), None, NOW))
        self.assertNotEqual(result.status, "committed")
        self.assertNotIn(state_ref.address, client.docs)

    def test_store_incarnation_mismatch_and_state_identity_mismatch_fail_closed(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        confirm = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{STORE_ID}"
        store.bootstrap_empty_device(DEVICE, confirm=confirm, initialized_at=NOW)
        with self.assertRaises(StateError):
            FirestoreDryRunStore(project="offline", collection="dryrun",
                                 store_id="b" * 32, client=client).read(DEVICE)
        _, state_ref = store._refs(DEVICE)
        client.docs[state_ref.address]["store_id"] = "b" * 32
        with self.assertRaises(StateError):
            store.read(DEVICE)

    def test_firestore_cas_updates_existing_state_only_and_detects_stale_version(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        confirm = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{STORE_ID}"
        store.bootstrap_empty_device(DEVICE, confirm=confirm, initialized_at=NOW)
        before = store.read(DEVICE)
        proposed, reason = _propose_dry_run(before, observation=OBS.observed_at,
            fingerprint="f" * 64, now=NOW, max_age_seconds=600)
        self.assertEqual(reason, "dry_run_recorded")
        committed = store.compare_and_swap(DEVICE, before.version, proposed)
        self.assertEqual(committed.status, "committed")
        after = store.read(DEVICE)
        self.assertEqual(len(after.claims), 1)
        self.assertEqual(store.compare_and_swap(DEVICE, before.version, proposed).status, "conflict")
        self.assertEqual(client._firestore_api.write_operations, ["create", "create", "update"])
        self.assertTrue(all(retry is None and timeout is not None
                            for retry, timeout in client._firestore_api.begin_calls))
        self.assertTrue(all(retry is None and timeout is not None
                            for retry, timeout in client._firestore_api.commit_calls))

    def test_transactional_reads_request_no_retry(self):
        client = FakeFirestoreClient()
        store = FirestoreDryRunStore(project="offline", collection="dryrun",
                                     store_id=STORE_ID, client=client)
        confirm = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{STORE_ID}"
        store.bootstrap_empty_device(DEVICE, confirm=confirm, initialized_at=NOW)
        self.assertTrue(client.read_calls)
        self.assertTrue(all(retry is None for _, retry, _ in client.read_calls))

    def test_routes_share_rate_gate_and_concurrency_lock(self):
        calls = []
        entered = threading.Event()
        release = threading.Event()
        times = iter([10.0, 10.25, 12.0])
        def preflight():
            calls.append("preflight")
            entered.set()
            release.wait(2)
            return PreflightReport("observation_validated", "fresh_selected_observation")
        def dry_run():
            calls.append("dry_run")
            return DryRunReport("dry_run_complete", "fake_sender_invoked_no_delivery",
                                "TEST01>APRS,TCPXX*:/010000z[LAT]/[LON]_.../...g...t070",
                                True)
        env = {"CWOP_SERVICE_ENABLED":"1", "CWOP_DRY_RUN_ENABLED":"1"}
        app = PreflightApplication(preflight, env, monotonic_clock=lambda: next(times),
                                   dry_run_callback=dry_run)
        def request(path):
            result = {}
            body = b"".join(app({"REQUEST_METHOD":"POST", "PATH_INFO":path,
                "QUERY_STRING":"", "CONTENT_LENGTH":"0"},
                lambda status, headers: result.update(status=status)))
            return result["status"], body
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(request, "/preflight")
            self.assertTrue(entered.wait(1))
            self.assertEqual(request("/dry-run")[0], "409 Conflict")
            release.set()
            self.assertEqual(first.result()[0], "200 OK")
        self.assertEqual(request("/dry-run")[0], "429 Too Many Requests")
        self.assertEqual(request("/dry-run")[0], "200 OK")
        self.assertEqual(calls, ["preflight", "dry_run"])

    def test_route_success_requires_actual_dry_run_completion(self):
        env = {"CWOP_SERVICE_ENABLED":"1", "CWOP_DRY_RUN_ENABLED":"1"}
        app = PreflightApplication(environ=env,
            dry_run_callback=lambda: DryRunReport("blocked", "state_unavailable"))
        result = {}
        body = b"".join(app({"REQUEST_METHOD":"POST", "PATH_INFO":"/dry-run",
            "QUERY_STRING":"", "CONTENT_LENGTH":"0"},
            lambda status, headers: result.update(status=status)))
        self.assertEqual(result["status"], "503 Service Unavailable")
        self.assertNotIn(b"state_unavailable", body)


if __name__ == "__main__":
    unittest.main()
