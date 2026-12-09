"""Pure, synthetic claim/attempt state transitions for future idempotency design.

This module only transforms caller-supplied immutable snapshots. It has no store,
atomicity, transport, or delivery guarantees. A real store must commit each
transition with a conditional compare-and-swap/transaction against the inspected
snapshot version; an atomic write alone does not serialize competing decisions.
It must persist an attempt-intent state before any possible send.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from .core import ValidationError, utc


@dataclass(frozen=True)
class AttemptClaim:
    """Synthetic claim keyed by explicit device identity and observation time."""
    device_id: str
    observed_at: datetime
    payload_fingerprint: str
    generation: int
    owner_id: str
    claimed_at: datetime
    expires_at: datetime | None
    state: Literal['claimed', 'released', 'attempted_unknown', 'receipt_confirmed'] = 'claimed'
    attempt_intent_at: datetime | None = None
    receipt_verified_by: str | None = None
    released_at: datetime | None = None


@dataclass(frozen=True)
class ClaimDecision:
    action: Literal['claimed', 'blocked']
    reason: str
    claims: tuple[AttemptClaim, ...]
    generation: int | None = None


def _identifier(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f'{name} must be a non-empty string')
    return value


def _snapshot(claims):
    if not isinstance(claims, (tuple, list)):
        raise ValidationError('claims must be a tuple or list')
    result = tuple(claims)
    keys = set()
    for claim in result:
        if not isinstance(claim, AttemptClaim):
            raise ValidationError('invalid claim record')
        device_id = _identifier(claim.device_id, 'device_id')
        observed_at = utc(claim.observed_at)
        _identifier(claim.payload_fingerprint, 'payload_fingerprint')
        if isinstance(claim.generation, bool) or not isinstance(claim.generation, int) or claim.generation < 1:
            raise ValidationError('invalid claim generation')
        _identifier(claim.owner_id, 'owner_id')
        claimed_at = utc(claim.claimed_at)
        key = (device_id, observed_at)
        if key in keys:
            raise ValidationError('duplicate claim key')
        keys.add(key)
        if claim.state == 'claimed':
            if (claim.expires_at is None or claim.attempt_intent_at is not None
                    or claim.receipt_verified_by is not None or claim.released_at is not None):
                raise ValidationError('invalid pre-attempt claim state')
            if utc(claim.expires_at) <= claimed_at:
                raise ValidationError('claim expiry must follow claim time')
        elif claim.state == 'released':
            if (claim.expires_at is not None or claim.attempt_intent_at is not None
                    or claim.receipt_verified_by is not None or claim.released_at is None):
                raise ValidationError('invalid released claim state')
            if utc(claim.released_at) < claimed_at:
                raise ValidationError('release precedes claim')
        elif claim.state in ('attempted_unknown', 'receipt_confirmed'):
            if (claim.expires_at is not None or claim.attempt_intent_at is None
                    or claim.released_at is not None):
                raise ValidationError('invalid attempted claim state')
            if utc(claim.attempt_intent_at) < claimed_at:
                raise ValidationError('attempt intent precedes claim')
            if claim.state == 'attempted_unknown' and claim.receipt_verified_by is not None:
                raise ValidationError('unknown attempt has receipt evidence')
            if claim.state == 'receipt_confirmed':
                _identifier(claim.receipt_verified_by, 'receipt_verified_by')
        else:
            raise ValidationError('invalid claim state')
    return result


def claim_observation(claims, *, device_id, observed_at, payload_fingerprint,
                      owner_id, now,
                      lease_for=timedelta(seconds=30)) -> ClaimDecision:
    """Classify and return a new snapshot without storing or transmitting anything.

    A live pre-attempt claim blocks another observation for that device. Expired
    pre-attempt claims may be reclaimed because no attempt intent was recorded.
    Unknown and receipt-confirmed outcomes never auto-expire or auto-retry.
    """
    snapshot = _snapshot(claims)
    device = _identifier(device_id, 'device_id')
    fingerprint = _identifier(payload_fingerprint, 'payload_fingerprint')
    owner = _identifier(owner_id, 'owner_id')
    observed, current = utc(observed_at), utc(now)
    if observed > current:
        raise ValidationError('observation is in the future')
    if not isinstance(lease_for, timedelta) or lease_for <= timedelta(0):
        raise ValidationError('lease_for must be a positive timedelta')
    try:
        expires = current + lease_for
    except OverflowError as exc:
        raise ValidationError('invalid claim expiry') from exc
    key = (device, observed)
    by_key = {(claim.device_id, utc(claim.observed_at)): i
              for i, claim in enumerate(snapshot)}
    index = by_key.get(key)
    if index is not None:
        existing = snapshot[index]
        if existing.payload_fingerprint != fingerprint:
            return ClaimDecision('blocked', 'payload_conflict_for_observation', snapshot)
        if existing.state == 'receipt_confirmed':
            return ClaimDecision('blocked', 'receipt_already_confirmed', snapshot)
        if existing.state == 'attempted_unknown':
            return ClaimDecision('blocked', 'ambiguous_outcome_requires_review', snapshot)
        if current < utc(existing.claimed_at):
            raise ValidationError('claim clock moved backwards')
        if existing.state == 'released' and current < utc(existing.released_at):
            raise ValidationError('claim clock moved backwards')
        if existing.state == 'claimed' and utc(existing.expires_at) > current:
            return ClaimDecision('blocked', 'claim_already_in_progress', snapshot)
        for other_index, other in enumerate(snapshot):
            if (other_index != index and other.device_id == device
                    and other.state == 'claimed' and utc(other.expires_at) > current):
                return ClaimDecision('blocked', 'overlapping_device_cycle_in_progress', snapshot)
        generation = existing.generation + 1
        updated = AttemptClaim(device, observed, fingerprint, generation,
                               owner, current, expires)
        return ClaimDecision('claimed', 'expired_pre_attempt_claim_reclaimed',
                             snapshot[:index] + (updated,) + snapshot[index + 1:],
                             generation)

    for existing in snapshot:
        if (existing.device_id == device and existing.state == 'claimed'
                and utc(existing.expires_at) > current):
            return ClaimDecision('blocked', 'overlapping_device_cycle_in_progress', snapshot)
    new_claim = AttemptClaim(device, observed, fingerprint, 1, owner, current, expires)
    return ClaimDecision('claimed', 'claim_acquired', snapshot + (new_claim,), 1)


def _find_owned_claim(claims, *, device_id, observed_at, generation, owner_id, now):
    snapshot = _snapshot(claims)
    device = _identifier(device_id, 'device_id')
    owner = _identifier(owner_id, 'owner_id')
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValidationError('invalid claim generation')
    observed, current = utc(observed_at), utc(now)
    for index, claim in enumerate(snapshot):
        if (claim.device_id, utc(claim.observed_at)) != (device, observed):
            continue
        if claim.owner_id != owner:
            raise ValidationError('claim owner mismatch')
        if claim.generation != generation:
            raise ValidationError('stale claim generation')
        return snapshot, index, claim, current
    raise ValidationError('claim not found')


def record_attempt_intent(claims, *, device_id, observed_at, generation, owner_id, now):
    """Mark possible external handoff before it occurs; subsequent retry is barred.

    A production implementation must persist this transition atomically before
    handing a packet to a transport. This synthetic helper does not perform handoff.
    """
    snapshot, index, claim, current = _find_owned_claim(
        claims, device_id=device_id, observed_at=observed_at, generation=generation,
        owner_id=owner_id, now=now)
    if claim.state != 'claimed':
        raise ValidationError('attempt intent requires a pre-attempt claim')
    if current < utc(claim.claimed_at):
        raise ValidationError('claim clock moved backwards')
    if utc(claim.expires_at) <= current:
        raise ValidationError('claim expired before attempt intent')
    updated = replace(claim, state='attempted_unknown', expires_at=None,
                      attempt_intent_at=current)
    return snapshot[:index] + (updated,) + snapshot[index + 1:]


def release_pre_attempt_claim(claims, *, device_id, observed_at, generation, owner_id, now):
    """Release a claim only before attempt intent; caller asserts nothing was sent."""
    snapshot, index, claim, current = _find_owned_claim(
        claims, device_id=device_id, observed_at=observed_at, generation=generation,
        owner_id=owner_id, now=now)
    if claim.state != 'claimed':
        raise ValidationError('only a pre-attempt claim may be released')
    if current < utc(claim.claimed_at):
        raise ValidationError('claim clock moved backwards')
    released = replace(claim, state='released', expires_at=None, released_at=current)
    return snapshot[:index] + (released,) + snapshot[index + 1:]


def record_receipt_verified(claims, *, device_id, observed_at, generation,
                            verifier_id, now):
    """Record caller-verified receipt; this function performs no receipt check."""
    snapshot = _snapshot(claims)
    device = _identifier(device_id, 'device_id')
    verifier = _identifier(verifier_id, 'verifier_id')
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValidationError('invalid claim generation')
    observed, current = utc(observed_at), utc(now)
    for index, claim in enumerate(snapshot):
        if (claim.device_id, utc(claim.observed_at)) != (device, observed):
            continue
        if claim.generation != generation:
            raise ValidationError('stale claim generation')
        if claim.state == 'receipt_confirmed':
            return snapshot
        if claim.state != 'attempted_unknown':
            raise ValidationError('receipt confirmation requires attempt intent')
        if current < utc(claim.attempt_intent_at):
            raise ValidationError('receipt verification precedes attempt intent')
        # The verifier identifier documents the caller's attestation in the API;
        # no external verification is performed by this offline model.
        updated = replace(claim, state='receipt_confirmed', receipt_verified_by=verifier)
        return snapshot[:index] + (updated,) + snapshot[index + 1:]
    raise ValidationError('claim not found')
