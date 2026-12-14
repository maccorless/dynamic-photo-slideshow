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
        self.raw = []

    def _get_filtered_photos_including_missing(self):
        return self.raw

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

    def test_newest_date_ignores_icloud_only_items(self):
        local = datetime(2026, 5, 1, tzinfo=timezone.utc)
        newer = datetime(2026, 11, 1, tzinfo=timezone.utc)
        pm = make_pm([{"uuid": "a", "date_taken": local, "path": __file__},
                      {"uuid": "b", "date_taken": newer, "needs_export": True, "path": ""},
                      {"uuid": "c", "date_taken": newer, "path": "/nonexistent/x.mov"}])
        self.assertEqual(pm.get_newest_photo_date(), local)

    def test_newest_date_empty(self):
        self.assertIsNone(make_pm([]).get_newest_photo_date())

    def test_newest_date_updates_after_append(self):
        pm = make_pm([photo("a", datetime(2026, 1, 1, tzinfo=timezone.utc))])
        pm.get_newest_photo_date()
        new = datetime(2026, 11, 10, tzinfo=timezone.utc)
        pm._make_scratch_manager = lambda: FakeScratch([photo("b", new)])
        pm.refresh_new_photos()
        self.assertEqual(pm.get_newest_photo_date(), new)


class FakeInfo:
    def __init__(self, uuid, ok=True, boom=False):
        self.uuid, self.path, self.ismissing, self.hidden = uuid, None, True, False
        self.iscloudasset, self.shared = True, False
        self.ok, self.boom, self.calls = ok, boom, []

    pass


class DownloadMissingTests(unittest.TestCase):
    def test_downloads_missing_with_photokit_then_requeries(self):
        pm = make_pm([photo("a")])
        info = FakeInfo("v1")
        pm._export_with_download = lambda p, d: info.calls.append(p.uuid) or True
        first = FakeScratch([photo("a")]); first.raw = [info]
        second = FakeScratch([photo("a"), photo("v1")])
        scratches = iter([first, second])
        pm._make_scratch_manager = lambda: next(scratches)
        self.assertEqual(pm.refresh_new_photos(), 1)
        self.assertEqual(info.calls, ["v1"])
        self.assertIn("v1", [p["uuid"] for p in pm.photos_cache])

    def test_unavailable_entry_replaced_in_place(self):
        pm = make_pm([{"uuid": "a", "needs_export": True, "path": ""}, photo("b")])
        info = FakeInfo("a")
        pm._export_with_download = lambda p, d: True
        first = FakeScratch([]); first.raw = [info]
        good = {"uuid": "a", "path": __file__}
        second = FakeScratch([good])
        scratches = iter([first, second])
        pm._make_scratch_manager = lambda: next(scratches)
        pm.refresh_new_photos()
        self.assertIs(pm.photos_cache[0], good)
        self.assertEqual(pm.photos_cache[1]["uuid"], "b")

    def test_download_failure_does_not_break_refresh(self):
        pm = make_pm([photo("a")])
        def boom(p, d):
            raise RuntimeError("photokit denied")
        pm._export_with_download = boom
        first = FakeScratch([photo("a"), photo("n")]); first.raw = [FakeInfo("x", boom=True)]
        pm._make_scratch_manager = lambda: first
        self.assertEqual(pm.refresh_new_photos(), 1)

    def test_shared_and_non_cloud_items_are_not_attempted(self):
        pm = make_pm([photo("a")])
        shared, local_only, ok = FakeInfo("s"), FakeInfo("l"), FakeInfo("g")
        shared.shared = True
        local_only.iscloudasset = False
        tried = []
        pm._export_with_download = lambda p, d: tried.append(p.uuid) or True
        first = FakeScratch([photo("a")]); first.raw = [shared, local_only, ok]
        second = FakeScratch([photo("a")])
        scratches = iter([first, second])
        pm._make_scratch_manager = lambda: next(scratches)
        pm.refresh_new_photos()
        self.assertEqual(tried, ["g"])

    def test_gives_up_after_five_consecutive_failures(self):
        pm = make_pm([photo("a")])
        tried = []
        pm._export_with_download = lambda p, d: tried.append(p.uuid) and False
        first = FakeScratch([photo("a")]); first.raw = [FakeInfo(f"u{i}") for i in range(20)]
        pm._make_scratch_manager = lambda: first
        pm.refresh_new_photos()
        self.assertEqual(len(tried), 5)

    def test_nothing_missing_skips_second_query(self):
        pm = make_pm([photo("a")])
        calls = []
        def make():
            calls.append(1); return FakeScratch([photo("a")])
        pm._make_scratch_manager = make
        pm.refresh_new_photos()
        self.assertEqual(len(calls), 1)


class UnanalyzedRecentTests(unittest.TestCase):
    def _p(self, uuid, days_ago, faces=(), persons=()):
        from types import SimpleNamespace
        return SimpleNamespace(uuid=uuid, face_info=list(faces), persons=list(persons),
                               date=datetime.now(timezone.utc) - timedelta(days=days_ago))

    def test_admits_recent_unanalyzed_only(self):
        pm = make_pm([])
        pm.config["include_unanalyzed_recent_days"] = 60
        photos = [self._p("new", 5), self._p("old", 400), self._p("analyzed", 5, faces=[1]),
                  self._p("named", 5, persons=["Alice"])]
        self.assertEqual(pm._unanalyzed_recent_uuids(photos), {"new"})

    def test_zero_disables(self):
        pm = make_pm([])
        pm.config["include_unanalyzed_recent_days"] = 0
        self.assertEqual(pm._unanalyzed_recent_uuids([self._p("new", 1)]), set())

    def test_naive_dates_and_bad_objects_do_not_raise(self):
        pm = make_pm([])
        pm.config["include_unanalyzed_recent_days"] = 60
        from types import SimpleNamespace
        naive = SimpleNamespace(uuid="n", face_info=[], persons=[], date=datetime.utcnow())
        self.assertEqual(pm._unanalyzed_recent_uuids([naive, object()]), {"n"})


if __name__ == "__main__":
    unittest.main()
