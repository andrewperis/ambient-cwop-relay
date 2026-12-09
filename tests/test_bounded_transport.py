import unittest

from cwop.bounded_transport import TransportError, collect_chunks, collect_with_retries


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class BoundedTransportTests(unittest.TestCase):
    def test_collects_chunks_and_passes_decreasing_remaining_time(self):
        clock = FakeClock()
        chunks = iter([b'ab', b'cd', b''])
        timeouts = []

        def read_chunk(*, timeout):
            timeouts.append(timeout)
            clock.now += 1
            return next(chunks)

        self.assertEqual(collect_chunks(read_chunk, clock=clock, deadline=10, max_bytes=4), b'abcd')
        self.assertEqual(timeouts, [10, 9, 8])

    def test_checks_size_before_buffering_oversized_chunk(self):
        clock = FakeClock()
        observed = []

        def read_chunk(*, timeout):
            observed.append(timeout)
            return b'12345'

        with self.assertRaises(TransportError) as caught:
            collect_chunks(read_chunk, clock=clock, deadline=10, max_bytes=4)
        self.assertEqual(caught.exception.code, 'response_too_large')
        self.assertEqual(len(observed), 1)
        self.assertEqual(str(caught.exception), 'response_too_large')

    def test_delayed_chunk_hits_total_deadline(self):
        clock = FakeClock()

        def read_chunk(*, timeout):
            self.assertEqual(timeout, 3)
            clock.now = 3
            return b'delayed'

        with self.assertRaises(TransportError) as caught:
            collect_chunks(read_chunk, clock=clock, deadline=3, max_bytes=20)
        self.assertEqual(caught.exception.code, 'request_timeout')

    def test_deadline_checked_before_each_later_read(self):
        clock = FakeClock()
        calls = []

        def read_chunk(*, timeout):
            calls.append(timeout)
            clock.now += 0.6
            return b'x'

        with self.assertRaises(TransportError) as caught:
            collect_chunks(read_chunk, clock=clock, deadline=1, max_bytes=10)
        self.assertEqual(caught.exception.code, 'request_timeout')
        self.assertEqual(calls, [1, 0.4])

    def test_reader_failures_are_sanitized(self):
        clock = FakeClock()

        def read_chunk(*, timeout):
            raise RuntimeError('secret URL and response body')

        with self.assertRaises(TransportError) as caught:
            collect_chunks(read_chunk, clock=clock, deadline=5, max_bytes=10)
        self.assertEqual(str(caught.exception), 'transport_failure')
        self.assertNotIn('secret', repr(caught.exception))

    def test_reader_transport_error_code_is_allowlisted_and_cause_suppressed(self):
        clock = FakeClock()
        secret = 'private-sentinel'
        for supplied in (secret, ['unhashable'], None):
            def malicious_reader(*, timeout):
                try:
                    raise RuntimeError(secret)
                except RuntimeError as cause:
                    raise TransportError(supplied) from cause

            with self.subTest(code_type=type(supplied)), self.assertRaises(TransportError) as caught:
                collect_chunks(malicious_reader, clock=clock, deadline=5, max_bytes=10)
            self.assertEqual(str(caught.exception), 'transport_failure')
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__)
            self.assertNotIn(secret, repr(caught.exception))

    def test_retries_share_a_single_deadline(self):
        clock = FakeClock()
        opened = []

        def open_reader(*, timeout):
            opened.append(timeout)
            if len(opened) == 1:
                clock.now += 1
                raise TimeoutError('private details')
            chunks = iter([b'ok', b''])
            return lambda *, timeout: next(chunks)

        self.assertEqual(collect_with_retries(open_reader, clock=clock, total_timeout=5,
                                              max_bytes=4, retries=1), b'ok')
        self.assertEqual(opened, [5, 4])

    def test_retry_cannot_reset_total_deadline(self):
        clock = FakeClock()
        opened = []

        def open_reader(*, timeout):
            opened.append(timeout)
            clock.now += timeout
            raise TimeoutError('secret')

        with self.assertRaises(TransportError) as caught:
            collect_with_retries(open_reader, clock=clock, total_timeout=2,
                                 max_bytes=4, retries=2)
        self.assertEqual(caught.exception.code, 'request_timeout')
        self.assertEqual(opened, [2])

    def test_invalid_size_limit_fails_before_opening_reader(self):
        clock = FakeClock()
        opened = []
        with self.assertRaises(TransportError) as caught:
            collect_with_retries(lambda **kwargs: opened.append(kwargs), clock=clock,
                                 total_timeout=5, max_bytes=0, retries=0)
        self.assertEqual(caught.exception.code, 'invalid_size_limit')
        self.assertEqual(opened, [])

    def test_opener_exception_is_sanitized(self):
        clock = FakeClock()

        def open_reader(*, timeout):
            raise RuntimeError('password, URL, and body')

        with self.assertRaises(TransportError) as caught:
            collect_with_retries(open_reader, clock=clock, total_timeout=2,
                                 max_bytes=10, retries=1)
        self.assertEqual(caught.exception.code, 'transport_failure')
        self.assertNotIn('password', repr(caught.exception))

    def test_clock_exception_during_attempt_is_sanitized(self):
        values = iter([0.0, RuntimeError('private clock details')])

        def clock():
            value = next(values)
            if isinstance(value, Exception):
                raise value
            return value

        with self.assertRaises(TransportError) as caught:
            collect_with_retries(lambda **kwargs: lambda **kw: b'', clock=clock,
                                 total_timeout=2, max_bytes=10, retries=0)
        self.assertEqual(caught.exception.code, 'clock_failure')
        self.assertNotIn('private', repr(caught.exception))

    def test_nonfinite_time_values_fail_closed(self):
        import math
        for invalid in (math.nan, math.inf, -math.inf):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TransportError) as caught:
                    collect_chunks(lambda **kw: b'', clock=lambda: 0.0,
                                   deadline=invalid, max_bytes=10)
                self.assertEqual(caught.exception.code, 'invalid_deadline')
                with self.assertRaises(TransportError) as caught:
                    collect_with_retries(lambda **kw: lambda **kw2: b'',
                                         clock=lambda: 0.0, total_timeout=invalid,
                                         max_bytes=10, retries=0)
                self.assertEqual(caught.exception.code, 'invalid_timeout')

    def test_huge_integer_time_inputs_fail_closed_without_overflow(self):
        huge = 10 ** 10000
        with self.assertRaises(TransportError) as caught:
            collect_chunks(lambda **kw: b'', clock=lambda: 0.0,
                           deadline=huge, max_bytes=10)
        self.assertEqual(caught.exception.code, 'invalid_deadline')
        with self.assertRaises(TransportError) as caught:
            collect_with_retries(lambda **kw: lambda **kw2: b'', clock=lambda: 0.0,
                                 total_timeout=huge, max_bytes=10, retries=0)
        self.assertEqual(caught.exception.code, 'invalid_timeout')
        with self.assertRaises(TransportError) as caught:
            collect_with_retries(lambda **kw: lambda **kw2: b'', clock=lambda: huge,
                                 total_timeout=3, max_bytes=10, retries=0)
        self.assertEqual(caught.exception.code, 'clock_failure')

    def test_nonfinite_or_decreasing_clock_samples_fail_closed(self):
        import math
        for samples in ([0.0, math.nan], [2.0, 1.0]):
            with self.subTest(samples=samples):
                iterator = iter(samples)
                with self.assertRaises(TransportError) as caught:
                    collect_with_retries(lambda **kwargs: lambda **kw: b'',
                                         clock=lambda: next(iterator), total_timeout=3,
                                         max_bytes=10, retries=0)
                self.assertEqual(caught.exception.code, 'clock_failure')

    def test_invalid_or_nonbyte_results_fail_closed(self):
        clock = FakeClock()
        with self.assertRaises(TransportError) as caught:
            collect_chunks(lambda *, timeout: 'not bytes', clock=clock, deadline=2, max_bytes=2)
        self.assertEqual(caught.exception.code, 'invalid_response')


if __name__ == '__main__':
    unittest.main()
