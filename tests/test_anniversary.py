"""Exact-anniversary highlight: date rule, shuffle boost (incl. day rollover), drawing."""
import os
import random
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pygame

from anniversary import is_anniversary
from path_config import PathConfig
from photo_manager import PhotoManager
from pygame_display_manager import PygameDisplayManager

TODAY = datetime(2026, 12, 14, 9, 0)


def photo(i, date):
    return {"uuid": f"u{i}", "filename": f"p{i}.jpg", "path": f"/x/p{i}.jpg", "media_type": "image",
            "orientation": "landscape", "date_taken": date, "needs_export": False}


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


class AnniversaryRuleTests(unittest.TestCase):
    def test_same_month_day_earlier_year(self):
        self.assertTrue(is_anniversary(photo(1, datetime(2021, 12, 14, 23, 59)), TODAY))
        self.assertTrue(is_anniversary(photo(1, datetime(1999, 12, 14)), TODAY))

    def test_not_other_days_not_this_year_not_future(self):
        for d in (datetime(2021, 12, 13), datetime(2021, 12, 15), datetime(2021, 11, 14),
                  datetime(2026, 12, 14), datetime(2027, 12, 14)):
            self.assertFalse(is_anniversary(photo(1, d), TODAY), d)

    def test_leap_day_counts_on_feb_28_in_a_non_leap_year(self):
        leap = photo(1, datetime(2020, 2, 29))
        self.assertTrue(is_anniversary(leap, datetime(2027, 2, 28)))
        self.assertFalse(is_anniversary(leap, datetime(2028, 2, 28)))   # 2028 is a leap year
        self.assertTrue(is_anniversary(leap, datetime(2028, 2, 29)))

    def test_junk_input_is_false(self):
        for p in (None, {}, {"date_taken": None}, {"date_taken": "2021-12-14"}, "x", 5):
            self.assertFalse(is_anniversary(p, TODAY))


def make_pm(photos, **cfg):
    pm = PhotoManager(_Cfg(**cfg), PathConfig.create_for_testing(Path(tempfile.mkdtemp())))
    pm.photos_cache = photos
    pm._now = lambda: pm._clock
    pm._clock = TODAY
    return pm


class AnniversaryBoostTests(unittest.TestCase):
    def setUp(self):
        random.seed(7)
        self.cache = ([photo(i, datetime(2015, 3, 3)) for i in range(60)]
                      + [photo(100 + i, datetime(2021, 12, 14)) for i in range(5)])

    def count_cycle(self, pm):
        n = len(pm._build_bag(self.cache))
        return Counter(pm.get_random_photo_index() for _ in range(n))

    def test_boost_gives_extra_copies_only_to_anniversary_photos(self):
        pm = make_pm(self.cache, SMART_SHUFFLE=True, ANNIVERSARY_BOOST=4, RECENT_SHUFFLE_ENABLED=False)
        bag = Counter(pm._build_bag(self.cache))
        self.assertEqual({bag[i] for i in range(60)}, {1})
        self.assertEqual({bag[i] for i in range(60, 65)}, {4})

    def test_default_is_off(self):
        pm = make_pm(self.cache, SMART_SHUFFLE=True, RECENT_SHUFFLE_ENABLED=False)
        self.assertEqual(len(pm._build_bag(self.cache)), 65)

    def test_recent_and_anniversary_take_the_larger_weight_not_the_product(self):
        pm = make_pm(self.cache, SMART_SHUFFLE=True, ANNIVERSARY_BOOST=4,
                     RECENT_SHUFFLE_ENABLED=True, RECENT_SHUFFLE_DAYS=10 ** 4, RECENT_SHUFFLE_WEIGHT=3)
        bag = Counter(pm._build_bag(self.cache))
        self.assertEqual(bag[60], 4)

    def test_date_rollover_mixes_the_new_days_anniversaries_into_the_running_bag(self):
        pm = make_pm(self.cache, SMART_SHUFFLE=True, ANNIVERSARY_BOOST=3, RECENT_SHUFFLE_ENABLED=False)
        pm._clock = datetime(2026, 12, 13, 23, 0)        # yesterday: nobody is an anniversary
        pm.get_random_photo_index()
        before = Counter(pm._bag)
        pm._clock = datetime(2026, 12, 14, 0, 5)         # midnight passed mid-cycle
        pm.get_random_photo_index()
        after = Counter(pm._bag)
        gained = sum(after[i] - before[i] for i in range(60, 65))
        self.assertGreaterEqual(gained, 5 * 3 - 1)       # 3 copies each (one pick may have been consumed)
        pm.get_random_photo_index()
        self.assertLessEqual(len(pm._bag), sum(after.values()))   # not re-added on every pick

    def test_boost_never_picks_a_blocked_photo(self):
        pm = make_pm(self.cache, SMART_SHUFFLE=True, ANNIVERSARY_BOOST=5, RECENT_SHUFFLE_ENABLED=False)
        pm.is_excluded = lambda p: p["uuid"] == "u100"
        picks = [pm.get_random_photo_index() for _ in range(300)]
        self.assertNotIn(60, picks)


class AnniversaryDrawingTests(unittest.TestCase):
    YELLOW = (255, 221, 0)

    @classmethod
    def setUpClass(cls):
        pygame.init()

    def render(self, date, **cfg):
        config = _Cfg(OVERLAY_FONT_SIZE=40, show_date_overlay=True, show_location_overlay=False, **cfg)
        dm = PygameDisplayManager.__new__(PygameDisplayManager)
        dm.config = config
        dm.screen = pygame.Surface((800, 600))
        dm.screen.fill((0, 0, 0))
        dm.logger = __import__("logging").getLogger("t")
        dm._today = lambda: TODAY
        dm._font_cache = {}
        dm._get_font = lambda size: pygame.font.Font(None, size)
        dm._wrap_overlay_text = lambda text, font, width: [text]
        dm._add_photo_overlays({"date_taken": date}, None, 100, 50, 600, 500)
        return dm.screen

    def has_yellow(self, surf, rect):
        sub = surf.subsurface(pygame.Rect(rect))
        return any(tuple(sub.get_at((x, y)))[:3] == self.YELLOW
                   for x in range(0, sub.get_width(), 3) for y in range(0, sub.get_height(), 3))

    def test_anniversary_gets_yellow_date_box_and_frame(self):
        s = self.render(datetime(2021, 12, 14))
        self.assertEqual(tuple(s.get_at((103, 300)))[:3], self.YELLOW)       # frame on the left edge
        self.assertTrue(self.has_yellow(s, (480, 480, 220, 70)))             # date box, bottom right

    def test_ordinary_photo_has_white_box_and_no_frame(self):
        s = self.render(datetime(2021, 12, 15))
        self.assertEqual(tuple(s.get_at((103, 300)))[:3], (0, 0, 0))
        self.assertFalse(self.has_yellow(s, (0, 0, 800, 600)))

    def test_each_toggle_works_independently(self):
        s = self.render(datetime(2021, 12, 14), ANNIVERSARY_FRAME=False)
        self.assertEqual(tuple(s.get_at((103, 300)))[:3], (0, 0, 0))
        self.assertTrue(self.has_yellow(s, (480, 480, 220, 70)))
        s = self.render(datetime(2021, 12, 14), ANNIVERSARY_HIGHLIGHT=False)
        self.assertEqual(tuple(s.get_at((103, 300)))[:3], self.YELLOW)
        self.assertFalse(self.has_yellow(s, (480, 480, 200, 60)))


if __name__ == "__main__":
    unittest.main()
