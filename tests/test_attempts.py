"""Synthetic claim/attempt contract; no persistence or transmission."""
import unittest
from datetime import datetime, timedelta, timezone

from cwop.attempts import (
    AttemptClaim, claim_observation, record_attempt_intent,
    record_receipt_verified, release_pre_attempt_claim,
)
from cwop.core import ValidationError


NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
DEVICE = 'synthetic-device-1'
OBSERVED = NOW - timedelta(seconds=10)
FINGERPRINT = 'synthetic-hash-a'


def acquire(claims=(), *, observed=OBSERVED, owner='worker-a', now=NOW,
            fingerprint=FINGERPRINT, lease=timedelta(seconds=30)):
    return claim_observation(
        claims, device_id=DEVICE, observed_at=observed,
        payload_fingerprint=fingerprint, owner_id=owner, now=now,
        lease_for=lease)


class AttemptClaimTests(unittest.TestCase):
    def test_same_observation_blocks_duplicate_claims(self):
        first = acquire()
        second = acquire(first.claims, owner='worker-b')
        self.assertEqual(first.action, 'claimed')
        self.assertEqual(first.generation, 1)
        self.assertEqual(second.action, 'blocked')
        self.assertEqual(second.reason, 'claim_already_in_progress')
        self.assertEqual(second.claims, first.claims)

    def test_active_claim_blocks_overlapping_cycle_for_same_device(self):
        first = acquire()
        other_observation = OBSERVED + timedelta(seconds=1)
        second = acquire(first.claims, observed=other_observation)
        self.assertEqual(second.action, 'blocked')
        self.assertEqual(second.reason, 'overlapping_device_cycle_in_progress')

    def test_different_device_can_be_claimed_independently(self):
        first = acquire()
        other = claim_observation(
            first.claims, device_id='synthetic-device-2', observed_at=OBSERVED,
            payload_fingerprint=FINGERPRINT, owner_id='worker-b', now=NOW)
        self.assertEqual(other.action, 'claimed')
        self.assertEqual(len(other.claims), 2)

    def test_utc_equivalent_observation_keys_collide(self):
        first = acquire()
        offset_time = OBSERVED.astimezone(timezone(timedelta(hours=-5)))
        duplicate = acquire(first.claims, observed=offset_time, owner='worker-b')
        self.assertEqual(duplicate.reason, 'claim_already_in_progress')

    def test_same_key_different_payload_fingerprint_fails_closed(self):
        first = acquire()
        conflict = acquire(first.claims, fingerprint='synthetic-hash-b')
        self.assertEqual(conflict.action, 'blocked')
        self.assertEqual(conflict.reason, 'payload_conflict_for_observation')
        self.assertEqual(conflict.claims, first.claims)

    def test_expired_pre_attempt_claim_reclaims_with_new_generation(self):
        first = acquire()
        later = NOW + timedelta(seconds=30)
        reclaimed = acquire(first.claims, owner='worker-b', now=later)
        self.assertEqual(reclaimed.action, 'claimed')
        self.assertEqual(reclaimed.reason, 'expired_pre_attempt_claim_reclaimed')
        self.assertEqual(reclaimed.generation, 2)
        self.assertEqual(reclaimed.claims[0].owner_id, 'worker-b')

    def test_expiry_boundary_is_inclusive(self):
        first = acquire(lease=timedelta(seconds=30))
        at_expiry = acquire(first.claims, owner='worker-b', now=NOW+timedelta(seconds=30))
        self.assertEqual(at_expiry.action, 'claimed')
        self.assertEqual(at_expiry.generation, 2)

    def test_expired_claim_reclaim_is_blocked_by_other_active_claim(self):
        first = acquire(lease=timedelta(seconds=30))
        at_expiry = NOW + timedelta(seconds=30)
        other_observation = OBSERVED + timedelta(seconds=1)
        second = acquire(first.claims, observed=other_observation,
                         owner='worker-b', now=at_expiry,
                         lease=timedelta(minutes=1))
        self.assertEqual(second.action, 'claimed')
        reclaim = acquire(second.claims, owner='worker-c', now=at_expiry+timedelta(seconds=1))
        self.assertEqual(reclaim.action, 'blocked')
        self.assertEqual(reclaim.reason, 'overlapping_device_cycle_in_progress')
        self.assertEqual(reclaim.claims, second.claims)

    def test_stale_generation_cannot_mark_intent_or_release_reclaimed_claim(self):
        first = acquire()
        reclaimed = acquire(first.claims, owner='worker-b', now=NOW+timedelta(seconds=30))
        for transition in (record_attempt_intent, release_pre_attempt_claim):
            with self.subTest(transition=transition.__name__), self.assertRaisesRegex(
                    ValidationError, 'stale claim generation'):
                transition(reclaimed.claims, device_id=DEVICE, observed_at=OBSERVED,
                           generation=first.generation, owner_id='worker-b', now=NOW+timedelta(seconds=31))

    def test_attempt_intent_is_nonretryable_and_receipt_is_separate(self):
        first = acquire()
        intent = record_attempt_intent(
            first.claims, device_id=DEVICE, observed_at=OBSERVED,
            generation=first.generation, owner_id='worker-a', now=NOW)
        self.assertEqual(intent[0].state, 'attempted_unknown')
        retry = acquire(intent, owner='worker-b', now=NOW+timedelta(days=1))
        self.assertEqual(retry.action, 'blocked')
        self.assertEqual(retry.reason, 'ambiguous_outcome_requires_review')
        verified = record_receipt_verified(
            intent, device_id=DEVICE, observed_at=OBSERVED,
            generation=first.generation, verifier_id='synthetic-reviewer',
            now=NOW+timedelta(seconds=1))
        self.assertEqual(verified[0].state, 'receipt_confirmed')
        self.assertEqual(verified[0].receipt_verified_by, 'synthetic-reviewer')
        duplicate = acquire(verified, owner='worker-c')
        self.assertEqual(duplicate.reason, 'receipt_already_confirmed')

    def test_backwards_time_fails_before_attempt_intent(self):
        first = acquire()
        with self.assertRaisesRegex(ValidationError, 'clock moved backwards'):
            record_attempt_intent(
                first.claims, device_id=DEVICE, observed_at=OBSERVED,
                generation=first.generation, owner_id='worker-a',
                now=NOW-timedelta(seconds=1))
        self.assertEqual(first.claims[0].state, 'claimed')

    def test_backwards_time_fails_before_release_and_reacquire(self):
        claimed_at = NOW - timedelta(seconds=10)
        first = acquire(now=claimed_at, observed=claimed_at)
        with self.assertRaisesRegex(ValidationError, 'clock moved backwards'):
            release_pre_attempt_claim(
                first.claims, device_id=DEVICE, observed_at=OBSERVED,
                generation=first.generation, owner_id='worker-a',
                now=claimed_at-timedelta(seconds=1))
        released = release_pre_attempt_claim(
            first.claims, device_id=DEVICE, observed_at=OBSERVED,
            generation=first.generation, owner_id='worker-a', now=NOW)
        with self.assertRaisesRegex(ValidationError, 'clock moved backwards'):
            # This is after the original claim but before the later release.
            acquire(released, owner='worker-b', now=NOW-timedelta(seconds=1))

    def test_release_only_applies_before_attempt_intent_and_fences_old_owner(self):
        first = acquire()
        released = release_pre_attempt_claim(
            first.claims, device_id=DEVICE, observed_at=OBSERVED,
            generation=first.generation, owner_id='worker-a', now=NOW)
        self.assertEqual(released[0].state, 'released')
        second = acquire(released, owner='worker-a')
        self.assertEqual(second.generation, 2)
        with self.assertRaisesRegex(ValidationError, 'stale claim generation'):
            release_pre_attempt_claim(
                second.claims, device_id=DEVICE, observed_at=OBSERVED,
                generation=first.generation, owner_id='worker-a', now=NOW)

    def test_release_cannot_clear_attempted_unknown(self):
        first = acquire()
        intent = record_attempt_intent(
            first.claims, device_id=DEVICE, observed_at=OBSERVED,
            generation=first.generation, owner_id='worker-a', now=NOW)
        with self.assertRaisesRegex(ValidationError, 'only a pre-attempt claim'):
            release_pre_attempt_claim(
                intent, device_id=DEVICE, observed_at=OBSERVED,
                generation=first.generation, owner_id='worker-a', now=NOW)

    def test_invalid_snapshot_and_time_fail_closed(self):
        for bad_claims, kwargs in (
            ((), {'observed': OBSERVED.replace(tzinfo=None)}),
            ((object(),), {}),
            ((AttemptClaim(DEVICE, OBSERVED, FINGERPRINT, 1, 'worker', NOW,
                           NOW+timedelta(seconds=1), 'claimed', NOW),), {}),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                acquire(bad_claims, **kwargs)
        with self.assertRaises(ValidationError):
            acquire((), observed=NOW+timedelta(seconds=1))


if __name__ == '__main__':
    unittest.main()
