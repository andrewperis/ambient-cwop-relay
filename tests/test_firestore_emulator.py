"""Multiprocess conformance tests for FirestoreDryRunStore.

These tests run only under the local Firebase Firestore emulator. The project ID is
deliberately a demo project, and every client uses AnonymousCredentials; no ADC or
Google Cloud endpoint is used.
"""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import multiprocessing
import os
import queue
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

try:
    import google.auth.credentials
    from google.cloud import firestore
    from cwop.cloud_state import (
        DryRunRecord, DryRunSnapshot, FirestoreDryRunStore, StateError,
    )
    from cwop.integrated_dry_run import _preview_replay_marker, run_integrated_dry_run
    from cwop.service import PreflightApplication
    FIRESTORE_AVAILABLE = True
except ImportError:
    FIRESTORE_AVAILABLE = False
from cwop.core import Observation
from cwop.config_validation import validate_settings

if os.environ.get("FIRESTORE_EMULATOR_HOST") and not FIRESTORE_AVAILABLE:
    raise RuntimeError("Firestore SDK test dependencies are required for emulator conformance")

_PROJECT = "demo-cwop-conformance"
_DEVICE = "aa:bb:cc:dd:ee:ff"
_STORE_ID = "a" * 32
_NOW = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
_OBSERVATION = Observation(_NOW - timedelta(seconds=1), temp_f=51, humidity_pct=45)
_SETTINGS = validate_settings({
    "station_id": "TEST12", "ambient_mac": _DEVICE, "latitude": 12.3,
    "longitude": -45.6, "max_age_seconds": 600, "request_timeout_seconds": 2,
}) if FIRESTORE_AVAILABLE else None


def _client():
    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        raise RuntimeError("FIRESTORE_EMULATOR_HOST must point to the local emulator")
    return firestore.Client(
        project=_PROJECT,
        credentials=google.auth.credentials.AnonymousCredentials(),
    )


def _store(collection, store_id=_STORE_ID):
    return FirestoreDryRunStore(project=_PROJECT, collection=collection,
                                store_id=store_id, client=_client(), timeout=5)


def _new_collection():
    return "conformance_" + uuid.uuid4().hex


def _contending_cas_worker(result_queue, barrier, collection, expected_version,
                           fingerprint):
    try:
        barrier.wait(timeout=15)
        client = _client()
        store = FirestoreDryRunStore(project=_PROJECT, collection=collection,
                                     store_id=_STORE_ID, client=client, timeout=5)
        result = store.compare_and_swap(
            _DEVICE, expected_version,
            DryRunSnapshot(_STORE_ID, expected_version,
                (DryRunRecord(_NOW - timedelta(seconds=1), fingerprint, _NOW),),
                None, _NOW))
        result_queue.put((result.status, result.version))
    except BaseException as exc:
        result_queue.put(("worker_error", type(exc).__name__))


def _run_dry_run_worker(result_queue, collection):
    sent = []
    report = run_integrated_dry_run(
        _OBSERVATION, device_id=_DEVICE, config=_SETTINGS,
        store=_store(collection), sender=sent.append, utc_clock=lambda: _NOW,
    )
    result_queue.put((report.outcome, report.reason, len(sent)))


def _uncertain_commit_worker(result_queue, collection, expected_version):
    try:
        client = _client()
        api = client._firestore_api
        real_commit = api.commit

        def commit_then_lose_ack(*, request, metadata, retry, timeout):
            real_commit(request=request, metadata=metadata, retry=retry, timeout=timeout)
            raise TimeoutError("injected response loss after emulator commit")

        api.commit = commit_then_lose_ack
        store = FirestoreDryRunStore(project=_PROJECT, collection=collection,
                                     store_id=_STORE_ID, client=client, timeout=5)
        fingerprint = _preview_replay_marker()
        proposed = DryRunSnapshot(
            _STORE_ID, expected_version,
            (DryRunRecord(_OBSERVATION.observed_at, fingerprint, _NOW),),
            None, _NOW,
        )
        result = store.compare_and_swap(_DEVICE, expected_version, proposed)
        result_queue.put((result.status, result.version))
    except BaseException as exc:
        result_queue.put(("worker_error", type(exc).__name__))


