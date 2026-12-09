"""Deterministic persistence-contract rehearsal; no durable store or sender."""
import unittest
from datetime import datetime, timedelta, timezone

from cwop.attempts import (
    claim_observation,
    record_attempt_intent,
    release_pre_attempt_claim,
)
from cwop.core import ValidationError
from cwop.cycle import decide_cycle


NOW = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
DEVICE = 'synthetic-device-1'
OBSERVED = NOW - timedelta(seconds=10)
FINGERPRINT = 'synthetic-hash-a'
LEASE = timedelta(seconds=30)


class VersionedFakeStore:
    """Tiny in-memory CAS model, scoped only to these deterministic tests.

    The version covers the complete per-device claim snapshot, not one
    observation key. A per-key version would let distinct observations for the
    same device bypass the reducer's overlap check. This fake says nothing about
    durability, processes, databases, or provider transactions.
    """

    def __init__(self):
        self._version = 0
        self._claims = ()
        self._reread_required = False
        self.read_count = 0

    def read(self):
        self.read_count += 1
        self._reread_required = False
        return self._version, self._claims

    def compare_and_swap(self, expected_version, claims, *, apply=True,
                         acknowledgement='confirmed'):
        if self._reread_required:
            raise AssertionError('reread required after uncertain acknowledgement')
        if expected_version != self._version:
            return 'conflict'
        if apply:
            self._version += 1
            self._claims = tuple(claims)
        if acknowledgement == 'uncertain':
            self._reread_required = True
            return 'uncertain'
        return 'committed' if apply else 'not_committed'


def acquire(claims, *, observed=OBSERVED, owner='worker-a', now=NOW,
            fingerprint=FINGERPRINT, lease=LEASE):
    return claim_observation(
        claims,
        device_id=DEVICE,
        observed_at=observed,
        payload_fingerprint=fingerprint,
        owner_id=owner,
        now=now,
        lease_for=lease,
    )


