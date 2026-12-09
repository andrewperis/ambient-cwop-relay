"""Fail-closed Firestore state for the isolated CWOP dry-run namespace.

Runtime reads require an explicitly bootstrapped store identity and device record.
Runtime CAS updates an existing record only; it never creates or repairs state.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import re
import secrets
import uuid

from .handoff import CommitResult
from .core import utc

_COLLECTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}\Z")
_STORE_ID = re.compile(r"[0-9a-f]{32}\Z")
_VERSION = re.compile(r"[0-9a-f]{32}\Z")
_MAX_CLAIMS = 128
_MAX_FIELD_TEXT = 128
_MARKER_ID = "_cwop_dry_run_store_identity"
_SCHEMA = 1


@dataclass(frozen=True)
class DryRunRecord:
    observed_at: datetime
    fingerprint: str
    completed_at: datetime


@dataclass(frozen=True)
class DryRunSnapshot:
    store_id: str
    version: str
    claims: tuple[DryRunRecord, ...]
    retired_through: datetime | None
    last_clock_at: datetime


class StateError(RuntimeError):
    """Sanitized durable-state failure."""


class FirestoreDryRunStore:
    """Firestore transaction adapter isolated from any future live-send state."""

    def __init__(self, *, project, collection, store_id, client=None, timeout=3.0):
        if type(project) is not str or not project.strip() or len(project) > 128:
            raise ValueError("explicit Firestore project required")
        if type(collection) is not str or not _COLLECTION.fullmatch(collection):
            raise ValueError("explicit dry-run collection required")
        if type(store_id) is not str or not _STORE_ID.fullmatch(store_id):
            raise ValueError("explicit dry-run store incarnation UUID required")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout <= 10):
            raise ValueError("invalid Firestore timeout")
        self._project = project
        self._collection = collection
        self._store_id = store_id
        self._client = client
        self._timeout = float(timeout)

    @property
    def store_id(self):
        return self._store_id

    def _client_instance(self):
        if self._client is None:
            try:
                from google.cloud import firestore
                self._client = firestore.Client(project=self._project)
            except Exception:
                raise StateError("state_unavailable") from None
        return self._client

    @staticmethod
    def _device_key(device_id):
        if type(device_id) is not str or not device_id or len(device_id) > _MAX_FIELD_TEXT:
            raise StateError("state_invalid")
        return sha256(device_id.encode("utf-8")).hexdigest()

    def _refs(self, device_id):
        collection = self._client_instance().collection(self._collection)
        return collection.document(_MARKER_ID), collection.document(self._device_key(device_id))

    def read(self, device_id):
        """Read only an initialized matching store and existing device record."""
        try:
            marker_ref, state_ref = self._refs(device_id)
            marker = marker_ref.get(retry=None, timeout=self._timeout)
            _validate_marker(marker, self._store_id, self._device_key(device_id))
            doc = state_ref.get(retry=None, timeout=self._timeout)
            if not doc.exists:
                raise ValueError("device state missing")
            return _decode_snapshot(doc.to_dict(), self._store_id)
        except StateError:
            raise
        except Exception:
            raise StateError("state_unavailable") from None

    def compare_and_swap(self, device_id, expected_version, proposed):
        """Update one existing state document in one bounded, no-retry transaction."""
        transaction = None
        try:
            if (type(expected_version) is not str or not _VERSION.fullmatch(expected_version)
                    or type(proposed) is not DryRunSnapshot
                    or proposed.store_id != self._store_id
                    or proposed.version != expected_version):
                return CommitResult("conflict")
            _validate_snapshot(proposed, self._store_id)
            marker_ref, state_ref = self._refs(device_id)
            client = self._client_instance()
            transaction = _begin_transaction(client, timeout=self._timeout)
            marker = marker_ref.get(transaction=transaction, retry=None, timeout=self._timeout)
            _validate_marker(marker, self._store_id, self._device_key(device_id))
            current = state_ref.get(transaction=transaction, retry=None, timeout=self._timeout)
            if not current.exists:
                return CommitResult("conflict")
            stored = _decode_snapshot(current.to_dict(), self._store_id)
            if stored.version != expected_version:
                return CommitResult("conflict")
            new_version = secrets.token_hex(16)
            payload = _encode_snapshot(proposed, version=new_version)
            # Unconditional set requires Firestore create as well as update
            # permission. This read/compare/version path is update-only; SDK
            # update serializes current_document.exists=true.
            transaction.update(state_ref, payload)
            _commit_transaction(client, transaction, timeout=self._timeout)
            transaction = None
            return CommitResult("committed", new_version)
        except Exception:
            # A commit exception may follow a successful server commit. Never retry.
            return CommitResult("unknown")
        finally:
            if transaction is not None:
                _rollback_transaction(self._client_instance(), transaction,
                                      timeout=self._timeout)

    def bootstrap_empty_device(self, device_id, *, confirm, initialized_at=None):
        """Explicit, one-time initializer; never called by runtime service code.

        The caller must provide the full confirmation string containing this
        independently configured store UUID. Existing or partially missing state is
        never repaired. To intentionally establish a new incarnation, generate a new
        UUID and update the external deployment configuration before this call.
        """
        expected_confirmation = f"INITIALIZE_EMPTY_CWOP_DRY_RUN_STORE:{self._store_id}"
        if confirm != expected_confirmation:
            raise ValueError("explicit store bootstrap confirmation required")
        transaction = None
        try:
            device_key = self._device_key(device_id)
            marker_ref, state_ref = self._refs(device_id)
            client = self._client_instance()
            transaction = _begin_transaction(client, timeout=self._timeout)
            marker = marker_ref.get(transaction=transaction, retry=None, timeout=self._timeout)
            state = state_ref.get(transaction=transaction, retry=None, timeout=self._timeout)
            if marker.exists or state.exists:
                if marker.exists and state.exists:
                    _validate_marker(marker, self._store_id, device_key)
                    _decode_snapshot(state.to_dict(), self._store_id)
                    return "already_initialized"
                raise StateError("state_unavailable")
            now = utc(initialized_at or datetime.now(timezone.utc))
            initial = DryRunSnapshot(self._store_id, secrets.token_hex(16), (), None, now)
            marker_ref_data = {"schema": _SCHEMA, "store_id": self._store_id,
                               "device_key": device_key}
            state_data = _encode_snapshot(initial)
            transaction.create(marker_ref, marker_ref_data)
            transaction.create(state_ref, state_data)
            _commit_transaction(client, transaction, timeout=self._timeout)
            transaction = None
            return "initialized"
        except StateError:
            raise
        except Exception:
            raise StateError("state_unavailable") from None
        finally:
            if transaction is not None:
                _rollback_transaction(self._client_instance(), transaction,
                                      timeout=self._timeout)


def _begin_transaction(client, *, timeout):
    """Begin the pinned SDK transaction with an explicit no-retry timeout.

    The SDK's Transaction.get requires an active transaction. Its public `_begin`
    helper does not expose retry/timeout controls, so keep this small adapter aligned
    to the pinned Firestore SDK surface and exercise it with the actual SDK in tests.
    """
    transaction = client.transaction(max_attempts=1)
    try:
        response = client._firestore_api.begin_transaction(
            request={"database": client._database_string,
                     "options": transaction._options_protobuf(None)},
            metadata=client._rpc_metadata, retry=None, timeout=timeout)
        transaction._id = response.transaction
        return transaction
    except Exception:
        _clean_transaction(transaction)
        raise


def _commit_transaction(client, transaction, *, timeout):
    try:
        client._firestore_api.commit(
            request={"database": client._database_string,
                     "writes": transaction._write_pbs,
                     "transaction": transaction._id},
            metadata=client._rpc_metadata, retry=None, timeout=timeout)
    finally:
        _clean_transaction(transaction)


def _rollback_transaction(client, transaction, *, timeout):
    if not getattr(transaction, "in_progress", False):
        _clean_transaction(transaction)
        return
    try:
        client._firestore_api.rollback(
            request={"database": client._database_string,
                     "transaction": transaction._id},
            metadata=client._rpc_metadata, retry=None, timeout=timeout)
    except Exception:
        pass
    finally:
        _clean_transaction(transaction)


def _clean_transaction(transaction):
    # Local cleanup only: avoid a second RPC after an uncertain commit result.
    cleanup = getattr(transaction, "_clean_up", None)
    if callable(cleanup):
        cleanup()


def _validate_marker(doc, store_id, device_key):
    if not doc.exists:
        raise ValueError("store identity missing")
    data = doc.to_dict()
    if (type(data) is not dict or set(data) != {"schema", "store_id", "device_key"}
            or type(data["schema"]) is not int or data["schema"] != _SCHEMA
            or data["store_id"] != store_id
            or data["device_key"] != device_key):
        raise ValueError("store identity mismatch")


def _parse_dt(value, *, optional=False):
    if value is None and optional:
        return None
    if type(value) is not str or len(value) > 40:
        raise ValueError("invalid persisted timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def _dt(value):
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("timestamp required")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _validate_snapshot(snapshot, store_id):
    if (type(snapshot) is not DryRunSnapshot or snapshot.store_id != store_id
            or type(snapshot.version) is not str or not _VERSION.fullmatch(snapshot.version)
            or type(snapshot.claims) is not tuple or len(snapshot.claims) > _MAX_CLAIMS
            or snapshot.last_clock_at is None):
        raise ValueError("invalid dry-run snapshot")
    seen = set()
    for claim in snapshot.claims:
        if (type(claim) is not DryRunRecord or type(claim.fingerprint) is not str
                or not re.fullmatch(r"[0-9a-f]{64}\Z", claim.fingerprint)
                or not isinstance(claim.observed_at, datetime)
                or not isinstance(claim.completed_at, datetime)
                or claim.observed_at.tzinfo is None or claim.completed_at.tzinfo is None):
            raise ValueError("invalid dry-run claim")
        if claim.observed_at in seen:
            raise ValueError("duplicate dry-run claim")
        seen.add(claim.observed_at)
    if (snapshot.retired_through is not None
            and (not isinstance(snapshot.retired_through, datetime)
                 or snapshot.retired_through.tzinfo is None)):
        raise ValueError("invalid replay watermark")
    if (not isinstance(snapshot.last_clock_at, datetime)
            or snapshot.last_clock_at.tzinfo is None):
        raise ValueError("invalid durable clock")


def _encode_snapshot(snapshot, *, version=None):
    _validate_snapshot(snapshot, snapshot.store_id)
    return {
        "schema": _SCHEMA,
        "store_id": snapshot.store_id,
        "version": snapshot.version if version is None else version,
        "claims": [{"observed_at": _dt(c.observed_at),
                    "fingerprint": c.fingerprint,
                    "completed_at": _dt(c.completed_at)} for c in snapshot.claims],
        "retired_through": _dt(snapshot.retired_through),
        "last_clock_at": _dt(snapshot.last_clock_at),
    }


def _decode_snapshot(data, store_id):
    if (type(data) is not dict or set(data) != {
            "schema", "store_id", "version", "claims", "retired_through", "last_clock_at"}
            or type(data["schema"]) is not int or data["schema"] != _SCHEMA
            or data["store_id"] != store_id
            or type(data["version"]) is not str or not _VERSION.fullmatch(data["version"])
            or type(data["claims"]) is not list or len(data["claims"]) > _MAX_CLAIMS):
        raise ValueError("invalid dry-run state")
    claims = []
    for record in data["claims"]:
        if type(record) is not dict or set(record) != {"observed_at", "fingerprint", "completed_at"}:
            raise ValueError("invalid dry-run record")
        claims.append(DryRunRecord(
            _parse_dt(record["observed_at"]), record["fingerprint"],
            _parse_dt(record["completed_at"])))
    snapshot = DryRunSnapshot(store_id, data["version"], tuple(claims),
                              _parse_dt(data["retired_through"], optional=True),
                              _parse_dt(data["last_clock_at"]))
    _validate_snapshot(snapshot, store_id)
    return snapshot
