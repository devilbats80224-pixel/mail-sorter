from datetime import datetime, timedelta, timezone
import unittest

from yahoo_rate import Rate, feedback, server_throughput


class YahooRateTest(unittest.TestCase):
    def test_verified_batches_grow_size_with_a_settle_interval(self):
        now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        start = Rate()
        result = feedback(start, now, 8, 8)
        self.assertGreater(result.size, start.size)
        self.assertEqual(result.next_check - now, timedelta(seconds=30))
        self.assertEqual(server_throughput(now, now + timedelta(seconds=120), 8), 4)

    def test_partial_or_limited_verification_reduces_size_and_backs_off(self):
        now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        limited = feedback(Rate(100), now, 100, 0, limited=True, retry_after=150)
        self.assertEqual((limited.size, limited.next_check - now), (50, timedelta(seconds=150)))
        partial = feedback(limited, now, 50, 49)
        self.assertEqual((partial.size, partial.next_check - now), (25, timedelta(seconds=240)))
