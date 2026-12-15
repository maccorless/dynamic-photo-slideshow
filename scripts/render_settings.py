#!/usr/bin/env python3
"""Developer tool: render every page of the Settings window to PNG files, headlessly.

    venv/bin/python scripts/render_settings.py OUT_DIR [--size WxH]

Uses SDL's dummy video/audio drivers and builds the real controller + pygame display manager
the same way tests/test_integration_headless.py does, against a temp directory with generated
JPEGs and an isolated config file. It never reads or writes the live config or anything in the
home folder. Besides one PNG per page it also renders: the Photos page scrolled to the bottom,
a toggle after it was flipped, an enum dropdown opened, and a validation error in the status line.

Exit status is 1 if pygame_gui issued any "Label Rect is too small" warning.
"""
import argparse
import logging
import os
import shutil
import sys
import tempfile
import warnings
from pathlib import Path

os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["SDL_AUDIODRIVER"] = "dummy"
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pygame  # noqa: E402
from PIL import Image  # noqa: E402

from config import SlideshowConfig  # noqa: E402
from path_config import PathConfig  # noqa: E402
from photo_manager import PhotoManager  # noqa: E402
from pygame_display_manager import PygameDisplayManager  # noqa: E402
from slideshow_controller import SlideshowController, TriggerType, Direction  # noqa: E402
from settings_manager import SettingsManager  # noqa: E402
from main_pygame import PygameSlideshowController  # noqa: E402


def make_library(folder: Path, count=8):
    photos = []
    for i in range(count):
        path = folder / f"img{i}.jpg"
        img = Image.new("RGB", (400, 300), (40 + i * 20, 110, 190 - i * 15))
        img.save(path, "JPEG")
        photos.append({"uuid": f"u{i}", "filename": path.name, "path": str(path), "media_type": "image",
                       "orientation": "landscape", "width": 400, "height": 300, "date_taken": None,
                       "date": None, "needs_export": False})
    return photos


class Harness:
    """The real app objects wired up like the headless integration tests, in a temp dir."""

    def __init__(self, size):
        self.dir = Path(tempfile.mkdtemp(prefix="render_settings_"))
        self.paths = PathConfig.create_for_testing(self.dir)
        self.cfg = SlideshowConfig(self.paths)
        assert str(self.cfg.config_path).startswith(str(self.dir)), "config must be isolated"
        for k, v in {"PHOTO_TIMER": 5, "show_countdown_timer": False, "voice_commands_enabled": False,
                     "TRANSITION_EFFECT": "cut", "PORTRAIT_PHOTO_PAIRING": True}.items():
            self.cfg.config[k] = v
        self.pm = PhotoManager(self.cfg, self.paths)
        self.pm.photos_cache = make_library(self.dir)
        self.display = PygameDisplayManager(self.cfg)
        if size:
            self.display.screen = pygame.display.set_mode(size)
            self.display.screen_width, self.display.screen_height = size
        self.c = SlideshowController(self.cfg, self.pm, self.display, self.paths)
        self.c.block_input = lambda reason: None
        self.c.unblock_input = lambda: None
        self.c.is_running = True
        self.c.is_playing = True
        self.c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT)
        self.pm.mark_library_checked()
        self.sm = SettingsManager(schema_path=str(ROOT / "config_schema.json"),
                                  config_path=str(self.cfg.config_path))
        self.display.set_controller(self.c, self.sm)
        self.app = PygameSlideshowController(self.cfg, self.pm, self.display, self.paths)
        self.app.controller = self.c

    @property
    def window(self):
        return self.display.settings_window

    def open(self):
        self.app._open_settings()
        return self.window

    def frame(self, n=3):
        w = self.window
        for _ in range(n):
            w.update(0.05)
        w.draw()

    def save(self, path):
        self.frame()
        pygame.image.save(self.display.screen, str(path))
        return path

    def click(self, element):
        """Press and release the left mouse button in the middle of a UI element."""
        pos = element.rect.center
        for kind in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
            kw = {"pos": pos}
            if kind == pygame.MOUSEMOTION:
                kw.update(rel=(0, 0), buttons=(0, 0, 0))
            else:
                kw["button"] = 1
            self.window.handle_event(pygame.event.Event(kind, **kw))
            self.window.update(0.05)
        self.pump()

    def pump(self):
        """Feed the events pygame_gui posted (e.g. UI_BUTTON_PRESSED) back to the window."""
        for event in pygame.event.get():
            if self.window.is_open():
                self.window.handle_event(event)
        self.window.update(0.05)

    def close(self):
        try:
            if self.window is not None and self.window.is_open():
                self.window.hide()
            self.c.is_running = False
            if self.c.current_timer_manager:
                self.c.current_timer_manager.cancel_all_timers(wait_for_threads=False)
            log = getattr(self.pm, "played_log", None)
            if log is not None:
                log.close()
            pygame.quit()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)


