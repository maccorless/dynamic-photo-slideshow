import os
import sys
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from photo_manager import PhotoManager


def make_pm(cache, interval=86400):
    pm = PhotoManager(_Cfg(interval))
    pm.photos_cache = list(cache)
    return pm


class _Cfg(dict):
    def __init__(self, interval):
        super().__init__(new_photo_check_interval=interval)

    def get(self, key, default=None):
        return dict.get(self, key, default)


def photo(uuid, date=None):
    return {"uuid": uuid, "date_taken": date}


class FakeScratch:
    def __init__(self, photos, boom=False):
        self.photos_cache = photos
        self.photos_db = object()
        self.boom = boom

    def load_photos(self):
        if self.boom:
            raise RuntimeError("library locked")
        return self.photos_cache


class DailyRefreshTests(unittest.TestCase):
    def test_appends_only_new_and_keeps_indices(self):
        pm = make_pm([photo("a"), photo("b")])
        pm._make_scratch_manager = lambda: FakeScratch([photo("c"), photo("b"), photo("a"), photo("d")])
        self.assertEqual(pm.refresh_new_photos(), 2)
        self.assertEqual([p["uuid"] for p in pm.photos_cache], ["a", "b", "c", "d"])

    def test_empty_result_is_noop(self):
        pm = make_pm([photo("a")])
        pm._make_scratch_manager = lambda: FakeScratch([])
        self.assertEqual(pm.refresh_new_photos(), 0)
        self.assertEqual(len(pm.photos_cache), 1)

    def test_failure_keeps_cache_and_retries_in_an_hour(self):
        pm = make_pm([photo("a")])
        pm._make_scratch_manager = lambda: FakeScratch([], boom=True)
        self.assertEqual(pm.refresh_new_photos(), 0)
        self.assertEqual(len(pm.photos_cache), 1)
        self.assertLess(pm._next_refresh_at - time.time(), 3601)
        self.assertFalse(pm._refresh_running)

    def test_success_schedules_next_day_and_records_check(self):
        pm = make_pm([photo("a")])
        pm._make_scratch_manager = lambda: FakeScratch([photo("a")])
        pm.refresh_new_photos()
        self.assertIsNotNone(pm.get_last_refresh_check())
        self.assertGreater(pm._next_refresh_at - time.time(), 86000)

    def test_maybe_start_noop_before_interval(self):
        pm = make_pm([photo("a")])
        pm._make_scratch_manager = MagicMock()
        pm.maybe_start_daily_refresh()
        pm._make_scratch_manager.assert_not_called()

    def test_maybe_start_runs_when_due_and_not_reentrant(self):
        pm = make_pm([photo("a")])
        pm._next_refresh_at = 0
        pm._make_scratch_manager = lambda: FakeScratch([photo("a"), photo("z")])
        pm.maybe_start_daily_refresh()
        pm._refresh_thread.join(5)
        self.assertEqual(len(pm.photos_cache), 2)
        pm._refresh_running = True
        pm._next_refresh_at = 0
        pm._refresh_thread = None
        pm.maybe_start_daily_refresh()
        self.assertIsNone(pm._refresh_thread)

    def test_newest_date_mixed_tz_and_none(self):
        aware = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
        naive = datetime(2026, 1, 1)
        pm = make_pm([photo("a", naive), photo("b", aware), photo("c", None)])
        self.assertEqual(pm.get_newest_photo_date(), aware)

    def test_newest_date_empty(self):
        self.assertIsNone(make_pm([]).get_newest_photo_date())

    def test_newest_date_updates_after_append(self):
        pm = make_pm([photo("a", datetime(2026, 1, 1, tzinfo=timezone.utc))])
        pm.get_newest_photo_date()
        new = datetime(2026, 11, 10, tzinfo=timezone.utc)
        pm._make_scratch_manager = lambda: FakeScratch([photo("b", new)])
        pm.refresh_new_photos()
        self.assertEqual(pm.get_newest_photo_date(), new)


if __name__ == "__main__":
    unittest.main()
