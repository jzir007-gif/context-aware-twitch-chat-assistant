import unittest

from bot_guardrails import (
    MessageGuard,
    content_rejection_reason,
    message_similarity,
)


class SimilarityTests(unittest.TestCase):
    def test_exact_duplicate(self):
        self.assertEqual(message_similarity("that play was wild", "that play was wild"), 1.0)

    def test_near_duplicate(self):
        self.assertGreaterEqual(
            message_similarity("bro got outplayed by the tutorial", "bro got outplayed by that tutorial"),
            0.78,
        )

    def test_distinct_messages(self):
        self.assertLess(
            message_similarity("the tutorial wants a rematch", "chat just switched teams"),
            0.78,
        )


class ContentTests(unittest.TestCase):
    def test_playful_gameplay_roast_allowed(self):
        self.assertIsNone(content_rejection_reason("the tutorial boss wants a rematch"))

    def test_body_attack_blocked(self):
        self.assertEqual(content_rejection_reason("another fat joke goes here"), "personal_or_unsafe_attack")

    def test_threat_blocked(self):
        self.assertEqual(content_rejection_reason("you should kill yourself now"), "personal_or_unsafe_attack")

    def test_harmless_die_idiom_allowed(self):
        self.assertIsNone(content_rejection_reason("overnight wheel is where sleep schedules go to die"))


class PacingTests(unittest.TestCase):
    def test_minimum_interval(self):
        guard = MessageGuard(min_interval_seconds=75)
        guard.register_confirmed_send("first normal message", now=100.0)
        self.assertEqual(guard.pacing_rejection_reason(now=174.0), "minimum_interval")
        self.assertIsNone(guard.pacing_rejection_reason(now=175.0))

    def test_ten_minute_cap(self):
        guard = MessageGuard(min_interval_seconds=0, max_per_ten_minutes=2)
        guard.register_confirmed_send("first normal message", now=100.0)
        guard.register_confirmed_send("second different message", now=200.0)
        self.assertEqual(guard.pacing_rejection_reason(now=300.0), "ten_minute_cap")

    def test_hourly_cap(self):
        guard = MessageGuard(min_interval_seconds=0, max_per_ten_minutes=99, max_per_hour=2)
        guard.register_confirmed_send("first normal message", now=100.0)
        guard.register_confirmed_send("second different message", now=1000.0)
        self.assertEqual(guard.pacing_rejection_reason(now=2000.0), "hourly_cap")

    def test_near_duplicate_rejected(self):
        guard = MessageGuard(min_interval_seconds=0)
        guard.register_confirmed_send("bro got outplayed by the tutorial", now=100.0)
        self.assertEqual(
            guard.message_rejection_reason("bro got outplayed by that tutorial"),
            "near_duplicate",
        )

    def test_six_hour_simulation_respects_rolling_caps(self):
        guard = MessageGuard(
            min_interval_seconds=75,
            max_per_ten_minutes=5,
            max_per_hour=24,
        )
        sends = []
        for now in range(0, 6 * 3600, 15):
            if guard.pacing_rejection_reason(now=now) is None:
                message = f"unique gameplay moment number {now}"
                guard.register_confirmed_send(message, now=now)
                sends.append(now)

        for sent in sends:
            self.assertLessEqual(sum(0 <= other - sent < 600 for other in sends), 5)
            self.assertLessEqual(sum(0 <= other - sent < 3600 for other in sends), 24)
        self.assertLessEqual(len(sends), 6 * 24)

    def test_active_hour_targets_at_least_45_with_inference_latency(self):
        guard = MessageGuard(
            min_interval_seconds=60,
            max_per_ten_minutes=8,
            max_per_hour=48,
        )
        sends = []
        now = 0.0
        next_send = 0.0
        while now < 3600:
            if now >= next_send and guard.pacing_rejection_reason(now=now) is None:
                now += 9.0  # measured median subscription inference is about nine seconds
                guard.register_confirmed_send(f"unique active moment {len(sends)}", now=now)
                sends.append(now)
                next_send = now + 65.0
            now += 10.0  # audio/transcript polling cadence
        self.assertGreaterEqual(len(sends), 45)
        self.assertLessEqual(len(sends), 48)


if __name__ == "__main__":
    unittest.main()