def render_all(out_dir: Path, size):
    """Render every scene; returns (list of PNG paths, list of label warnings)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{size[0]}x{size[1]}"
    shots, label_warnings = [], []
    h = Harness(size)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            w = h.open()
            for i, group in enumerate(list(w.pages)):
                w.select_group(group)
                shots.append(h.save(out_dir / f"settings_{tag}_{i}_{group}.png"))

            # Photos page scrolled to the bottom
            w.select_group("photos")
            bar = w.pages["photos"].vert_scroll_bar
            if bar is not None:
                bar.set_scroll_from_start_percentage(1.0)
                shots.append(h.save(out_dir / f"settings_{tag}_photos_scrolled.png"))

            # A toggle flipped (Display > Show Date Overlay)
            w.select_group("display")
            toggle = w.setting_widgets["display.show_date_overlay"]
            w._handle_checkbox_toggle(toggle)
            shots.append(h.save(out_dir / f"settings_{tag}_toggle_flipped.png"))
            w._handle_checkbox_toggle(toggle)

            # Validation error in the status line
            entry = w.setting_widgets["display.PHOTO_TIMER"]
            entry.set_text("abc")
            w._handle_integer_change(entry)
            shots.append(h.save(out_dir / f"settings_{tag}_validation_error.png"))

            # Enum dropdown opened (Display > Transition Effect)
            bar = w.pages["display"].vert_scroll_bar
            if bar is not None:                        # bring the dropdown into view first
                bar.set_scroll_from_start_percentage(1.0)
            h.frame()
            dd = w.setting_widgets["display.TRANSITION_EFFECT"]
            h.click(dd)
            shots.append(h.save(out_dir / f"settings_{tag}_dropdown_open.png"))
            h.click(dd)                                # close it again

            # A dropdown low on the page opens upwards (Filters > Combine Filters With)
            w.select_group("filters")
            h.frame()
            dd = w.setting_widgets["filters.FILTER_AND_OR"]
            page = w.pages["filters"]
            if dd.rect.bottom > page.rect.bottom and page.vert_scroll_bar is not None:
                page.vert_scroll_bar.set_scroll_from_start_percentage(1.0)
                h.frame()
            h.click(dd)
            shots.append(h.save(out_dir / f"settings_{tag}_dropdown_open_up.png"))
            h.click(dd)

        label_warnings = [str(x.message) for x in caught if "Label Rect is too small" in str(x.message)]
    finally:
        h.close()
    return shots, label_warnings


def main(argv=None):
    logging.disable(logging.CRITICAL)
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out_dir")
    ap.add_argument("--size", default="1024x768", help="screen size WxH (default 1024x768)")
    args = ap.parse_args(argv)
    try:
        size = tuple(int(v) for v in args.size.lower().split("x"))
        assert len(size) == 2 and min(size) > 0
    except (ValueError, AssertionError):
        ap.error("--size must look like 1024x768")
    shots, label_warnings = render_all(Path(args.out_dir), size)
    for p in shots:
        print(p)
    for msg in label_warnings:
        print("WARNING:", msg, file=sys.stderr)
    return 1 if label_warnings else 0


if __name__ == "__main__":
    sys.exit(main())
