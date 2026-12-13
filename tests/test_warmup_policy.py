"""Unit tests for the warmup safety policy + health refresh.

Pure logic only: no database, no network, no Gmail. Run from repo root:
    python -m unittest discover -s tests -v
"""
import random
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from app import health_engine
from app import warmup_policy as policy


def sender(email="a@one.com", day=0, daily_cap=150, warmup_sent_today=0,
           sent_today=0, total_sent=0, failed=0, replies=0, health=40,
           status="warming", warmup=True):
    return SimpleNamespace(
        email=email, name="", mode="client", method="app_password",
        daily_cap=daily_cap, warmup=warmup, warmup_day=day,
        warmup_sent_today=warmup_sent_today, sent_today=sent_today,
        total_sent=total_sent, failed=failed, replies=replies,
        health=health, status=status,
        last_send_date=date.today(),
        created_at=datetime.utcnow() - timedelta(days=day),
    )


class RampTests(unittest.TestCase):
    def test_new_inbox_starts_slow(self):
        self.assertEqual(policy.ramp_target(0), 2)
        self.assertEqual(policy.ramp_target(1), 3)

    def test_ramp_is_monotonic_and_capped(self):
        targets = [policy.ramp_target(d) for d in range(60)]
        self.assertEqual(targets, sorted(targets))
        self.assertEqual(max(targets), policy.WARMUP_MAX)
        self.assertEqual(policy.ramp_target(14), 40)
        self.assertEqual(policy.ramp_target(999), 40)

    def test_negative_day_is_day_zero(self):
        self.assertEqual(policy.ramp_target(-5), policy.ramp_target(0))


class SafetyLimitTests(unittest.TestCase):
    def test_daily_cap_binds_below_ramp(self):
        s = sender(day=30, daily_cap=10)
        self.assertEqual(policy.effective_target(s), 10)

    def test_warmup_counts_against_daily_cap(self):
        s = sender(day=30, daily_cap=20, sent_today=20)
        self.assertEqual(policy.remaining_today(s), 0)

    def test_already_sent_reduces_remaining(self):
        s = sender(day=0, warmup_sent_today=2, sent_today=2)
        self.assertEqual(policy.remaining_today(s), 0)

    def test_high_bounce_pauses(self):
        s = sender(day=30, total_sent=100, failed=6)   # 6% bounce
        self.assertIsNotNone(policy.pause_reason(s))
        self.assertEqual(policy.effective_target(s), 0)
        self.assertEqual(policy.remaining_today(s), 0)

    def test_small_history_bounce_does_not_pause(self):
        s = sender(day=1, total_sent=4, failed=1)      # 25% but tiny sample
        self.assertIsNone(policy.pause_reason(s))

    def test_shaky_bounce_halves_volume(self):
        s = sender(day=14, total_sent=100, failed=3)   # 3% bounce
        self.assertEqual(policy.effective_target(s), 20)

    def test_non_sending_status_pauses(self):
        for status in ("paused", "auth_failed", "disabled"):
            s = sender(day=30, status=status)
            self.assertEqual(policy.effective_target(s), 0, status)

    def test_reset_daily_rolls_over(self):
        s = sender(sent_today=9, warmup_sent_today=4)
        s.last_send_date = date.today() - timedelta(days=1)
        self.assertTrue(policy.reset_daily(s))
        self.assertEqual((s.sent_today, s.warmup_sent_today), (0, 0))
        self.assertFalse(policy.reset_daily(s))


class PairingTests(unittest.TestCase):
    def test_pick_targets_never_same_domain_or_self(self):
        pool = ["a@one.com", "b@one.com", "c@two.com", "d@two.com",
                "e@three.com"]
        for seed in range(50):
            picked = policy.pick_targets("a@one.com", pool, 3,
                                         rng=random.Random(seed))
            self.assertTrue(all(not p.endswith("@one.com") for p in picked))
            self.assertEqual(len(picked), len(set(picked)))

    def test_pick_targets_spreads_across_domains(self):
        pool = [f"u{i}@two.com" for i in range(10)] + ["x@three.com"]
        picked = policy.pick_targets("a@one.com", pool, 2,
                                     rng=random.Random(1))
        domains = {policy.domain_of(p) for p in picked}
        self.assertEqual(domains, {"two.com", "three.com"})

    def test_plan_pairs_cross_domain_no_repeat_pairs(self):
        senders = [sender("a@one.com", day=30), sender("b@one.com", day=30),
                   sender("c@two.com", day=30), sender("d@three.com", day=30)]
        pairs = policy.plan_pairs(senders, 20, rng=random.Random(7))
        self.assertTrue(pairs)
        seen = set()
        for frm, to in pairs:
            self.assertNotEqual(policy.domain_of(frm.email),
                                policy.domain_of(to.email))
            self.assertNotIn((frm.email, to.email), seen)
            seen.add((frm.email, to.email))

    def test_plan_pairs_same_domain_pool_is_empty(self):
        senders = [sender("a@one.com", day=30), sender("b@one.com", day=30)]
        self.assertEqual(policy.plan_pairs(senders, 10), [])

    def test_plan_pairs_respects_new_sender_ramp(self):
        senders = [sender("new@one.com", day=0),
                   sender("old@two.com", day=30),
                   sender("old2@three.com", day=30)]
        pairs = policy.plan_pairs(senders, 50, rng=random.Random(3))
        from_new = [p for p in pairs if p[0].email == "new@one.com"]
        self.assertLessEqual(len(from_new), 2)   # day-0 ramp target

    def test_plan_pairs_skips_bounce_paused_sender(self):
        senders = [sender("bad@one.com", day=30, total_sent=100, failed=10),
                   sender("c@two.com", day=30), sender("d@three.com", day=30)]
        pairs = policy.plan_pairs(senders, 20, rng=random.Random(5))
        self.assertTrue(all(f.email != "bad@one.com" for f, _ in pairs))

    def test_dedupe_same_inbox_two_modes(self):
        a = sender("same@one.com", warmup_sent_today=1)
        b = sender("SAME@one.com", warmup_sent_today=3)
        deduped = policy.dedupe_senders([a, b])
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].warmup_sent_today, 3)  # conservative row


class HealthTests(unittest.TestCase):
    def test_health_is_multi_signal_not_per_send(self):
        good = sender(day=30, total_sent=200, failed=0, replies=10)
        bad = sender(day=30, total_sent=200, failed=40, replies=0)
        self.assertGreater(health_engine.compute_health(good)["score"],
                           health_engine.compute_health(bad)["score"] + 20)

    def test_refresh_marks_mature_healthy_sender_warmed(self):
        s = sender(day=30, total_sent=200, failed=0, replies=10)
        health_engine.refresh_sender_health(s)
        self.assertEqual(s.status, "warmed")
        self.assertGreaterEqual(s.health, 70)

    def test_refresh_never_unpauses(self):
        s = sender(day=30, total_sent=200, failed=0, replies=10,
                   status="paused")
        health_engine.refresh_sender_health(s)
        self.assertEqual(s.status, "paused")

    def test_new_sender_not_warmed(self):
        s = sender(day=1, total_sent=2)
        health_engine.refresh_sender_health(s)
        self.assertNotEqual(s.status, "warmed")


if __name__ == "__main__":
    unittest.main()
