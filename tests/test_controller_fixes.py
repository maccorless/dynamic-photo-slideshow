"""Controller regression tests for the high/medium issues from the code review."""
import logging
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from slideshow_controller import SlideshowController, TriggerType, Direction


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


def bare_controller(**cfg):
    """A SlideshowController without running __init__ (no pygame/voice/Photos)."""
    c = object.__new__(SlideshowController)
    c.logger = logging.getLogger("test")
    c.config = _Cfg(**cfg)
    c.is_running = True
    c.is_paused = False
    c.block_input = MagicMock()
    c.unblock_input = MagicMock()
    c.photo_manager = MagicMock()
    return c


class AdvanceInputTests(unittest.TestCase):
    def assert_balanced(self, c):
        self.assertEqual(c.block_input.call_count, 1)
        self.assertEqual(c.unblock_input.call_count, 1)

    def test_unblocks_when_no_slide_can_be_determined(self):
        """H1: e.g. 'back' at the oldest history entry."""
        c = bare_controller()
        c._determine_next_slide = MagicMock(return_value=None)
        self.assertFalse(c.advance_slideshow(TriggerType.KEY_PREVIOUS, Direction.PREVIOUS))
        self.assert_balanced(c)

    def test_unblocks_when_paused_timer_trigger_ignored(self):
        """H1: a timer tick while paused is ignored but must not leave input blocked."""
        c = bare_controller()
        c.is_paused = True
        self.assertFalse(c.advance_slideshow(TriggerType.TIMER, Direction.NEXT))
        self.assert_balanced(c)

    def test_unblocks_on_exception(self):
        c = bare_controller()
        c._determine_next_slide = MagicMock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT)
        self.assert_balanced(c)

    def test_not_running_never_blocks(self):
        c = bare_controller()
        c.is_running = False
        self.assertFalse(c.advance_slideshow(TriggerType.KEY_NEXT))
        c.block_input.assert_not_called()

    def test_success_unblocks_once(self):
        c = bare_controller()
        c._determine_next_slide = MagicMock(return_value={"type": "landscape"})
        c._display_slide_with_timer = MagicMock(return_value=True)
        self.assertTrue(c.advance_slideshow(TriggerType.KEY_NEXT))
        self.assert_balanced(c)


class AutoSkipTests(unittest.TestCase):
    def test_failed_slide_skips_to_next_once(self):
        """M5: one bad slide costs exactly one skip."""
        c = bare_controller()
        c._determine_next_slide = MagicMock(side_effect=[{"id": 1}, {"id": 2}])
        c._display_slide_with_timer = MagicMock(side_effect=[False, True])
        self.assertTrue(c.advance_slideshow(TriggerType.TIMER))
        self.assertEqual(c._display_slide_with_timer.call_count, 2)

    def test_skips_are_bounded(self):
        c = bare_controller()
        c._determine_next_slide = MagicMock(return_value={"id": 1})
        c._display_slide_with_timer = MagicMock(return_value=False)
        self.assertFalse(c.advance_slideshow(TriggerType.TIMER))
        self.assertEqual(c._display_slide_with_timer.call_count, 4)  # 1 try + 3 skips
        c.unblock_input.assert_called_once()

    def test_failed_display_does_not_also_schedule_an_advance(self):
        """M5: the display method must not set the advance flag on failure."""
        c = bare_controller()
        c.is_playing = True
        c.timer_advance_requested = False
        c.current_timer_manager = None
        c.paused_remaining_time = None
        c._display_slide_content = MagicMock(return_value=False)
        slide = {"type": "landscape", "slide_timer": 5, "slide_id": 1}
        self.assertFalse(c._display_slide_with_timer(slide))
        self.assertFalse(c.timer_advance_requested)


class VideoDurationTests(unittest.TestCase):
    def test_failure_uses_video_max_timer_and_is_cached(self):
        """M6/M7: falls back to VIDEO_MAX_TIMER, probes a bad file only once."""
        c = bare_controller(VIDEO_MAX_TIMER=60)
        with patch("slideshow_controller.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 3)) as run:
            self.assertEqual(c._get_video_duration("/v/a.mov"), 60)
            self.assertEqual(c._get_video_duration("/v/a.mov"), 60)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["timeout"], 3)

    def test_success_is_cached(self):
        c = bare_controller(VIDEO_MAX_TIMER=60)
        ok = MagicMock(returncode=0, stdout='{"format": {"duration": "12.5"}}')
        with patch("slideshow_controller.subprocess.run", return_value=ok) as run:
            self.assertEqual(c._get_video_duration("/v/b.mov"), 12.5)
            self.assertEqual(c._get_video_duration("/v/b.mov"), 12.5)
        self.assertEqual(run.call_count, 1)