def _start_process(context, target, *args):
    result_queue = context.Queue()
    process = context.Process(target=target, args=(result_queue, *args))
    process.start()
    process.join(30)
    if process.is_alive():
        process.terminate()
        process.join(5)
        raise AssertionError("emulator worker exceeded 30 seconds")
    if process.exitcode != 0:
        raise AssertionError(f"emulator worker exited with {process.exitcode}")
    try:
        return result_queue.get(timeout=5)
    except queue.Empty:
        raise AssertionError("emulator worker returned no result") from None


@unittest.skipUnless(FIRESTORE_AVAILABLE and os.environ.get("FIRESTORE_EMULATOR_HOST"),
                     "run under firebase emulators:exec for local Firestore conformance")
class FirestoreEmulatorMultiprocessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
            raise unittest.SkipTest("local Firestore emulator is not running")

    def setUp(self):
        self.context = multiprocessing.get_context("spawn")

    def _bootstrap(self, collection):
        store = _store(collection)
        result = store.bootstrap_empty_device(
            _DEVICE,
            confirm=f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{_STORE_ID}",
            initialized_at=_NOW - timedelta(minutes=1),
        )
        self.assertEqual(result, "initialized")
        return store

    def test_wsgi_dry_run_runs_full_pipeline_against_emulator_without_network(self):
        """Exercise HTTP -> configured run -> packet -> Firestore -> fake sender.

        The Ambient reader and sender are local fakes. Firestore is the only
        emulator-backed edge; no live endpoint or credential is involved.
        """
        collection = _new_collection()
        now = datetime.now(timezone.utc)
        store = _store(collection)
        initialized = store.bootstrap_empty_device(
            _DEVICE,
            confirm=f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{_STORE_ID}",
            initialized_at=now - timedelta(minutes=1),
        )
        self.assertEqual(initialized, "initialized")
        observation = Observation(now - timedelta(seconds=1), temp_f=51,
                                  humidity_pct=45)
        environment = {
            "CWOP_SERVICE_ENABLED": "1", "CWOP_DRY_RUN_ENABLED": "1",
            "CWOP_STATION_ID": _SETTINGS.station_id,
            "CWOP_STATION_LATITUDE": str(_SETTINGS.latitude),
            "CWOP_STATION_LONGITUDE": str(_SETTINGS.longitude),
            "AMBIENT_WEATHER_DEVICE_MAC": _DEVICE,
            "CWOP_MAX_AGE_SECONDS": "600",
            "CWOP_REQUEST_TIMEOUT_SECONDS": "2",
            "CWOP_STATE_PROJECT": _PROJECT,
            "CWOP_DRY_RUN_STATE_COLLECTION": collection,
            "CWOP_DRY_RUN_STORE_ID": _STORE_ID,
        }
        monotonic = iter((10.0, 11.0))
        app = PreflightApplication(environ=environment,
                                   monotonic_clock=lambda: next(monotonic))
        fake_sent_packets = []

        def call_route():
            response = {}
            request = {
                "REQUEST_METHOD": "POST", "PATH_INFO": "/dry-run",
                "QUERY_STRING": "", "CONTENT_LENGTH": "0",
                "wsgi.input": BytesIO(b""),
            }
            body = b"".join(app(request, lambda status, headers:
                                 response.update(status=status, headers=dict(headers))))
            return response, body

        with (
            patch("cwop.integrated_dry_run._read_ambient",
                  return_value=SimpleNamespace(observation=observation)),
            patch("cwop.integrated_dry_run.FirestoreDryRunStore", return_value=store),
            patch("cwop.integrated_dry_run._discard_sender",
                  side_effect=fake_sent_packets.append),
        ):
            first, first_body = call_route()
            replay, replay_body = call_route()

        self.assertEqual(first["status"], "200 OK")
        preview = json.loads(first_body)
        self.assertEqual(preview['outcome'], 'dry_run_complete')
        self.assertEqual(preview['reason'], 'fake_sender_invoked_no_delivery')
        self.assertRegex(preview['packet_preview'],
                         r'^TEST01>APRS,TCPXX\*:/[0-9]{6}z\[LAT\]/\[LON\]_\.\.\./\.\.\.g\.\.\.t051h45$')
        self.assertEqual(replay["status"], "503 Service Unavailable")
        self.assertEqual(replay_body,
                         b'{"outcome":"blocked","reason":"dry_run_unavailable"}')
        self.assertEqual(len(fake_sent_packets), 1)
        self.assertTrue(fake_sent_packets[0].startswith(b"TEST12>APRS,TCPXX*:/"))
        self.assertEqual(len(store.read(_DEVICE).claims), 1)
        self.assertIn(b"APRS,TCPXX*", first_body)
        self.assertNotIn(b"APRS", replay_body)

    def test_two_processes_contending_on_same_cas_have_one_winner(self):
        collection = _new_collection()
        store = self._bootstrap(collection)
        initial = store.read(_DEVICE)
        barrier = self.context.Barrier(2)
        results = self.context.Queue()
        processes = [self.context.Process(
            target=_contending_cas_worker,
            args=(results, barrier, collection, initial.version,
                  f"{index + 1:x}" * 64),
        ) for index in range(2)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(30)
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(5)
                self.fail("contending emulator worker exceeded 30 seconds")
            self.assertEqual(process.exitcode, 0)
        outcomes = [results.get(timeout=5) for _ in processes]
        self.assertNotIn("worker_error", [item[0] for item in outcomes])
        self.assertEqual(sum(item[0] == "committed" for item in outcomes), 1, outcomes)
        self.assertEqual(sum(item[0] in ("unknown", "conflict") for item in outcomes), 1, outcomes)
        final = store.read(_DEVICE)
        self.assertEqual(len(final.claims), 1)

    def test_restart_in_new_process_blocks_duplicate_dry_run(self):
        collection = _new_collection()
        store = self._bootstrap(collection)
        first = _start_process(self.context, _run_dry_run_worker, collection)
        second = _start_process(self.context, _run_dry_run_worker, collection)
        self.assertEqual(first, ("dry_run_complete", "fake_sender_invoked_no_delivery", 1))
        self.assertEqual(second, ("blocked", "dry_run_already_recorded", 0))
        self.assertEqual(len(store.read(_DEVICE).claims), 1)

    def test_missing_or_mismatched_incarnation_state_fails_closed(self):
        collection = _new_collection()
        store = self._bootstrap(collection)
        client = _client()
        marker = client.collection(collection).document("_cwop_dry_run_store_identity")
        state = client.collection(collection).document(store._device_key(_DEVICE))

        with self.assertRaises(StateError):
            _store(collection, store_id="f" * 32).read(_DEVICE)

        marker_data = marker.get().to_dict()
        marker.set({**marker_data, "device_key": "0" * 64})
        with self.assertRaises(StateError):
            store.read(_DEVICE)
        marker.set(marker_data)

        state_data = state.get().to_dict()
        state.set({**state_data, "store_id": "f" * 32})
        with self.assertRaises(StateError):
            store.read(_DEVICE)
        state.set(state_data)

        marker.delete()
        with self.assertRaises(StateError):
            store.read(_DEVICE)
        with self.assertRaises(StateError):
            store.bootstrap_empty_device(
                _DEVICE, confirm=f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{_STORE_ID}")

        # Restore the marker for a separate missing-device-state check, then verify
        # runtime reads still refuse to create the missing record.
        marker.set(marker_data)
        state.delete()
        with self.assertRaises(StateError):
            store.read(_DEVICE)
        with self.assertRaises(StateError):
            store.bootstrap_empty_device(
                _DEVICE, confirm=f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{_STORE_ID}")

    def test_lost_commit_ack_is_unknown_but_new_process_observes_write(self):
        collection = _new_collection()
        store = self._bootstrap(collection)
        initial = store.read(_DEVICE)
        result = _start_process(
            self.context, _uncertain_commit_worker, collection, initial.version)
        self.assertEqual(result, ("unknown", None))

        # A fresh process/client proves that the server committed despite the lost
        # response; the next integrated invocation must not send the replay.
        fresh = _store(collection).read(_DEVICE)
        self.assertEqual(len(fresh.claims), 1)
        self.assertEqual(fresh.claims[0].fingerprint,
                         _preview_replay_marker())
        replay = _start_process(self.context, _run_dry_run_worker, collection)
        self.assertEqual(replay, ("blocked", "dry_run_already_recorded", 0))


if __name__ == "__main__":
    unittest.main()
