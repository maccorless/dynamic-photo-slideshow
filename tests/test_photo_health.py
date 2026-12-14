import tempfile
import unittest
from pathlib import Path
from unittest import mock

from photo_health import PhotoHealth, STATUS_OK, STATUS_QUARANTINED, STATUS_LOCKED
from played_log import PlayedLog

HOUR = 3600.0
DAY = 86400.0


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.h = PhotoHealth(None, clock=self.clock)

    def fail(self, uuid="a", reason="load_failed", gap=7 * HOUR):
        self.clock.adv(gap)
        return self.h.note_failure(uuid, uuid + ".jpg", reason, "boom")

    def good(self):
        self.h.note_success("good", "good.jpg")

    def quarantine(self, uuid="a"):
        self.good()
        for _ in range(3):
            self.fail(uuid)
            self.good()  # keep outage counter reset
        return self.h.is_excluded(uuid)


class TestRules(HealthBase):
    def test_three_failures_quarantine(self):
        self.good()
        self.assertEqual(self.fail(), STATUS_OK)
        self.assertEqual(self.fail(), STATUS_OK)
        self.assertEqual(self.fail(), STATUS_QUARANTINED)
        self.assertTrue(self.h.is_excluded("a"))

    def test_outage_across_photos_never_quarantines(self):
        self.good()
        for i in range(50):
            self.fail("p%d" % i)
        for i in range(50):
            self.assertFalse(self.h.is_excluded("p%d" % i))
        self.assertEqual(self.h.counts(), {"quarantined": 0, "locked": 0})

    def test_outage_attempts_boundary(self):
        # three prior failed attempts (other photos) -> next failure is not a strike
        self.good()
        for i in range(3):
            self.fail("o%d" % i)
        self.fail("a")
        self.assertEqual(self.h._states["a"]["fail_streak"], 0)
        self.good()
        self.fail("a")
        self.assertEqual(self.h._states["a"]["fail_streak"], 1)

    def test_success_resets_outage_counter(self):
        for i in range(10):
            self.fail("o%d" % i)
        self.good()
        self.fail("a")
        self.assertEqual(self.h._states["a"]["fail_streak"], 1)

    def test_failure_after_long_pause_counts(self):
        self.good()
        self.fail("a", gap=30 * DAY)
        self.assertEqual(self.h._states["a"]["fail_streak"], 1)

    def test_cooldown_five_minutes(self):
        self.good()
        for _ in range(3):
            self.fail("a", gap=60)
        self.assertEqual(self.h._states["a"]["fail_streak"], 1)
        self.good()
        self.fail("a", gap=301)
        self.assertEqual(self.h._states["a"]["fail_streak"], 2)

    def test_non_strike_reasons(self):
        self.good()
        for reason in ("memory", "shutdown", "transient", "test", "display_error"):
            self.fail("a", reason=reason)
        self.assertEqual(self.h._states.get("a", {}).get("fail_streak", 0), 0)
        # and they do not advance the outage counter
        self.assertEqual(self.h._consec_failed, 0)
        self.fail("a")
        self.assertEqual(self.h._states["a"]["fail_streak"], 1)

    def test_retry_after_seven_days(self):
        self.quarantine()
        self.clock.adv(6.9 * DAY)
        self.assertTrue(self.h.is_excluded("a"))
        self.assertEqual(self.h.due_for_retry(), [])
        self.clock.adv(0.2 * DAY)
        self.assertFalse(self.h.is_excluded("a"))
        self.assertEqual(self.h.due_for_retry(), ["a"])
        self.assertEqual(self.h._states["a"]["status"], STATUS_QUARANTINED)

    def test_probation_three_failures_locks(self):
        self.quarantine()
        self.clock.adv(7.1 * DAY)
        self.good()
        for _ in range(2):
            self.assertEqual(self.fail(), STATUS_QUARANTINED)
            self.good()
        self.assertEqual(self.fail(), STATUS_LOCKED)
        self.clock.adv(365 * DAY)
        self.assertTrue(self.h.is_excluded("a"))
        self.assertEqual(self.h.due_for_retry(), [])

    def test_probation_success_clears(self):
        self.quarantine()
        self.clock.adv(7.1 * DAY)
        self.h.note_success("a", "a.jpg")
        self.assertEqual(self.h._states["a"]["status"], STATUS_OK)
        self.assertEqual(self.h._states["a"]["episodes"], 0)
        self.assertEqual(self.h.due_for_retry(), [])
        self.good()
        for _ in range(3):
            self.fail()
            self.good()
        self.assertEqual(self.h._states["a"]["status"], STATUS_QUARANTINED)

    def test_unlock(self):
        self.quarantine()
        self.assertTrue(self.h.unlock("a"))
        self.assertFalse(self.h.is_excluded("a"))
        self.assertEqual(self.h._states["a"]["episodes"], 0)
        self.assertFalse(self.h.unlock("a"))
        self.quarantine("b")
        self.clock.adv(8 * DAY)
        self.good()
        for _ in range(3):
            self.fail("b")
            self.good()
        self.assertEqual(self.h._states["b"]["status"], STATUS_LOCKED)
        self.assertTrue(self.h.unlock("b"))
        self.assertFalse(self.h.is_excluded("b"))

    def test_none_uuid_ignored(self):
        for u in (None, ""):
            self.h.note_success(u, "x")
            self.assertEqual(self.h.note_failure(u, "x", "load_failed"), STATUS_OK)
            self.assertFalse(self.h.is_excluded(u))
        self.assertEqual(self.h._states, {})

    def test_success_counts_shown(self):
        self.good()
        self.good()
        st = self.h._states["good"]
        self.assertEqual(st["show_count"], 2)
        self.assertEqual(st["last_shown"], self.clock.t)

    def test_problems(self):
        self.quarantine("c")
        self.clock.adv(8 * DAY)
        self.good()
        for _ in range(3):
            self.fail("c")
            self.good()
        self.quarantine("a")
        self.good()
        self.fail("b")
        p = self.h.problems()
        self.assertEqual(set(p), {"quarantined", "failing", "locked"})
        self.assertEqual([e["uuid"] for e in p["quarantined"]], ["a"])
        e = p["quarantined"][0]
        self.assertEqual(set(e), {"uuid", "filename", "reason", "error", "since", "retry_at"})
        self.assertEqual(e["retry_at"], e["since"] + 7 * DAY)
        self.assertEqual(e["error"], "boom")
        self.assertEqual([e["uuid"] for e in p["locked"]], ["c"])
        self.assertIsNone(p["locked"][0]["retry_at"])
        self.assertEqual([e["uuid"] for e in p["failing"]], ["b"])
        self.assertEqual(self.h.counts(), {"quarantined": 1, "locked": 1})

    def test_log_errors_never_propagate(self):
        log = mock.Mock()
        log.load_states.return_value = {}
        log.save_state.side_effect = RuntimeError("x")
        h = PhotoHealth(log, clock=self.clock)
        h.note_success("a", "a.jpg")
        h.note_failure("a", "a.jpg", "load_failed")
        bad = mock.Mock()
        bad.load_states.side_effect = RuntimeError("x")
        PhotoHealth(bad, clock=self.clock)


class TestPersistence(unittest.TestCase):
    def test_state_persists_across_instances(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "played.db"
            log = PlayedLog(path, clock=clock)
            h = PhotoHealth(log, clock=clock)
            h.note_success("g", "g.jpg")
            for _ in range(3):
                clock.adv(7 * HOUR)
                h.note_failure("a", "a.jpg", "load_failed", "boom")
                h.note_success("g", "g.jpg")
            self.assertTrue(h.is_excluded("a"))
            self.assertTrue(log.flush(5))
            log.close()
            log2 = PlayedLog(path, clock=clock)
            try:
                h2 = PhotoHealth(log2, clock=clock)
                self.assertTrue(h2.is_excluded("a"))
                self.assertEqual(h2.counts()["quarantined"], 1)
            finally:
                log2.close()


if __name__ == "__main__":
    unittest.main()
