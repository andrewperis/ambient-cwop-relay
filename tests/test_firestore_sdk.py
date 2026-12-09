"""Offline contract tests against the pinned Firestore SDK transaction lifecycle."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import PropertyMock, patch

try:
    import google.auth.credentials
    from google.cloud import firestore
    from google.cloud.firestore_v1.types import (
        BatchGetDocumentsResponse, BeginTransactionResponse, CommitResponse, WriteResult,
    )
    from cwop.cloud_state import (
        FirestoreDryRunStore, _begin_transaction, _commit_transaction,
    )
    from cwop.commissioning import FirestorePermit
    FIRESTORE_SDK_AVAILABLE = True
except ImportError:
    FIRESTORE_SDK_AVAILABLE = False


@unittest.skipUnless(FIRESTORE_SDK_AVAILABLE,
                     "Install requirements-service.txt to run pinned Firestore SDK contract tests")
class FirestoreSdkLifecycleTests(unittest.TestCase):
    class ApiStub:
        def __init__(self):
            self.begin_args = []
            self.read_args = []
            self.commit_args = []
            self.rollback_args = []

        def begin_transaction(self, *, request, metadata, retry, timeout):
            self.begin_args.append((request, retry, timeout))
            return BeginTransactionResponse(transaction=b"offline-transaction-id")

        def batch_get_documents(self, *, request, metadata, retry, timeout):
            self.read_args.append((request, retry, timeout))
            return iter(BatchGetDocumentsResponse(
                missing=name, transaction=request["transaction"])
                for name in request["documents"])

        def commit(self, *, request, metadata, retry, timeout):
            self.commit_args.append((request, retry, timeout))
            return object()

        def rollback(self, *, request, metadata, retry, timeout):
            self.rollback_args.append((request, retry, timeout))
            return None

    def setUp(self):
        self.client = firestore.Client(
            project="offline-only", credentials=google.auth.credentials.AnonymousCredentials())
        self.api = self.ApiStub()
        self._api_patch = patch.object(type(self.client), "_firestore_api",
                                       new_callable=PropertyMock, return_value=self.api)
        self._api_patch.start()

    def tearDown(self):
        self._api_patch.stop()

    def test_unbegun_sdk_transaction_rejects_transactional_read(self):
        transaction = self.client.transaction(max_attempts=1)
        ref = self.client.collection("dry_run").document("device")
        with self.assertRaisesRegex(ValueError, "not in progress"):
            ref.get(transaction=transaction, retry=None, timeout=0.5)
        self.assertEqual(self.api.read_args, [])

    def test_started_sdk_transaction_reads_and_commits_with_explicit_no_retry(self):
        transaction = _begin_transaction(self.client, timeout=0.5)
        ref = self.client.collection("dry_run").document("device")
        snapshot = ref.get(transaction=transaction, retry=None, timeout=0.5)
        self.assertFalse(snapshot.exists)
        transaction.create(ref, {"marker": "offline-test"})
        _commit_transaction(self.client, transaction, timeout=0.5)
        self.assertEqual(len(self.api.begin_args), 1)
        self.assertEqual(self.api.begin_args[0][1:], (None, 0.5))
        self.assertEqual(len(self.api.read_args), 1)
        self.assertEqual(self.api.read_args[0][1:], (None, 0.5))
        self.assertEqual(self.api.read_args[0][0]["transaction"], b"offline-transaction-id")
        self.assertEqual(len(self.api.commit_args), 1)
        self.assertEqual(self.api.commit_args[0][1:], (None, 0.5))
        self.assertEqual(self.api.commit_args[0][0]["transaction"], b"offline-transaction-id")

    def test_cas_update_commit_has_exists_precondition(self):
        """The runtime CAS write stays update-only and requires an existing record."""
        transaction = self.client.transaction(max_attempts=1)
        transaction._id = b"offline-cas-transaction"
        ref = self.client.collection("dry_run").document("existing-device")
        transaction.update(ref, {"version": "synthetic-version"})
        _commit_transaction(self.client, transaction, timeout=0.5)

        self.assertEqual(len(self.api.commit_args), 1)
        request = self.api.commit_args[0][0]
        self.assertEqual(len(request["writes"]), 1)
        write = request["writes"][0]
        self.assertEqual(write._pb.WhichOneof("operation"), "update")
        self.assertTrue(write.current_document.exists)
        self.assertEqual(write.update.name,
                         "projects/offline-only/databases/(default)/documents/dry_run/existing-device")

    def test_commissioning_write_uses_exact_update_time_and_no_retry(self):
        before = datetime(2026, 1, 2, tzinfo=timezone.utc)
        after = before + timedelta(microseconds=1)
        from unittest.mock import Mock
        with patch.object(self.api, "commit", new=Mock(return_value=CommitResponse(
                write_results=[WriteResult(update_time=after)]))) as rpc:
            self.assertTrue(FirestorePermit("ZZ1234", client=self.client).consume(
                before, before, before))
        args = rpc.call_args.kwargs
        self.assertIsNone(args["retry"])
        self.assertEqual(args["timeout"], 3.0)
        write, = args["request"]["writes"]
        self.assertEqual(write._pb.WhichOneof("operation"), "update")
        self.assertEqual(write.current_document.update_time, before)
        self.assertEqual(write.update.name,
                         "projects/offline-only/databases/(default)/documents/cwop_commissioning_v1/ZZ1234")
        self.assertNotIn("binding", write.update.fields)

    def test_store_bootstrap_runs_transactional_reads_with_pinned_sdk(self):
        store = FirestoreDryRunStore(project="offline-only", collection="dry_run_state",
                                     store_id="a" * 32, client=self.client, timeout=0.5)
        result = store.bootstrap_empty_device(
            "aa:bb:cc:dd:ee:ff",
            confirm=f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{'a' * 32}")
        self.assertEqual(result, "initialized")
        self.assertEqual(len(self.api.begin_args), 1)
        self.assertEqual(len(self.api.read_args), 2)
        self.assertEqual(len(self.api.commit_args), 1)
        self.assertTrue(all(retry is None and timeout == 0.5
                            for _, retry, timeout in self.api.begin_args +
                            self.api.read_args + self.api.commit_args))
        self.assertEqual(len(self.api.commit_args[0][0]["writes"]), 2)


if __name__ == "__main__":
    unittest.main()
