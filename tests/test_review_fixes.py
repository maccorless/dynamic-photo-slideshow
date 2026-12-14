"""Regression tests for the high/medium issues from the full-solution code review."""
import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from slide_timer_manager import SlideTimerManager
from photo_manager import PhotoManager


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


def make_controller():
    c = MagicMock()
    c.config = _Cfg(show_countdown_timer=False)
    c.current_slide = {"type": "landscape"}
    return c


class TimerManagerTests(unittest.TestCase):
    def test_resume_with_zero_remaining_advances_photo(self):
        """H2: a photo whose time ran out while paused must advance on resume."""
        c = make_controller()
        m = SlideTimerManager(c)
        m.resume_timing(0.0, "landscape")
        c._schedule_advancement_on_main_thread.assert_called_once()

    def test_pause_before_start_returns_none_not_zero(self):
        """H2: pausing a never-started manager must not look like an expired timer."""
        m = SlideTimerManager(make_controller())
        self.assertIsNone(m.pause_timing())

    def test_double_pause_keeps_remaining_time(self):
        """H2: a second pause must not overwrite the first with 0."""
        m = SlideTimerManager(make_controller())
        m.start_slide_timing(30, "landscape")
        first = m.pause_timing()
        second = m.pause_timing()
        self.assertGreater(first, 29)
        self.assertEqual(first, second)
        m.cancel_all_timers()

    def test_pause_then_resume_advances_after_remaining(self):
        c = make_controller()
        m = SlideTimerManager(c)
        m.start_slide_timing(30, "landscape")
        remaining = m.pause_timing()
        m.resume_timing(0.15, "landscape")
        time.sleep(0.4)
        c._schedule_advancement_on_main_thread.assert_called_once()
        self.assertGreater(remaining, 0)
        m.cancel_all_timers()

    def test_stale_timer_callback_is_ignored(self):
        """M8: a timer superseded by pause/resume must not fire its old callback."""
        c = make_controller()
        m = SlideTimerManager(c)
        m.start_slide_timing(0.2, "landscape")
        old_timer = m.advancement_timer
        m.pause_timing()
        m.resume_timing(30, "landscape")          # same manager is active again
        old_timer.function()                       # the stale callback fires late
        c._schedule_advancement_on_main_thread.assert_not_called()
        m.cancel_all_timers()


class _Photo(dict):
    pass


def make_pm(cache):
    pm = PhotoManager(_Cfg(new_photo_check_interval=86400))
    pm.photos_cache = list(cache)
    return pm


def ph(uuid, path="/x", **kw):
    d = {"uuid": uuid, "path": path, "needs_export": False}
    d.update(kw)
    return d


class MergeTests(unittest.TestCase):
    def setUp(self):
        self._exists = patch("photo_manager.os.path.exists", return_value=True)
        self._exists.start()

    def tearDown(self):
        self._exists.stop()

    def test_merge_keeps_indices_and_appends(self):
        """H3: existing photos keep their index; new ones are appended."""
        pm = make_pm([ph("a"), ph("b"), ph("c")])
        added = pm._merge_fresh([ph("c"), ph("z"), ph("a"), ph("b")])  # shuffled fresh list
        self.assertEqual(added, 1)
        self.assertEqual([p["uuid"] for p in pm.photos_cache], ["a", "b", "c", "z"])

    def test_merge_is_copy_on_write(self):
        """M9: readers holding the old list never see it mutate."""
        original = [ph("a"), ph("b")]
        pm = make_pm(original)
        held = pm.photos_cache
        pm._merge_fresh([ph("a"), ph("b"), ph("c")])
        self.assertEqual(len(held), 2)
        self.assertEqual(len(pm.photos_cache), 3)

    def test_merge_upgrades_unavailable_in_place(self):
        pm = make_pm([ph("a", path=None, needs_export=True), ph("b")])
        pm._merge_fresh([ph("a", path="/real/a.jpg"), ph("b")])
        self.assertEqual(pm.photos_cache[0]["path"], "/real/a.jpg")
        self.assertEqual(len(pm.photos_cache), 2)

    def test_merge_nothing_new_returns_zero(self):
        pm = make_pm([ph("a")])
        self.assertEqual(pm._merge_fresh([ph("a")]), 0)

    def test_check_and_load_first_call_does_not_requery(self):
        """Startup load is fresh; first check only starts the interval clock."""
        pm = make_pm([ph("a")])
        pm._make_scratch_manager = MagicMock()
        self.assertFalse(pm.check_and_load_new_photos())
        pm._make_scratch_manager.assert_not_called()
        self.assertIsNotNone(pm.last_cache_check)

    def test_check_and_load_appends_without_reshuffle(self):
        pm = make_pm([ph("a"), ph("b")])
        pm.last_cache_check = None
        pm.check_and_load_new_photos()             # primes the clock
        scratch = MagicMock()
        scratch.photos_cache = [ph("b"), ph("n"), ph("a")]
        scratch.load_photos.return_value = scratch.photos_cache
        pm._make_scratch_manager = MagicMock(return_value=scratch)
        pm.cache_manager.should_check_cache = MagicMock(return_value=True)
        pm.cache_manager.check_for_new_photos = MagicMock(return_value=None)
        self.assertTrue(pm.check_and_load_new_photos())
        self.assertEqual([p["uuid"] for p in pm.photos_cache], ["a", "b", "n"])

    def test_getters_tolerate_none_cache(self):
        """H4"""
        pm = make_pm([])
        pm.photos_cache = None
        self.assertEqual(pm.get_photo_count(), 0)
        self.assertIsNone(pm.get_photo_by_index(0))
        self.assertEqual(pm.get_cached_photos(), [])


if __name__ == "__main__":
    unittest.main()
