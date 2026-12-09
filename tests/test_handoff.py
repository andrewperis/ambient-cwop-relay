"""No-network fake-store handoff integration. No provider durability claim."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from cwop.core import Observation
from cwop.handoff import Snapshot, CommitResult, run_synthetic_handoff

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Store:
    def __init__(self):
        self.version = 0
        self.claims = ()
        self.writes = []
        self.hook = lambda n: None
        self.responses = {}

    def read(self, device):
        return Snapshot(str(self.version), self.claims)

    def compare_and_swap(self, device, expected, claims):
        self.writes.append(claims)
        if expected != str(self.version):
            return CommitResult('conflict')
        response = self.responses.get(len(self.writes), 'committed')
        if response in ('committed', 'lost'):
            self.version += 1
            self.claims = claims
        self.hook(len(self.writes))
        if response == 'raise':
            raise RuntimeError('SECRET exception')
        if response == 'lost':
            return CommitResult('unknown')
        return CommitResult(response, str(self.version) if response == 'committed' else None)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.now = NOW
        self.calls = []
        self.auth = True
        self.obs = Observation(NOW, temp_f=70, humidity_pct=50)

    def run_cycle(self, **overrides):
        args = dict(device_id='synthetic-device', owner_id='owner-1',
                    store=self.store, sink=self.calls.append,
                    utc_clock=lambda: self.now, authorize=lambda: self.auth)
        args.update(overrides)
        with patch('socket.socket', side_effect=AssertionError('network attempted')):
            return run_synthetic_handoff(self.obs, **args)

    def test_success_intent_precedes_sink_and_return_is_not_receipt(self):
        def sink(packet):
            self.assertEqual(self.store.claims[0].state, 'attempted_unknown')
            self.calls.append(packet)
            return 'receipt_confirmed'  # deliberately ignored
        result = self.run_cycle(sink=sink)
        self.assertEqual(result.reason, 'sink_returned_without_receipt')
        self.assertEqual(result.outcome, 'attempted_unknown')
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0].startswith(b'TEST01>'))
        self.assertIn(b'0000.00N/00000.00E', self.calls[0])
        self.assertEqual(len(self.store.writes), 2)

    def test_repeated_invocation_does_not_resend(self):
        self.run_cycle()
        result = self.run_cycle(owner_id='owner-2')
        self.assertEqual(result.reason, 'ambiguous_outcome_requires_review')
        self.assertEqual(len(self.calls), 1)

    def test_sink_exception_never_retries(self):
        def sink(packet):
            self.calls.append(packet)
            raise TimeoutError('SECRET packet')
        result = self.run_cycle(sink=sink)
        self.assertEqual(result.reason, 'sink_outcome_unknown')
        self.run_cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn('SECRET', repr(result))

    def test_no_handoff_without_both_confirmed_commits(self):
        for step in (1, 2):
            for outcome in ('conflict', 'unknown', 'lost', 'raise', 'anything'):
                with self.subTest(step=step, outcome=outcome):
                    self.store = Store()
                    self.store.responses[step] = outcome
                    result = self.run_cycle()
                    self.assertEqual(self.calls, [])
                    self.assertEqual(len(self.store.writes), step)
                    self.assertNotIn('SECRET', repr(result))

    def test_lost_intent_ack_is_not_resumed_as_send(self):
        self.store.responses[2] = 'lost'
        self.run_cycle()
        self.assertEqual(self.store.claims[0].state, 'attempted_unknown')
        result = self.run_cycle(owner_id='owner-2')
        self.assertEqual(result.reason, 'ambiguous_outcome_requires_review')
        self.assertEqual(self.calls, [])

    def test_post_commit_expiry_or_staleness_blocks_sink(self):
        for step in (1, 2):
            for delta in (30, 601):
                with self.subTest(step=step, delta=delta):
                    self.store = Store()
                    self.now = NOW
                    self.store.hook = lambda n: setattr(self, 'now', NOW + timedelta(seconds=delta)) if n == step else None
                    result = self.run_cycle()
                    self.assertEqual(self.calls, [])
                    self.assertEqual(len(self.store.writes), step)
                    self.assertEqual(result.outcome, 'attempted_unknown' if step == 2 else 'blocked')

    def test_authorization_changes_after_each_commit(self):
        for step in (1, 2):
            self.store = Store()
            self.auth = True
            self.store.hook = lambda n: setattr(self, 'auth', False) if n == step else None
            self.run_cycle()
            self.assertEqual(self.calls, [])
            self.assertEqual(len(self.store.writes), step)

    def test_initial_authorization_is_strict(self):
        for value in (False, None, 1, 'true'):
            self.auth = value
            self.run_cycle()
        self.assertEqual(self.store.writes, [])

    def test_clock_reversal_and_naive_time_block(self):
        for invalid in (NOW - timedelta(seconds=1), NOW.replace(tzinfo=None)):
            self.store = Store()
            self.now = NOW
            self.store.hook = lambda n: setattr(self, 'now', invalid)
            self.run_cycle()
            self.assertEqual(self.calls, [])

    def test_invalid_or_stale_observation_never_claimed(self):
        for obs in (Observation(NOW, temp_f=500), Observation(NOW-timedelta(seconds=601), temp_f=70), Observation(NOW+timedelta(seconds=1), temp_f=70)):
            self.obs = obs
            self.run_cycle()
        self.assertEqual(self.store.writes, [])

    def test_invalid_snapshot_and_ack_fail_closed(self):
        self.store.read = lambda _: Snapshot('', ())
        self.run_cycle()
        self.assertEqual(self.store.writes, [])
        for ack in (True, CommitResult('committed', '0'), CommitResult('committed', ''), CommitResult('committed', 1)):
            self.store = Store()
            self.store.compare_and_swap = lambda *a: ack
            self.run_cycle()
            self.assertEqual(self.calls, [])

    def test_competing_claim_between_read_and_commit_blocks(self):
        original = self.store.compare_and_swap
        def competing(*args):
            self.store.version += 1
            return original(*args)
        self.store.compare_and_swap = competing
        self.run_cycle()
        self.assertEqual(self.calls, [])

    def test_authorization_delay_before_intent_leaves_recoverable_claim(self):
        n = 0
        def authorize():
            nonlocal n
            n += 1
            if n == 3:
                self.now += timedelta(seconds=31)
            return True
        self.run_cycle(authorize=authorize)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.store.writes), 1)
        self.assertEqual(self.store.claims[0].state, 'claimed')

    def test_authorization_delay_before_claim_rechecks_freshness(self):
        n = 0
        def authorize():
            nonlocal n
            n += 1
            if n == 2:
                self.now += timedelta(seconds=601)
            return True
        self.run_cycle(authorize=authorize)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.writes, [])

    def test_authorization_delay_at_final_boundary_blocks(self):
        n = 0
        def authorize():
            nonlocal n
            n += 1
            if n == 4:
                self.now += timedelta(seconds=31)
            return True
        self.run_cycle(authorize=authorize)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.claims[0].state, 'attempted_unknown')


if __name__ == '__main__':
    unittest.main()