class PairingTests(unittest.TestCase):
    def test_video_never_gets_a_partner(self):
        """M11"""
        c = bare_controller()
        self.assertEqual(c._find_pairing_partner({"media_type": "video"}, 0), (None, None))
        self.assertEqual(c._find_pairing_partner({"media_type": "live_photo"}, 0), (None, None))

    def test_partner_is_always_an_image(self):
        c = bare_controller()
        pm = c.photo_manager
        pm.get_random_portrait_image_index.side_effect = [3, 4]
        pm.get_photo_by_index.side_effect = lambda i: {3: {"media_type": "video"}, 4: {"media_type": "image"}}[i]
        photo, idx = c._find_pairing_partner({"media_type": "image"}, 0)
        self.assertEqual((photo["media_type"], idx), ("image", 4))

    def test_no_partner_when_none_available(self):
        c = bare_controller()
        c.photo_manager.get_random_portrait_image_index.return_value = None
        self.assertEqual(c._find_pairing_partner({"media_type": "image"}, 0), (None, None))


class PrefetchCandidateTests(unittest.TestCase):
    def test_prefetched_photo_is_the_next_one_shown(self):
        """M10"""
        c = bare_controller()
        pm = c.photo_manager
        photo = {"uuid": "u7", "filename": "x.jpg"}
        pm.get_photo_count.return_value = 10
        pm.get_random_photo_index.return_value = 7
        pm.get_photo_by_index.return_value = photo
        c._prefetch_upcoming_content()
        pm.prefetch_upcoming_content.assert_called_once_with([photo], count=1)
        self.assertEqual(c._get_random_photo(), (photo, 7))
        # candidate is consumed: next call picks randomly again
        pm.get_random_photo_index.return_value = 2
        pm.get_photo_by_index.return_value = {"uuid": "u2"}
        self.assertEqual(c._get_random_photo()[1], 2)

    def test_stale_candidate_is_ignored(self):
        c = bare_controller()
        pm = c.photo_manager
        c._next_candidate = (7, "old-uuid")
        pm.get_photo_by_index.side_effect = lambda i: {"uuid": "different"} if i == 7 else {"uuid": "r"}
        pm.get_random_photo_index.return_value = 1
        self.assertEqual(c._get_random_photo()[1], 1)


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        from config import SlideshowConfig
        self.cfg = SlideshowConfig.__new__(SlideshowConfig)
        self.cfg.logger = logging.getLogger("cfg")
        self.v = self.cfg._validate_config_value

    def test_bool_not_accepted_as_int(self):
        self.assertFalse(self.v("PHOTO_TIMER", True))
        self.assertTrue(self.v("PHOTO_TIMER", 90))

    def test_filters_must_be_string_lists(self):
        self.assertTrue(self.v("FILTER_PEOPLE", ["Alice"]))
        self.assertFalse(self.v("FILTER_PEOPLE", "Alice"))
        self.assertFalse(self.v("FILTER_PLACES", [1]))
        self.assertFalse(self.v("FILTER_AND_OR", "XOR"))

    def test_voice_threshold_range(self):
        self.assertTrue(self.v("voice_confidence_threshold", 0.7))
        self.assertFalse(self.v("voice_confidence_threshold", 7))
        self.assertFalse(self.v("voice_confidence_threshold", "0.7"))

    def test_flags_and_ranges(self):
        self.assertFalse(self.v("show_countdown_timer", "yes"))
        self.assertFalse(self.v("VIDEO_VOLUME", 2.0))
        self.assertFalse(self.v("VIDEO_MAX_TIMER", 0))
        self.assertTrue(self.v("VIDEO_MAX_TIMER", 60))

    def test_dead_default_removed(self):
        from config import SlideshowConfig
        self.assertNotIn("max_photos_limit", SlideshowConfig.DEFAULT_CONFIG)

    def test_all_defaults_are_valid(self):
        from config import SlideshowConfig
        for k, val in SlideshowConfig.DEFAULT_CONFIG.items():
            self.assertTrue(self.v(k, val), k)


if __name__ == "__main__":
    unittest.main()