class AttemptRehearsalTests(unittest.TestCase):
    def test_same_snapshot_workers_have_one_cas_winner(self):
        store = VersionedFakeStore()
        version_a, claims_a = store.read()
        version_b, claims_b = store.read()

        candidate_a = acquire(claims_a, owner='worker-a')
        candidate_b = acquire(claims_b, owner='worker-b')
        self.assertEqual(candidate_a.action, 'claimed')
        self.assertEqual(candidate_b.action, 'claimed')
        self.assertEqual(candidate_a.claims[0].generation, 1)
        self.assertEqual(candidate_b.claims[0].generation, 1)

        self.assertEqual(
            store.compare_and_swap(version_a, candidate_a.claims), 'committed')
        self.assertEqual(
            store.compare_and_swap(version_b, candidate_b.claims), 'conflict')
        latest_version, latest = store.read()
        self.assertEqual(latest_version, 1)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0].owner_id, 'worker-a')
        retry_b = acquire(latest, owner='worker-b')
        self.assertEqual(retry_b.action, 'blocked')
        self.assertEqual(retry_b.reason, 'claim_already_in_progress')

    def test_distinct_observations_for_one_device_share_a_cas_boundary(self):
        store = VersionedFakeStore()
        version_a, claims_a = store.read()
        version_b, claims_b = store.read()
        observation_b = OBSERVED + timedelta(seconds=1)

        candidate_a = acquire(claims_a, observed=OBSERVED, owner='worker-a')
        candidate_b = acquire(
            claims_b, observed=observation_b, owner='worker-b')
        self.assertEqual(candidate_a.action, 'claimed')
        self.assertEqual(candidate_b.action, 'claimed')
        self.assertEqual(
            store.compare_and_swap(version_a, candidate_a.claims), 'committed')
        self.assertEqual(
            store.compare_and_swap(version_b, candidate_b.claims), 'conflict')

        latest_version, latest = store.read()
        self.assertEqual(latest_version, 1)
        self.assertEqual(len(latest), 1)
        retry_b = acquire(latest, observed=observation_b, owner='worker-b')
        self.assertEqual(retry_b.action, 'blocked')
        self.assertEqual(
            retry_b.reason, 'overlapping_device_cycle_in_progress')

    def test_expiry_reclaim_version_and_generation_fence_stale_intent(self):
        store = VersionedFakeStore()
        version_0, empty = store.read()
        first = acquire(empty, owner='worker-a')
        self.assertEqual(
            store.compare_and_swap(version_0, first.claims), 'committed')

        stale_version, stale_snapshot = store.read()
        stale_intent = record_attempt_intent(
            stale_snapshot,
            device_id=DEVICE,
            observed_at=OBSERVED,
            generation=first.generation,
            owner_id='worker-a',
            now=NOW + timedelta(seconds=1),
        )

        reclaim_version, reclaim_snapshot = store.read()
        reclaimed = acquire(
            reclaim_snapshot,
            owner='worker-b',
            now=NOW + LEASE,
        )
        self.assertEqual(reclaimed.generation, 2)
        self.assertEqual(
            store.compare_and_swap(reclaim_version, reclaimed.claims),
            'committed',
        )
        self.assertEqual(
            store.compare_and_swap(stale_version, stale_intent), 'conflict')

        latest_version, latest = store.read()
        self.assertEqual(latest_version, 2)
        self.assertEqual(latest[0].owner_id, 'worker-b')
        self.assertEqual(latest[0].generation, 2)
        self.assertEqual(latest[0].state, 'claimed')
        with self.assertRaisesRegex(ValidationError, 'stale claim generation'):
            record_attempt_intent(
                latest,
                device_id=DEVICE,
                observed_at=OBSERVED,
                generation=first.generation,
                owner_id='worker-b',
                now=NOW + LEASE + timedelta(seconds=1),
            )

    def test_uncertain_claim_ack_requires_reread_before_intent_commit(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                store = VersionedFakeStore()
                version, empty = store.read()
                candidate = acquire(empty)
                ack = store.compare_and_swap(
                    version, candidate.claims, apply=applied,
                    acknowledgement='uncertain')
                self.assertEqual(ack, 'uncertain')

                # This is the unsafe progression: assuming the claim succeeded
                # and trying to persist intent before checking its outcome.
                assumed_intent = record_attempt_intent(
                    candidate.claims,
                    device_id=DEVICE,
                    observed_at=OBSERVED,
                    generation=candidate.generation,
                    owner_id='worker-a',
                    now=NOW,
                )
                with self.assertRaisesRegex(AssertionError, 'reread required'):
                    store.compare_and_swap(version, assumed_intent)

                current_version, current = store.read()
                self.assertEqual(store.read_count, 2)
                if applied:
                    self.assertEqual(current_version, 1)
                    self.assertEqual(current[0].state, 'claimed')
                    self.assertIsNone(current[0].attempt_intent_at)
                else:
                    self.assertEqual(current_version, 0)
                    self.assertEqual(current, ())

    def test_uncertain_intent_ack_requires_reread_and_never_assumes_retry(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                store = VersionedFakeStore()
                version, empty = store.read()
                first = acquire(empty)
                self.assertEqual(
                    store.compare_and_swap(version, first.claims), 'committed')

                intent_version, claimed = store.read()
                intent = record_attempt_intent(
                    claimed,
                    device_id=DEVICE,
                    observed_at=OBSERVED,
                    generation=first.generation,
                    owner_id='worker-a',
                    now=NOW,
                )
                ack = store.compare_and_swap(
                    intent_version, intent, apply=applied,
                    acknowledgement='uncertain')
                self.assertEqual(ack, 'uncertain')
                with self.assertRaisesRegex(AssertionError, 'reread required'):
                    store.compare_and_swap(intent_version, intent)

                _, latest = store.read()
                retry = acquire(
                    latest, owner='worker-b', now=NOW + timedelta(seconds=1))
                self.assertEqual(retry.action, 'blocked')
                if applied:
                    self.assertEqual(latest[0].state, 'attempted_unknown')
                    self.assertEqual(
                        retry.reason, 'ambiguous_outcome_requires_review')
                else:
                    self.assertEqual(latest[0].state, 'claimed')
                    self.assertEqual(
                        retry.reason, 'claim_already_in_progress')

    def test_restart_reclaims_expired_pre_attempt_but_not_unknown(self):
        store = VersionedFakeStore()
        version, empty = store.read()
        first = acquire(empty, owner='worker-a')
        self.assertEqual(
            store.compare_and_swap(version, first.claims), 'committed')

        # Restart-shaped reread: this fake is only in memory, so this does not
        # claim to exercise a process restart or durable storage.
        expired_version, expired = store.read()
        reclaimed = acquire(
            expired, owner='worker-b', now=NOW + LEASE)
        self.assertEqual(reclaimed.action, 'claimed')
        self.assertEqual(reclaimed.generation, 2)
        self.assertEqual(
            store.compare_and_swap(expired_version, reclaimed.claims),
            'committed',
        )

        current_version, claimed = store.read()
        intent = record_attempt_intent(
            claimed,
            device_id=DEVICE,
            observed_at=OBSERVED,
            generation=reclaimed.generation,
            owner_id='worker-b',
            now=NOW + LEASE + timedelta(seconds=1),
        )
        self.assertEqual(
            store.compare_and_swap(current_version, intent), 'committed')

        _, after_restart = store.read()
        retry = acquire(
            after_restart, owner='worker-c', now=NOW + timedelta(days=1))
        self.assertEqual(retry.action, 'blocked')
        self.assertEqual(retry.reason, 'ambiguous_outcome_requires_review')
        self.assertEqual(after_restart[0].state, 'attempted_unknown')

    def test_freshness_recheck_after_store_delay_releases_before_intent(self):
        observed = NOW - timedelta(seconds=599)
        max_age = timedelta(seconds=600)
        initial_eligibility = decide_cycle(
            observed_at=observed, now=NOW, max_age=max_age)
        self.assertEqual(initial_eligibility.action, 'preview')
        self.assertEqual(
            initial_eligibility.reason, 'eligible_for_local_preview_only')

        store = VersionedFakeStore()
        version, empty = store.read()
        candidate = acquire(empty, observed=observed, now=NOW)
        self.assertEqual(candidate.action, 'claimed')
        self.assertEqual(
            store.compare_and_swap(version, candidate.claims), 'committed')

        # Deterministic simulated persistence delay crosses max_age without a
        # real sleep. Preview eligibility never marks an attempt as made.
        delayed_now = NOW + timedelta(seconds=2)
        delayed_eligibility = decide_cycle(
            observed_at=observed, now=delayed_now, max_age=max_age)
        self.assertEqual(delayed_eligibility.action, 'stale')
        self.assertEqual(delayed_eligibility.reason, 'observation_too_old')

        latest_version, latest = store.read()
        released = release_pre_attempt_claim(
            latest,
            device_id=DEVICE,
            observed_at=observed,
            generation=candidate.generation,
            owner_id='worker-a',
            now=delayed_now,
        )
        self.assertEqual(
            store.compare_and_swap(latest_version, released), 'committed')
        _, final = store.read()
        self.assertEqual(final[0].state, 'released')
        self.assertIsNone(final[0].attempt_intent_at)
        self.assertIsNone(final[0].receipt_verified_by)


if __name__ == '__main__':
    unittest.main()
