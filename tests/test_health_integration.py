"""Display manager failure reporting (real PygameDisplayManager under SDL dummy drivers)."""
import errno
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import pygame
    from PIL import Image
    HAVE_DEPS = True
except ImportError:
    HAVE_DEPS = False

if HAVE_DEPS:
    from config import SlideshowConfig
    from path_config import PathConfig
    import pygame_display_manager
    from pygame_display_manager import PygameDisplayManager


def make_photo(folder: Path, name: str, portrait=False):
    path = folder / name
    size = (300, 400) if portrait else (400, 300)
    Image.new("RGB", size, (40, 90, 200)).save(path, "JPEG")
    return {"uuid": name, "filename": name, "path": str(path), "media_type": "image",
            "orientation": "portrait" if portrait else "landscape",
            "width": size[0], "height": size[1], "needs_export": False}


def make_garbage(folder: Path, name: str, portrait=False):
    path = folder / name
    path.write_bytes(b"this is not an image at all" * 10)
    return {"uuid": name, "filename": name, "path": str(path), "media_type": "image",
            "orientation": "portrait" if portrait else "landscape",
            "width": 300, "height": 400, "needs_export": False}


@unittest.skipUnless(HAVE_DEPS, "pygame/Pillow not installed")
class DisplayFailureReportingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)

    @classmethod
    def tearDownClass(cls):
        logging.disable(logging.NOTSET)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.paths = PathConfig.create_for_testing(self.dir)
        self.cfg = SlideshowConfig(self.paths)
        for k, v in {"PHOTO_TIMER": 5, "show_countdown_timer": False, "voice_commands_enabled": False,
                     "TRANSITION_EFFECT": "cut"}.items():
            self.cfg.config[k] = v
        self.display = PygameDisplayManager(self.cfg)

    def tearDown(self):
        pygame.quit()
        shutil.rmtree(self.dir, ignore_errors=True)

    def reasons(self):
        return [(p["uuid"], r) for p, r, _ in self.display.last_display_failures]

    def test_good_photo_true_and_no_failures(self):
        p = make_photo(self.dir, "ok.jpg")
        self.assertIs(self.display.display_photo(p, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_garbage_jpg_is_load_failed(self):
        p = make_garbage(self.dir, "bad.jpg")
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("bad.jpg", "load_failed")])
        self.assertIs(self.display.last_display_failures[0][0], p)
        self.assertTrue(self.display.last_display_failures[0][2])

    def test_missing_path_is_file_missing(self):
        p = make_photo(self.dir, "gone.jpg")
        os.remove(p["path"])
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("gone.jpg", "file_missing")])

    def test_no_path_is_file_missing(self):
        p = {"uuid": "nopath", "filename": "x.jpg", "needs_export": False}
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("nopath", "file_missing")])

    def test_export_returning_none_is_export_failed(self):
        p = make_photo(self.dir, "cloud.jpg")
        os.remove(p["path"])
        p["needs_export"] = True
        self.display.controller = mock.Mock()
        self.display.controller.photo_manager._export_photo_temporarily.return_value = None
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("cloud.jpg", "export_failed")])

    def test_heic_without_support_is_unsupported(self):
        p = make_garbage(self.dir, "pic.heic")
        with mock.patch.object(pygame_display_manager, "HEIC_SUPPORTED", False):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("pic.heic", "unsupported")])

    def test_memory_error_is_memory(self):
        p = make_photo(self.dir, "big.jpg")
        with mock.patch.object(pygame_display_manager.Image, "open", side_effect=MemoryError("boom")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("big.jpg", "memory")])

    def test_memory_error_during_resize_is_memory(self):
        p = make_photo(self.dir, "big2.jpg")
        with mock.patch.object(pygame_display_manager.Image.Image, "resize", side_effect=MemoryError()):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("big2.jpg", "memory")])

    def test_io_errors_are_transient(self):
        for code in (errno.EIO, errno.ETIMEDOUT, errno.EHOSTDOWN, errno.ENOTCONN):
            p = make_photo(self.dir, f"io{code}.jpg")
            with mock.patch.object(pygame_display_manager.Image, "open", side_effect=OSError(code, "x")):
                self.assertIs(self.display.display_photo(p, "", 5), False)
            self.assertEqual(self.reasons(), [(f"io{code}.jpg", "transient")], code)

    def test_enoent_on_vanished_mount_is_transient(self):
        p = make_photo(self.dir, "m.jpg")
        p["path"] = "/Volumes/NoSuchDrive_xyz/pics/m.jpg"
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("m.jpg", "transient")])

    def test_enoent_raised_while_opening_existing_path_dir_is_file_missing(self):
        p = make_photo(self.dir, "race.jpg")
        with mock.patch.object(pygame_display_manager.Image, "open",
                               side_effect=OSError(errno.ENOENT, "gone")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("race.jpg", "file_missing")])

    def test_pair_with_one_garbage_partner(self):
        good = make_photo(self.dir, "g.jpg", portrait=True)
        bad = make_garbage(self.dir, "b.jpg", portrait=True)
        self.assertIs(self.display.display_photo([good, bad], "", 5), False)
        self.assertEqual(self.reasons(), [("b.jpg", "load_failed")])
        self.assertIs(self.display.display_photo([bad, good], "", 5), False)
        self.assertEqual(self.reasons(), [("b.jpg", "load_failed")])

    def test_good_pair_true(self):
        a = make_photo(self.dir, "a.jpg", portrait=True)
        b = make_photo(self.dir, "b.jpg", portrait=True)
        self.assertIs(self.display.display_photo([a, b], "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_failures_reset_by_next_call(self):
        bad = make_garbage(self.dir, "bad.jpg")
        good = make_photo(self.dir, "ok.jpg")
        self.display.display_photo(bad, "", 5)
        self.assertEqual(len(self.display.last_display_failures), 1)
        self.assertIs(self.display.display_photo(good, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_overlay_error_after_good_decode_is_not_a_photo_failure(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_add_photo_overlays", side_effect=RuntimeError("overlay")):
            result = self.display.display_photo(p, "", 5)
        self.assertEqual(self.display.last_display_failures, [])
        self.assertIs(result, True)

    def test_stopped_overlay_error_not_a_photo_failure_in_pair(self):
        a = make_photo(self.dir, "a.jpg", portrait=True)
        b = make_photo(self.dir, "b.jpg", portrait=True)
        with mock.patch.object(self.display, "_refresh_stopped_overlay", side_effect=RuntimeError("x")):
            result = self.display.display_photo([a, b], "", 5)
        self.assertEqual(self.display.last_display_failures, [])
        self.assertIs(result, True)

    def test_error_message_still_shown_on_failure(self):
        p = make_garbage(self.dir, "bad.jpg")
        with mock.patch.object(self.display, "_display_error_message") as m:
            self.display.display_photo(p, "", 5)
        m.assert_called_once()

    def test_heif_without_support_is_unsupported(self):
        p = make_garbage(self.dir, "pic.heif")
        with mock.patch.object(pygame_display_manager, "HEIC_SUPPORTED", False):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("pic.heif", "unsupported")])

    def test_fade_out_error_does_not_abort_draw(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "fade_out", side_effect=RuntimeError("fade")):
            self.assertIs(self.display.display_photo(p, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_end_video_error_does_not_escape(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_end_video", side_effect=RuntimeError("v")):
            self.assertIs(self.display.display_photo(p, "", 5), True)

    def test_reset_countdown_error_is_display_error(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_reset_countdown_state", side_effect=RuntimeError("c")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("ok.jpg", "display_error")])

    def test_bad_input_is_display_error_not_exception(self):
        for bad in (None, [make_photo(self.dir, "one.jpg")]):
            self.assertIs(self.display.display_photo(bad, "", 5), False)
            self.assertEqual(len(self.display.last_display_failures), 1)
            self.assertEqual(self.display.last_display_failures[0][1], "display_error")

    # ---- video -------------------------------------------------------------------------
    def test_video_missing_file_records_failure_with_video_dict(self):
        video = {"uuid": "v1", "path": str(self.dir / "nope.mov"), "media_type": "video"}
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v1", "file_missing")])
        self.assertIs(self.display.last_display_failures[0][0], video)

    def test_video_test_mode_is_reason_test(self):
        video = {"uuid": "v2", "path": str(self.dir / "x.mov"), "media_type": "video"}
        self.display._test_video_failure_mode = True
        self.display._test_failure_type = "load"
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v2", "test")])

    def test_video_failures_reset_each_call(self):
        video = {"uuid": "v3", "path": str(self.dir / "nope.mov")}
        self.display.display_video(video["path"], [], 5, None, video)
        self.assertEqual(len(self.display.last_display_failures), 1)
        with mock.patch.object(pygame_display_manager, "Video", side_effect=MemoryError()):
            self.display.display_video(video["path"], [], 5, None, video)
        self.assertEqual(self.reasons(), [("v3", "memory")])

    def test_video_on_vanished_mount_is_transient(self):
        video = {"uuid": "v4", "path": "/Volumes/NoSuchDrive_xyz/v.mov"}
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v4", "transient")])

    def test_video_without_metadata_still_records(self):
        self.assertFalse(self.display.play_video(str(self.dir / "nope.mov"), 5))
        self.assertEqual(len(self.display.last_display_failures), 1)


if __name__ == "__main__":
    unittest.main()
