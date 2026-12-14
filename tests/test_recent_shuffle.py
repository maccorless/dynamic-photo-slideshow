"""Recent-photo shuffle weighting: recent photos get extra copies in the shuffle bag."""
import os
import random
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from path_config import PathConfig
from photo_manager import PhotoManager

NOW = datetime(2026, 6, 15, 12, 0, 0)
OLD = NOW - timedelta(days=400)
RECENT = NOW - timedelta(days=5)


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


def photo(i, date=None, media="image"):
    return {"uuid": f"u{i}", "filename": f"p{i}.jpg", "path": f"/x/p{i}.jpg", "media_type": media,
            "orientation": "landscape", "date_taken": date, "needs_export": False}


def make_pm(photos, **cfg):
    paths = PathConfig.create_for_testing(Path(tempfile.mkdtemp()))
    pm = PhotoManager(_Cfg(**cfg), paths)
    pm.photos_cache = photos
    pm._now = lambda: NOW
    return pm


def mixed(n_old=100, n_recent=20):
    return ([photo(i, OLD) for i in range(n_old)]
            + [photo(n_old + i, RECENT) for i in range(n_recent)])


class RecentShuffleTests(unittest.TestCase):
    def setUp(self):
        random.seed(12345)

    def draw_cycle(self, pm, cache):
        return [pm.get_random_photo_index() for _ in range(self.cycle_len(pm, cache))]

    @staticmethod
    def cycle_len(pm, cache):
        return len(pm._bag) if pm._bag else len(cache)

    def test_recent_photos_about_3x_as_often(self):
        cache = mixed()
        pm = make_pm(cache)
        counts = Counter()
        for _ in range(20):
            pm._refresh_bag(cache)
            for _ in range(len(pm._bag) or 1):
                counts[pm.get_random_photo_index()] += 1
        recent = sum(counts[i] for i in range(100, 120)) / 20
        old = sum(counts[i] for i in range(100)) / 100
        self.assertTrue(2.7 <= recent / old <= 3.3, recent / old)

    def test_partial_cycle_keeps_weighting(self):
        cache = mixed()
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        self.assertEqual(len(pm._bag), 100 + 20 * 3)
        drawn = [pm.get_random_photo_index() for _ in range(80)]
        self.assertEqual(len(pm._bag), 160 - 80)
        # still no old photo twice in a partial cycle
        olds = [i for i in drawn if i < 100]
        self.assertEqual(len(olds), len(set(olds)))

    def test_mid_cycle_append_adds_weighted_copies(self):
        cache = mixed()
        pm = make_pm(cache)
        for _ in range(50):
            pm.get_random_photo_index()
        before = len(pm._bag)
        cache.extend([photo(200 + i, RECENT) for i in range(10)] + [photo(300 + i, OLD) for i in range(10)])
        pm._refresh_bag(cache)
        self.assertEqual(len(pm._bag), before + 10 * 3 + 10)
        c = Counter(pm._bag)
        self.assertTrue(all(c[120 + i] == 3 for i in range(10)))
        self.assertTrue(all(c[130 + i] == 1 for i in range(10)))

    def test_second_cycle_refill_is_weighted(self):
        cache = mixed(10, 5)
        pm = make_pm(cache)
        full = 10 + 5 * 3
        for _ in range(full):
            pm.get_random_photo_index()
        self.assertEqual(pm._bag, [])
        pm.get_random_photo_index()          # triggers the inline refill
        self.assertEqual(len(pm._bag), full - 1)

    def test_old_photos_still_show_once_per_cycle(self):
        cache = mixed(30, 5)
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        drawn = [pm.get_random_photo_index() for _ in range(len(pm._bag))]
        c = Counter(drawn)
        self.assertTrue(all(c[i] == 1 for i in range(30)))
        self.assertTrue(all(c[i] == 3 for i in range(30, 35)))

    def test_weight_one_equals_plain_shuffle(self):
        cache = mixed(10, 5)
        pm = make_pm(cache, RECENT_SHUFFLE_WEIGHT=1)
        self.assertEqual(len(pm._build_bag(cache)), 15)

    def test_disabled_setting_plain_shuffle(self):
        cache = mixed(10, 5)
        pm = make_pm(cache, RECENT_SHUFFLE_ENABLED=False)
        self.assertEqual(sorted(pm._build_bag(cache)), list(range(15)))

    def test_no_immediate_repeat(self):
        cache = mixed(6, 3)
        pm = make_pm(cache)
        picks = [pm.get_random_photo_index() for _ in range(5000)]
        self.assertTrue(all(a != b for a, b in zip(picks, picks[1:])))

    def test_single_photo_may_repeat(self):
        cache = [photo(0, RECENT)]
        pm = make_pm(cache)
        self.assertEqual([pm.get_random_photo_index() for _ in range(5)], [0] * 5)

    def test_only_one_eligible_candidate_may_repeat(self):
        cache = mixed(3, 1)
        pm = make_pm(cache)
        pm.blocklist.add("u0"); pm.blocklist.add("u1"); pm.blocklist.add("u2")
        picks = [pm.get_random_photo_index() for _ in range(10)]
        self.assertEqual(set(picks), {3})

    def test_tz_aware_naive_none_and_future_dates(self):
        aware_recent = datetime.now(timezone.utc) - timedelta(days=2)
        now = datetime.now()
        dates = {
            "aware_recent": aware_recent, "naive_recent": now - timedelta(days=1),
            "none": None, "future": datetime(2099, 1, 1), "old": OLD,
            "string": "2026-06-10", "min": datetime.min, "aware_min": datetime.min.replace(tzinfo=timezone.utc),
            "aware_max": datetime.max.replace(tzinfo=timezone.utc),
            "tomorrow": now + timedelta(hours=20),
        }
        pm = make_pm([])
        got = {k: pm._is_recent({"date_taken": v}, now) for k, v in dates.items()}
        self.assertEqual({k for k, v in got.items() if v}, {"aware_recent", "naive_recent", "tomorrow"})
        self.assertFalse(pm._is_recent(None, now))
        self.assertFalse(pm._is_recent({}, now))
        self.assertTrue(pm._is_recent({"date_taken": NOW + timedelta(hours=20)}, NOW))
        self.assertFalse(pm._is_recent({"date_taken": NOW + timedelta(days=2)}, NOW))
        self.assertFalse(pm._is_recent({"date_taken": NOW - timedelta(days=31)}, NOW))

    def test_video_dates_count_too(self):
        cache = [photo(0, OLD), photo(1, RECENT, media="video")]
        pm = make_pm(cache)
        self.assertEqual(sorted(pm._build_bag(cache)), [0, 1, 1, 1])

    def test_excluded_recent_photo_skipped(self):
        cache = mixed(5, 2)
        pm = make_pm(cache)
        pm.blocklist.add("u5")
        picks = [pm.get_random_photo_index() for _ in range(200)]
        self.assertNotIn(5, picks)
        self.assertIn(6, picks)

    def test_partner_consumes_one_copy(self):
        cache = mixed(5, 2)
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        n = len(pm._bag)
        pm._consume_from_bag(5)
        self.assertEqual(len(pm._bag), n - 1)
        self.assertEqual(pm._bag.count(5), 2)
        pm._consume_from_bag(0)
        self.assertEqual(pm._bag.count(0), 0)

    def test_on_this_day_consumes_one_copy(self):
        d = datetime(2020, NOW.month, NOW.day)
        cache = [photo(0, d), photo(1, OLD), photo(2, RECENT)]
        pm = make_pm(cache, ON_THIS_DAY_MODE="only")
        pm._refresh_bag(cache)
        n = len(pm._bag)
        self.assertEqual(pm.get_on_this_day_index(today=NOW), 0)
        self.assertEqual(len(pm._bag), n - 1)

    def test_partner_pick_with_weighted_bag(self):
        cache = [dict(photo(i, RECENT), orientation="portrait") for i in range(4)]
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        idx = pm.get_random_portrait_image_index()
        self.assertEqual(len(pm._bag), 12 - 1)
        self.assertEqual(pm._bag.count(idx), 2)

    def test_reinstate_with_duplicates(self):
        cache = mixed(4, 2)
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        with patch.object(pm.photo_health, "due_for_retry", return_value={"u0"}), \
             patch.object(pm.photo_health, "quarantined_at", return_value=1.0):
            pm._bag = [i for i in pm._bag if i != 0]   # u0 was drawn/quarantined
            n = len(pm._bag)
            self.assertEqual(pm.reinstate_due(min_interval=0), 1)
            self.assertEqual(len(pm._bag), n + 1)
            self.assertEqual(pm._bag.count(0), 1)
            self.assertEqual(pm._bag.count(4), 3)      # duplicates untouched
        pm._refresh_bag(cache)                          # no spurious rebuild
        self.assertEqual(pm._bag.count(4), 3)

    def test_apply_staged_rebuilds_weighted(self):
        cache = mixed(4, 2)
        pm = make_pm(cache)
        pm._refresh_bag(cache)
        pm._staged_cache = mixed(6, 1)
        pm.apply_staged()
        pm._refresh_bag(pm.photos_cache)
        self.assertEqual(len(pm._bag), 6 + 3)


class RecentConfigTests(unittest.TestCase):
    def test_validators_and_defaults(self):
        from config import SlideshowConfig as ConfigManager
        cm = ConfigManager(PathConfig.create_for_testing(Path(tempfile.mkdtemp())))
        v = cm._validate_config_value
        self.assertEqual((cm.get("RECENT_SHUFFLE_ENABLED"), cm.get("RECENT_SHUFFLE_DAYS"),
                          cm.get("RECENT_SHUFFLE_WEIGHT")), (True, 30, 3))
        for k, ok, bad in (("RECENT_SHUFFLE_DAYS", (1, 365), (0, 366, -1, 1.5, True, "3")),
                           ("RECENT_SHUFFLE_WEIGHT", (1, 10), (0, 11, -1, 2.5, False, "3"))):
            for g in ok:
                self.assertTrue(v(k, g), (k, g))
            for b in bad:
                self.assertFalse(v(k, b), (k, b))
        self.assertTrue(v("RECENT_SHUFFLE_ENABLED", False))
        self.assertFalse(v("RECENT_SHUFFLE_ENABLED", 1))


if __name__ == "__main__":
    unittest.main()
