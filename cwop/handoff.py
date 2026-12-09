"""Offline intent-before-handoff coordinator with injected store and test sink.

No default store, sink, credentials, socket, retry, or service integration exists.
All packets use TEST01 at 0,0. Store acknowledgements are a caller contract, not
proof of persistence. See docs/SERVICE.md before implementing any real adapter.
"""
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from .attempts import claim_observation, record_attempt_intent, _snapshot
from .core import format_packet, utc


@dataclass(frozen=True)
class Snapshot:
    """Opaque nonempty version and immutable full claim set for one device."""
    version: str
    claims: tuple


@dataclass(frozen=True)
class CommitResult:
    """status: committed, conflict, or unknown. Only committed permits progress."""
    status: str
    version: str | None = None


@dataclass(frozen=True)
class HandoffReport:
    outcome: str
    reason: str


def run_synthetic_handoff(observation, *, device_id, owner_id, store,
                          sink, utc_clock, authorize,
                          lease_for=timedelta(seconds=30)):
    """Attempt one TEST01 packet handoff to an injected offline test sink.

    store.read(device_id) -> Snapshot; store.compare_and_swap(device_id,
    expected_version, claims) -> CommitResult. CAS must serialize the WHOLE device
    snapshot, durably commit before acknowledging, and return a new unique version.
    No failed/uncertain operation is retried, including a lost acknowledgement.
    sink(packet_bytes) has no receipt semantics, regardless of its return value.
    authorize() must return the boolean True, and is checked after blocking steps.
    Synchronous injected callbacks cannot be interrupted or given hard deadlines.
    """
    intent_confirmed = False
    try:
        previous = None

        def sample():
            nonlocal previous
            current = utc(utc_clock())
            if previous is not None and current < previous:
                raise ValueError('clock reversed')
            previous = current
            return current

        def allowed():
            return authorize() is True

        def usable(current, expiry=None):
            # Regenerate solely for validation; timestamps in the packet retain
            # the observation time. Strictly reject future timestamps for claims.
            if utc(observation.observed_at) > current:
                raise ValueError('future observation')
            if expiry is not None and current >= expiry:
                raise ValueError('lease expired')
            return format_packet(observation, now=current, station_id='TEST01',
                                 latitude=0, longitude=0).encode('ascii')

        if not callable(sink) or not callable(utc_clock) or not callable(authorize):
            raise ValueError('invalid callback')
        now = sample()
        packet = usable(now)
        fingerprint = sha256(packet).hexdigest()
        if not allowed():
            return HandoffReport('blocked', 'authorization_denied')
        snapshot = store.read(device_id)
        if (type(snapshot) is not Snapshot or type(snapshot.version) is not str
                or not snapshot.version or type(snapshot.claims) is not tuple):
            raise ValueError('invalid snapshot')
        claims = _snapshot(snapshot.claims)
        if any(c.device_id != device_id for c in claims):
            raise ValueError('snapshot device mismatch')
        now = sample()
        usable(now)
        if not allowed():
            return HandoffReport('blocked', 'authorization_denied')
        now = sample()
        usable(now)
        decision = claim_observation(
            claims, device_id=device_id, observed_at=observation.observed_at,
            payload_fingerprint=fingerprint, owner_id=owner_id, now=now,
            lease_for=lease_for)
        if decision.action != 'claimed':
            return HandoffReport('blocked', decision.reason)
        expiry = next(c.expires_at for c in decision.claims
                      if c.observed_at == observation.observed_at)
        ack = store.compare_and_swap(device_id, snapshot.version, decision.claims)
        if not _committed(ack, snapshot.version):
            return HandoffReport('blocked', 'claim_commit_unconfirmed')
        now = sample()
        usable(now, expiry)
        if not allowed():
            return HandoffReport('blocked', 'authorization_denied')
        now = sample()
        usable(now, expiry)
        intended = record_attempt_intent(
            decision.claims, device_id=device_id,
            observed_at=observation.observed_at, generation=decision.generation,
            owner_id=owner_id, now=now)
        intent_ack = store.compare_and_swap(device_id, ack.version, intended)
        if not _committed(intent_ack, ack.version):
            return HandoffReport('blocked', 'intent_commit_unconfirmed')
        intent_confirmed = True
        now = sample()
        usable(now, expiry)
        if not allowed():
            return HandoffReport('attempted_unknown', 'authorization_denied_after_intent')
        # Final time sample follows authorization, which can itself take time.
        usable(sample(), expiry)
        try:
            sink(packet)
        except Exception:
            return HandoffReport('attempted_unknown', 'sink_outcome_unknown')
        return HandoffReport('attempted_unknown', 'sink_returned_without_receipt')
    except Exception:
        # Even a store exception may mean its write committed; never retry here.
        return HandoffReport('attempted_unknown' if intent_confirmed else 'blocked',
                             'handoff_stopped_requires_reread')


def _committed(result, previous_version):
    return (type(result) is CommitResult and result.status == 'committed'
            and type(result.version) is str and bool(result.version)
            and result.version != previous_version)
