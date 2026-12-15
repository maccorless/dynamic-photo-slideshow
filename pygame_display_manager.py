"""
Pygame Display Manager for Dynamic Photo Slideshow v3.0.
Handles pygame-based fullscreen display with video playback support.
"""

import pygame
import errno
import logging
import os
import time
import threading
from datetime import datetime
from typing import Dict, Any, Optional, List, Union
from PIL import Image, ImageOps
from anniversary import is_anniversary
from pyvidplayer2 import Video
from pyvidplayer2.ffmpeg_reader import FFMPEGReader

# Monkey-patch FFMPEGReader to add -noautorotate.
# Without this, ffmpeg auto-rotates video frames based on display matrix metadata
# (e.g. iPhone portrait videos), but ffprobe reports the un-rotated dimensions.
# The dimension mismatch causes horizontal banding/distortion.
_original_get_command = FFMPEGReader._get_command

def _patched_get_command(self, index=None):
    cmd = _original_get_command(self, index)
    # Insert -noautorotate before -i
    try:
        i_idx = cmd.index("-i")
        cmd.insert(i_idx, "-noautorotate")
    except ValueError:
        pass
    return cmd

FFMPEGReader._get_command = _patched_get_command

from slideshow_exceptions import VideoProcessingError, DisplayError
from settings_manager import SettingsManager
from photo_health import mount_vanished
from settings_window import SettingsWindow

# Enable HEIC support
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:
    HEIC_SUPPORTED = False

class PygameDisplayManager:
    """Manages pygame-based fullscreen display with video playback."""

    def __init__(self, config):
        self.config = config
        self.logger = logging.getLogger(__name__)
        self.screen = None
        self.screen_width = 0
        self.screen_height = 0
        self.running = False
        self.pending_callbacks = []
        pygame.init()
        info = pygame.display.Info()
        self.screen_width = info.current_w
        self.screen_height = info.current_h
        
        # Create fullscreen display with anti-flicker configuration
        flags = pygame.FULLSCREEN | pygame.DOUBLEBUF
        self.screen = pygame.display.set_mode(
            (self.screen_width, self.screen_height),
            flags
        )
        pygame.display.set_caption("Dynamic Photo Slideshow")
        
        # Colors
        self.BLACK = (0, 0, 0)
        self.WHITE = (255, 255, 255)
        
        # Fonts for overlays
        self.font = pygame.font.Font(None, 48)
        self.small_font = pygame.font.Font(None, 24)

        # Font cache to avoid recreating font objects on every overlay render
        self._font_cache = {}
        
        # Removed: Pre-rendered instruction surfaces (no longer used in video overlays)
        
        # State management
        self.running = True
        self.clock = pygame.time.Clock()
        
        # Video state
        self.current_video = None
        self.video_playing = False
        self._video = None                  # state of the video being played (see play_video / tick_video)
        
        # Overlay caching for flicker-free rendering
        self._last_countdown = None
        self._countdown_text = None
        self._countdown_rect = None
        
        # Voice command overlay state
        self._voice_command_text = None
        self._voice_command_timer = None
        self._voice_command_lock = threading.Lock()
        self._voice_overlay_until = 0.0
        self._pending_countdown = None      # set by any thread, drawn by tick_overlays (main thread)
        self._base_frame = None             # copy of the slide before overlays, to restore the corner
        self._drawn_overlays = (None, None, None)
        self._clock = time.time             # injectable, so tests can fake the passage of time
        self._info_lock = threading.Lock()
        self._info_lines = None             # tuple of strings, set by any thread (show_info_overlay)
        self._info_until = 0.0
        self._info_rect = None              # where the box was last drawn (main thread only)
        self._video_info_drawn = None       # info lines baked into the last painted video frame

        # Surface rendering lock for thread safety
        self._surface_lock = threading.Lock()
        
        # Test mode for simulating video failures
        self.last_display_failures = []   # (photo_or_video_dict, reason, error_text) from the last display call
        self._test_video_failure_mode = False
        self._test_failure_type = None  # 'load', 'codec', 'playback'
        
        # Settings window (will be initialized with settings_manager later)
        self.settings_manager = None
        self.settings_window = None
        
        self.logger.debug(f"Pygame Display Manager initialized: {self.screen_width}x{self.screen_height}")

    def fade_out(self, duration_ms: int = 500) -> None:
        """Fade the current screen to black."""
        if duration_ms <= 0:
            self.screen.fill(self.BLACK)
            pygame.display.flip()
            return
        overlay = pygame.Surface((self.screen_width, self.screen_height))
        overlay.fill(self.BLACK)
        steps = max(1, duration_ms // 16)  # ~60fps steps
        for i in range(steps + 1):
            alpha = int(255 * i / steps)
            overlay.set_alpha(alpha)
            # Redraw current screen content underneath
            self.screen.blit(overlay, (0, 0))
            pygame.display.flip()
            pygame.time.wait(16)

    def fade_in(self, duration_ms: int = 500) -> None:
        """Fade in the current screen content from black.
        Call this AFTER rendering the new slide to the screen surface.
        """
        if duration_ms <= 0:
            pygame.display.flip()
            return
        # Capture the rendered slide
        snapshot = self.screen.copy()
        steps = max(1, duration_ms // 16)
        for i in range(steps + 1):
            alpha = int(255 * i / steps)
            self.screen.fill(self.BLACK)
            snapshot.set_alpha(alpha)
            self.screen.blit(snapshot, (0, 0))
            pygame.display.flip()
            pygame.time.wait(16)

    def show_loading_screen(self, message: str = "Loading...") -> None:
        """Display a centered loading message on a black background."""
        self.screen.fill(self.BLACK)
        text_surface = self.font.render(message, True, self.WHITE)
        text_rect = text_surface.get_rect(center=(self.screen_width // 2, self.screen_height // 2))
        self.screen.blit(text_surface, text_rect)
        pygame.display.flip()

    def set_controller(self, controller, settings_manager):
        """
        Set the controller reference and settings manager for live settings updates.
        
        Args:
            controller: Slideshow controller instance
            settings_manager: Shared SettingsManager instance
        """
        self.settings_manager = settings_manager
        self.settings_window = SettingsWindow(self.screen, settings_manager, controller)
        self.logger.debug("Settings window initialized with shared settings manager and controller")
    
    # ---- failure reporting -----------------------------------------------------------------
    @staticmethod
    def _classify_failure(exc: BaseException, path: Optional[str] = None) -> str:
        """Map an exception raised while opening/decoding a photo to a failure reason."""
        if isinstance(exc, MemoryError):
            return 'memory'
        if isinstance(exc, OSError):
            code = getattr(exc, 'errno', None)
            if code in (errno.EIO, errno.ETIMEDOUT, errno.EHOSTDOWN, errno.ENOTCONN):
                return 'transient'
            if code == errno.ENOENT or isinstance(exc, FileNotFoundError):
                return 'transient' if PygameDisplayManager._mount_vanished(path) else 'file_missing'
        return 'load_failed'

    @staticmethod
    def _mount_vanished(path: Optional[str]) -> bool:
        """True if path lives under a /Volumes mount point that is no longer there."""
        return mount_vanished(path)

    def _record_failure(self, photo_data, reason: str, text: str) -> None:
        self.last_display_failures.append((photo_data, reason, text))

    def _safe_error_message(self, message: str) -> None:
        try:
            self._display_error_message(message)
        except Exception as e:
            self.logger.error(f"Could not draw error message: {e}")

    def _prepare_photo(self, photo_data: Dict[str, Any], avail_w: int, avail_h: int, tag: str):
        """Resolve, decode and scale one photo. Returns (surface, new_w, new_h) or None.

        On failure the reason is recorded in last_display_failures and an on-screen message is
        NOT drawn here (the caller decides)."""
        photo_path = photo_data.get('path')
        try:
            if ((not photo_path or not os.path.exists(photo_path))
                    and (photo_data.get('needs_export') or photo_data.get('osxphoto_object') is not None)):
                self.logger.info(f"[{tag}] Photo needs export from iCloud, attempting download...")
                exported_path = None
                if hasattr(self, 'controller') and self.controller and hasattr(self.controller, 'photo_manager'):
                    exported_path = self.controller.photo_manager._export_photo_temporarily(photo_data)
                if not exported_path:
                    self.logger.error(f"[{tag}] Failed to export photo from iCloud (filename: {photo_data.get('filename', 'unknown')}, uuid: {photo_data.get('uuid', 'unknown')})")
                    self._record_failure(photo_data, 'export_failed', 'iCloud export returned no file')
                    return None
                photo_path = exported_path
                photo_data['path'] = exported_path

            if not photo_path or not os.path.exists(photo_path):
                self.logger.error(f"[{tag}] Photo path not found: {photo_path}")
                reason = 'transient' if self._mount_vanished(photo_path) else 'file_missing'
                self._record_failure(photo_data, reason, f"path not found: {photo_path}")
                return None

            try:
                pil_image = Image.open(photo_path)
            except Exception as e:
                if (photo_path.lower().endswith(('.heic', '.heif')) and not HEIC_SUPPORTED
                        and self._classify_failure(e, photo_path) == 'load_failed'):
                    self.logger.error(f"[{tag}] HEIC support not available for: {os.path.basename(photo_path)}")
                    self._record_failure(photo_data, 'unsupported', 'HEIC support not available')
                    return None
                raise

            pil_image = self._normalize_image(pil_image)
            img_w, img_h = pil_image.size
            scale = min(avail_w / img_w, avail_h / img_h)
            new_w = int(img_w * scale)
            new_h = int(img_h * scale)
            photo_data['pil_size'] = (img_w, img_h)
            pil_image = pil_image.resize((new_w, new_h), Image.Resampling.LANCZOS)
            pygame_image = pygame.image.fromstring(pil_image.tobytes(), pil_image.size, pil_image.mode)
            return pygame_image, new_w, new_h
        except Exception as e:
            reason = self._classify_failure(e, photo_path)
            self.logger.error(f"[{tag}] Failed to load photo ({reason}): {type(e).__name__}: {e}")
            self._record_failure(photo_data, reason, f"{type(e).__name__}: {e}")
            return None

    def display_photo(self, photo_data, location_string: Optional[str] = None, slideshow_timer: Optional[int] = None) -> bool:
        """Display a photo (or a pair) using pygame.

        Returns True only if every photo in the slide was drawn. Per-photo failures are left in
        self.last_display_failures as (photo_dict, reason, error_text), reset on every call. Errors
        after a successful decode (overlays, fades) are logged but never reported as photo failures.
        """
        self.last_display_failures = []
        try:
            self._end_video()                  # a photo replaces any video still playing
        except Exception as e:
            self.logger.error(f"Error ending video before photo: {e}")
        # Handle None location_string for compatibility
        if location_string is None:
            location_string = ""

        try:
            # Reset countdown state for new slide
            self._reset_countdown_state()

            # Fade out current slide before rendering new one; a glitch must not abort the draw
            try:
                transition = self.config.get('TRANSITION_EFFECT', 'fade')
                fade_duration = self.config.get('TRANSITION_DURATION', 500) if transition != 'cut' else 0
                self.fade_out(fade_duration)
            except Exception as e:
                self.logger.error(f"Error fading out before photo: {e}")

            if isinstance(photo_data, list) and len(photo_data) == 2:
                return self._display_paired_photos(photo_data, location_string, slideshow_timer)
            return self._display_single_photo(photo_data, location_string, slideshow_timer)
        except Exception as e:
            # Not a decode problem (those are handled per photo): make it visible but non-strike.
            self.logger.error(f"Error in display_photo: {e}")
            if isinstance(photo_data, dict):
                subject = photo_data
            elif isinstance(photo_data, list) and photo_data and isinstance(photo_data[0], dict):
                subject = photo_data[0]
            else:
                subject = {}
            self._record_failure(subject, 'display_error', f"{type(e).__name__}: {e}")
            name = subject.get('path', 'Unknown')
            self._safe_error_message(f"Cannot load image: {os.path.basename(str(name))}")
            return False

    def _display_single_photo(self, photo_data: Dict[str, Any], location_string: Optional[str], slideshow_timer: Optional[int] = None) -> bool:
        """Display a single photo with overlays. False if the photo could not be decoded."""
        prepared = self._prepare_photo(photo_data, self.screen_width, self.screen_height, 'SINGLE-DISPLAY')
        if prepared is None:
            _, reason, _ = self.last_display_failures[-1]
            if reason == 'export_failed':
                self._safe_error_message(f"Cannot download from iCloud: {os.path.basename(str(photo_data.get('filename', 'Unknown')))}")
            elif reason == 'unsupported':
                self._safe_error_message(f"HEIC not supported: {os.path.basename(str(photo_data.get('path', 'Unknown')))}")
            else:
                self._safe_error_message(f"Cannot load image: {os.path.basename(str(photo_data.get('path') or photo_data.get('filename', 'Unknown')))}")
            return False

        pygame_image, new_w, new_h = prepared
        try:
            x = (self.screen_width - new_w) // 2
            y = (self.screen_height - new_h) // 2
            self.screen.fill(self.BLACK)
            self.screen.blit(pygame_image, (x, y))
            self._add_photo_overlays(photo_data, location_string, x, y, new_w, new_h)
            self._refresh_stopped_overlay()
            if slideshow_timer and slideshow_timer > 0:
                self._countdown_start_time = time.time()
            transition = self.config.get('TRANSITION_EFFECT', 'fade')
            fade_duration = self.config.get('TRANSITION_DURATION', 500) if transition != 'cut' else 0
            self.fade_in(fade_duration)
        except Exception as e:
            # Decoded fine; drawing extras failed. Not the photo's fault.
            self.logger.error(f"Error drawing single photo overlays/fade: {e}")
        return True

    def _display_paired_photos(self, photo_data_list: List[Dict[str, Any]], location_string: Optional[str], slideshow_timer: Optional[int] = None) -> bool:
        """Display two photos side by side. False if either could not be decoded."""
        if len(photo_data_list) != 2:
            self.logger.error("Paired photos must contain exactly 2 photos")
            return False

        self.screen.fill(self.BLACK)
        available_width = self.screen_width // 2
        available_height = self.screen_height

        prepared = [self._prepare_photo(p, available_width, available_height, f'PAIRED-DISPLAY {i+1}')
                    for i, p in enumerate(photo_data_list)]
        if any(item is None for item in prepared):
            self._safe_error_message("Cannot load paired images")
            return False

        try:
            for i, (pygame_image, new_w, new_h) in enumerate(prepared):
                if i == 0:
                    x = (available_width - new_w) // 2
                else:
                    x = available_width + (available_width - new_w) // 2
                y = (self.screen_height - new_h) // 2
                self.screen.blit(pygame_image, (x, y))

            for i, photo_data in enumerate(photo_data_list):
                _, new_w, new_h = prepared[i]
                if i == 0:
                    x = (available_width - new_w) // 2
                else:
                    x = available_width + (available_width - new_w) // 2
                y = (self.screen_height - new_h) // 2

                individual_location = photo_data.get('location_string')
                if not individual_location and hasattr(self, 'controller') and self.controller:
                    try:
                        individual_location = self.controller._get_location_string(photo_data)
                    except Exception:
                        individual_location = location_string
                else:
                    individual_location = individual_location or location_string

                self._add_photo_overlays(photo_data, individual_location, x, y, new_w, new_h)

            self._refresh_stopped_overlay()
            if slideshow_timer and slideshow_timer > 0:
                self._countdown_start_time = time.time()
            transition = self.config.get('TRANSITION_EFFECT', 'fade')
            fade_duration = self.config.get('TRANSITION_DURATION', 500) if transition != 'cut' else 0
            self.fade_in(fade_duration)
        except Exception as e:
            self.logger.error(f"Error drawing paired photo overlays/fade: {e}")
        return True
    
    def play_video(self, video_path: str, max_duration: int = 15, completion_callback=None,
                   overlays: List[Dict[str, Any]] = None, video_metadata: Dict[str, Any] = None) -> bool:
        """Start playing a video and return immediately (non-blocking).

        The main loop calls tick_video() every iteration to draw frames, honour pause/resume and
        detect the end; completion_callback fires once when the video finishes by itself. Returns
        False if the video could not be started, in which case nothing is left open and the
        controller skips to the next slide (no blocking error screen, no double skip).
        """
        video = None
        simulated = False
        self.last_display_failures = []
        try:
            self.logger.debug(f"Playing video: {os.path.basename(video_path)}")
            self._end_video()                                  # whatever was playing, without its callback
            self.current_video_overlays = overlays or []
            self._reset_countdown_state()

            if self._test_video_failure_mode and self._test_failure_type in ('load', 'codec'):
                self.logger.warning("[VIDEO-TEST-MODE] Simulating video load failure")
                simulated = True
                raise ValueError(f"Test mode: simulated {self._test_failure_type} failure")

            video = Video(video_path)
            volume = float(self.config.get('VIDEO_VOLUME', 0.0)) if self.config.get('AUDIO_ENABLED', True) else 0.0
            video.set_volume(volume)

            meta = video_metadata or {}
            self.current_video_metadata = {'width': meta.get('width', self.screen_width),
                                           'height': meta.get('height', self.screen_height),
                                           'path': video_path}
            video_pos = self._resize_video_for_screen(video)

            # Short clips loop until half the maximum; longer ones play up to the maximum.
            half_max = max_duration / 2
            try:
                duration = video.duration if getattr(video, 'duration', None) else max_duration
            except Exception:
                duration = max_duration
            should_loop = duration < half_max
            slide_timer = int(half_max) if should_loop else min(int(duration), int(max_duration))

            self._video = {
                'video': video, 'pos': video_pos, 'path': video_path, 'callback': completion_callback,
                'start': time.time(), 'limit': half_max if should_loop else max_duration,
                'loop': should_loop, 'slide_timer': slide_timer, 'paused_at': None,
            }
            self.current_video = video
            self.video_playing = True
            video = None                                       # now owned by self._video
            return True

        except Exception as e:
            self.logger.error(f"[VIDEO-LOAD-ERROR] {os.path.basename(video_path)}: {type(e).__name__}: {e}")
            if video is not None:                              # opened but never started: don't leak it
                try:
                    video.close()
                except Exception:
                    pass
            self.current_video = None
            self.video_playing = False
            self._video = None
            reason = 'test' if simulated else self._classify_failure(e, video_path)
            if reason == 'load_failed' and not os.path.exists(video_path):
                reason = 'transient' if self._mount_vanished(video_path) else 'file_missing'
            self._record_failure(video_metadata if video_metadata is not None else {'path': video_path},
                                 reason, f"{type(e).__name__}: {e}")
            return False

    def tick_video(self) -> bool:
        """Advance the playing video by one frame. MAIN THREAD ONLY; call every loop iteration.

        Handles pause/resume (driven by controller.is_paused), looping, the time limit and the
        natural end. Returns True while a video slide is active.
        """
        v = self._video
        if not v:
            return False
        try:
            now = time.time()
            paused = bool(getattr(getattr(self, 'controller', None), 'is_paused', False))
            info = self._current_info()
            if paused:
                if v['paused_at'] is None:
                    v['paused_at'] = now
                    self.pause_video()
                if info != self._video_info_drawn:
                    self._paint_video_frame(v, v['paused_at'] - v['start'], info)   # box appeared/vanished
                return True
            if v['paused_at'] is not None:
                self.resume_video()
                v['start'] += now - v['paused_at']             # paused time doesn't count
                v['paused_at'] = None

            elapsed = now - v['start']
            video = v['video']
            if elapsed >= v['limit']:
                self._finish_video()
                return True
            if not video.active:
                if v['loop']:
                    video.restart()
                else:
                    self._finish_video()
                    return True

            self._paint_video_frame(v, elapsed, info)
            return True
        except Exception as e:
            self.logger.error(f"[VIDEO-PLAYBACK-ERROR] {os.path.basename(v['path'])}: {e}", exc_info=True)
            self._finish_video()                               # move on rather than stall on a bad video
            return True

    def _paint_video_frame(self, v, elapsed, info) -> None:
        """Draw the current video frame, its overlays and the info box (if any). Main thread."""
        self.screen.fill(self.BLACK)
        v['video'].draw(self.screen, v['pos'])
        self._add_video_overlays(v['path'], max(0, int(v['slide_timer'] - elapsed)), self.current_video_overlays)
        self._info_rect = None
        if info:
            box = self._render_info_box(info)
            if box is not None:
                self.screen.blit(box[0], box[1].topleft)
                self._info_rect = box[1]
        self._video_info_drawn = info
        pygame.display.flip()

    def _finish_video(self) -> None:
        """The video ended on its own: release it, then tell the controller to advance."""
        callback = self._video['callback'] if self._video else None
        self._end_video()
        if callback:
            try:
                callback()
            except Exception as e:
                self.logger.error(f"[VIDEO] Completion callback failed: {e}")

    def _end_video(self) -> None:
        """Stop and release the current video (if any) WITHOUT calling its completion callback."""
        video, self._video = (self._video or {}).get('video'), None
        video = video or self.current_video
        self.video_playing = False
        self.current_video = None
        if video is not None:
            try:
                video.close()
            except Exception:
                pass

    def _resize_video_for_screen(self, video):
        """Resize video to fit screen while maintaining aspect ratio."""
        vw, vh = video.original_size
        scale = min(self.screen_width / vw, self.screen_height / vh)
        new_w = int(vw * scale)
        new_h = int(vh * scale)
        video.resize((new_w, new_h))
        x = (self.screen_width - new_w) // 2
        y = (self.screen_height - new_h) // 2
        return (x, y)
    
    ANNIVERSARY_YELLOW = (255, 221, 0)

    @staticmethod
    def _today() -> datetime:
        """Current local time (a seam for tests)."""
        return datetime.now()

    def _add_photo_overlays(self, photo_data: Dict[str, Any], location_string: Optional[str],
                           x: int, y: int, width: int, height: int) -> None:
        """Add date and location overlays to the displayed image.

        Layout:
          - Location: top of photo, horizontally centered
          - Date:     bottom-right of photo, right-aligned to photo edge
        """
        try:
            font_size = self.config.get('OVERLAY_FONT_SIZE', 72)
            padding = 10
            margin = 20
            line_spacing = 4
            overlay_font = self._get_font(font_size)

            def _draw_label(text: str, align: str, vert: str, bg=(255, 255, 255)) -> None:
                """Render a (wrapped) label (white box by default) at the requested edge."""
                lines = self._wrap_overlay_text(text, overlay_font, width - 2 * (margin + padding))
                surfs = [overlay_font.render(line, True, (0, 0, 0)) for line in lines]
                if not surfs:
                    return
                lh = surfs[0].get_height()
                bw = max(sf.get_width() for sf in surfs) + 2 * padding
                bh = len(surfs) * lh + (len(surfs) - 1) * line_spacing + 2 * padding

                by = y + margin if vert == 'top' else y + height - bh - margin
                bx = x + (width - bw) // 2 if align == 'center' else x + width - bw - margin

                pygame.draw.rect(self.screen, bg, (bx, by, bw, bh))
                cy = by + padding
                for sf in surfs:
                    self.screen.blit(sf, (bx + (bw - sf.get_width()) // 2, cy))
                    cy += lh + line_spacing

            anniversary = is_anniversary(photo_data, self._today())
            if anniversary and self.config.get('ANNIVERSARY_FRAME', True):
                pygame.draw.rect(self.screen, self.ANNIVERSARY_YELLOW, (x, y, width, height), 8)

            if self.config.get('show_location_overlay', True) and location_string:
                _draw_label(location_string, align='center', vert='top')

            if self.config.get('show_date_overlay', True) and photo_data.get('date_taken'):
                date_str = photo_data['date_taken'].strftime('%d-%b-%y')
                highlight = anniversary and self.config.get('ANNIVERSARY_HIGHLIGHT', True)
                _draw_label(date_str, align='right', vert='bottom',
                            bg=self.ANNIVERSARY_YELLOW if highlight else (255, 255, 255))

        except Exception as e:
            self.logger.error(f"Error adding photo overlays: {e}")
    
    def _render_margin_overlay(self, text: str, position: str, highlight: bool = False) -> None:
        """Render overlay text in screen margins using photo overlay styling.
        
        Args:
            text: Text to display
            position: 'top_center' (location) or 'bottom_right' (date)
        """
        try:
            font_size = self.config.get('OVERLAY_FONT_SIZE', 72)
            padding = 10
            margin = 20
            overlay_font = self._get_font(font_size)

            text_surface = overlay_font.render(text, True, (0, 0, 0))
            text_width = text_surface.get_width()
            text_height = text_surface.get_height()

            bg_width = text_width + 2 * padding
            bg_height = text_height + 2 * padding

            if position == 'top_center':
                bg_x = (self.screen_width - bg_width) // 2
                bg_y = margin
            else:  # bottom_right
                bg_x = self.screen_width - bg_width - margin
                bg_y = self.screen_height - bg_height - margin

            pygame.draw.rect(self.screen, self.ANNIVERSARY_YELLOW if highlight else (255, 255, 255),
                             (bg_x, bg_y, bg_width, bg_height))
            self.screen.blit(text_surface, (bg_x + padding, bg_y + padding))

        except Exception as e:
            self.logger.error(f"Error rendering margin overlay: {e}")
    
    def _add_video_overlays(self, video_path: str, remaining_time: int, overlays: List[Dict[str, Any]] = None) -> None:
        """Add overlays for video display using slideshow controller data (same format as photos)."""
        try:
            # Render date and location overlays from slideshow controller data
            if overlays:
                for overlay in overlays:
                    overlay_type = overlay.get('type')
                    text = overlay.get('text', '')
                    position = overlay.get('position', 'bottom_right')

                    if not text:
                        continue

                    # Render date and location overlays using photo styling
                    if overlay_type in ['date', 'location'] and position in ['top_center', 'bottom_right']:
                        self._render_margin_overlay(text, position, bool(overlay.get('highlight')))
            
            # Countdown timer - use consistent styling with photos
            if remaining_time != self._last_countdown:
                countdown_text = f"{remaining_time}s"
                self._countdown_text = self.font.render(countdown_text, True, self.WHITE)
                self._countdown_rect = self._countdown_text.get_rect(topright=(self.screen_width - 50, 50))
                self._last_countdown = remaining_time
            
            # Draw countdown with consistent background styling
            if self._countdown_text and self._countdown_rect:
                # Create a semi-transparent background rectangle for better visibility
                bg_rect = self._countdown_rect.copy()
                bg_rect.inflate_ip(10, 5)
                
                # Create a surface for the semi-transparent background
                bg_surface = pygame.Surface((bg_rect.width, bg_rect.height))
                bg_surface.set_alpha(128)
                bg_surface.fill((0, 0, 0))
                
                # Draw background and text
                self.screen.blit(bg_surface, bg_rect.topleft)
                self.screen.blit(self._countdown_text, self._countdown_rect)
                
        except Exception as e:
            self.logger.error(f"Error adding video overlays: {e}")
    
    def _display_error_message(self, message: str) -> None:
        """Display an error message."""
        try:
            self.screen.fill(self.BLACK)
            
            error_text = self.font.render(f"Error: {message}", True, self.WHITE)
            error_rect = error_text.get_rect(center=(self.screen_width // 2, self.screen_height // 2))
            self.screen.blit(error_text, error_rect)
            
            pygame.display.flip()
            
        except Exception as e:
            self.logger.error(f"Error displaying error message: {e}")
    
    def show_message(self, message: str, duration: float = 2.0) -> None:
        """Display a temporary message."""
        try:
            start_time = time.time()
            
            while time.time() - start_time < duration and self.running:
                # Handle events
                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        self.running = False
                        return
                    elif event.type == pygame.KEYDOWN:
                        if event.key == pygame.K_ESCAPE:
                            self.running = False
                            return
                
                # Clear screen and show message
                self.screen.fill(self.BLACK)
                
                message_text = self.font.render(message, True, self.WHITE)
                message_rect = message_text.get_rect(center=(self.screen_width // 2, self.screen_height // 2))
                self.screen.blit(message_text, message_rect)
                
                pygame.display.flip()
                self.clock.tick(60)
                
        except Exception as e:
            self.logger.error(f"Error showing message: {e}")
    
    def handle_events(self) -> List[pygame.event.Event]:
        """Handle pygame events and return them for processing."""
        events = pygame.event.get()
        
        # If settings window is open, let it handle events first
        if self.settings_window is not None and self.settings_window.is_open():
            passed = []
            for event in events:
                self.settings_window.handle_event(event)
                # While Settings is open nothing may reach the slideshow (a click would go "back",
                # the wheel would pause, Cmd+S would reopen). Only a request to quit gets through.
                if event.type == pygame.QUIT:
                    passed.append(event)
            return passed
        
        return events
    
    def update_display(self) -> None:
        """Update the display."""
        # Update settings window if open
        if self.settings_window is not None and self.settings_window.is_open():
            clock = pygame.time.Clock()
            time_delta = clock.tick(60) / 1000.0
            self.settings_window.update(time_delta)
            self.settings_window.draw()
        
        pygame.display.flip()
    
    def cleanup(self) -> None:
        """Clean up pygame resources."""
        try:
            if self.current_video:
                self.current_video.close()
            pygame.quit()
            self.logger.info("Pygame Display Manager cleaned up")
        except Exception as e:
            self.logger.error(f"Error during cleanup: {e}")
    
    def is_running(self) -> bool:
        """Check if the display manager is still running."""
        return self.running
    
    def stop(self) -> None:
        """Stop the display manager immediately."""
        self.running = False
        self.video_playing = False
        
        # Immediately stop any current video
        if self.current_video:
            try:
                self.current_video.close()
                self.current_video = None
            except Exception as e:
                self.logger.error(f"Error closing video on stop: {e}")
        
        # Clear any pending callbacks to prevent delays
        self.pending_callbacks.clear()
    
    # Methods required by SlideshowController
    
    def set_controller_reference(self, controller) -> None:
        """Set reference to slideshow controller for compatibility."""
        self.controller = controller
    
    def _refresh_stopped_overlay(self) -> None:
        """Show STOPPED overlay if slideshow is paused - called after image display."""
        try:
            # Check if we should show stopped overlay by checking controller state
            if hasattr(self, 'controller') and self.controller:
                if hasattr(self.controller, 'is_paused') and self.controller.is_paused:
                    self.show_stopped_overlay()
        except Exception as e:
            self.logger.error(f"Error refreshing stopped overlay: {e}")
    
    def is_video_supported(self) -> bool:
        """Check if video playback is supported."""
        return True  # pygame display manager supports video via pyvidplayer2
    
    def is_video_playing(self) -> bool:
        """Check if video is currently playing."""
        return self.video_playing
    
    def display_video(self, video_path: str, overlays: List[Dict[str, Any]] = None, max_duration: int = None, completion_callback=None, video_metadata: Dict[str, Any] = None) -> bool:
        """Display video with overlays (compatibility method)."""
        if max_duration is None:
            max_duration = self.config.get('VIDEO_MAX_TIMER', 15)
        return self.play_video(video_path, max_duration, completion_callback, overlays, video_metadata)
    
    def stop_video(self) -> None:
        """Stop video playback (no completion callback)."""
        self._end_video()
        self.logger.debug("Video stopped")

    def pause_video(self) -> bool:
        """Synchronously pause the currently playing video.
        
        Returns:
            bool: True if video was successfully paused, False otherwise
        """
        if not self.video_playing or not self.current_video:
            self.logger.debug("[VIDEO-PAUSE] No video playing to pause")
            return False
            
        try:
            if hasattr(self.current_video, 'pause'):
                self.current_video.pause()
                self.logger.debug("[VIDEO-PAUSE] Video paused successfully")
                return True
            else:
                self.logger.warning("[VIDEO-PAUSE] Video object has no pause method")
                return False
        except Exception as e:
            self.logger.error(f"[VIDEO-PAUSE] Failed to pause video: {e}")
            return False
    
    def resume_video(self) -> bool:
        """Synchronously resume the currently paused video.
        
        Returns:
            bool: True if video was successfully resumed, False otherwise
        """
        if not self.video_playing or not self.current_video:
            self.logger.debug("[VIDEO-RESUME] No video playing to resume")
            return False
            
        try:
            if hasattr(self.current_video, 'resume'):
                self.current_video.resume()
                self.logger.debug("[VIDEO-RESUME] Video resumed successfully")
                return True
            elif hasattr(self.current_video, 'unpause'):
                self.current_video.unpause()
                self.logger.debug("[VIDEO-RESUME] Video unpaused successfully")
                return True
            elif hasattr(self.current_video, 'play'):
                self.current_video.play()
                self.logger.debug("[VIDEO-RESUME] Video play() called successfully")
                return True
            else:
                self.logger.warning("[VIDEO-RESUME] Video object has no resume/unpause/play method")
                return False
        except Exception as e:
            self.logger.error(f"[VIDEO-RESUME] Failed to resume video: {e}")
            return False
    
    def _show_pause_overlay_no_flip(self) -> None:
        """Show pause overlay without calling pygame.display.flip() - for composite rendering."""
        try:
            # Create pause message with background
            stopped_text = self.font.render("SLIDESHOW PAUSED", True, self.WHITE)
            stopped_rect = stopped_text.get_rect(center=(self.screen_width // 2, self.screen_height // 2))
            
            # Draw background rectangle for better readability
            bg_rect = stopped_rect.inflate(40, 20)
            pygame.draw.rect(self.screen, (0, 0, 0, 200), bg_rect)
            pygame.draw.rect(self.screen, self.WHITE, bg_rect, 2)
            
            self.screen.blit(stopped_text, stopped_rect)
            
            # Add instruction text
            instruction_text = self.small_font.render("Press SPACE to resume", True, self.WHITE)
            instruction_rect = instruction_text.get_rect(center=(self.screen_width // 2, self.screen_height // 2 + 50))
            
            # Background for instruction text
            inst_bg_rect = instruction_rect.inflate(20, 10)
            pygame.draw.rect(self.screen, (0, 0, 0, 200), inst_bg_rect)
            pygame.draw.rect(self.screen, self.WHITE, inst_bg_rect, 1)
            
            self.screen.blit(instruction_text, instruction_rect)
            # Note: No pygame.display.flip() - caller handles display update
            
        except Exception as e:
            self.logger.error(f"Error showing pause overlay: {e}")

    def show_stopped_overlay(self) -> None:
        """Show STOPPED overlay when slideshow is paused (centered message only, no black screen)."""
        self._show_pause_overlay_no_flip()
        pygame.display.flip()
    
    # REMOVED: show_video_pause_overlay() - now using unified show_stopped_overlay() for both photos and videos
    
    def clear_stopped_overlay(self) -> None:
        """Clear STOPPED overlay when resuming slideshow."""
        # For videos: The overlay will be cleared when video frames resume drawing
        # For photos: The overlay will be cleared by the next countdown update
        # This approach prevents black screen issues while ensuring overlay disappears
        pass
    
    VOICE_OVERLAY_SECONDS = 1.5

    def show_voice_command_overlay(self, command: str) -> None:
        """Request a short on-screen confirmation of a voice command. Safe from any thread:
        it only stores state; the main loop draws it (see tick_overlays)."""
        with self._voice_command_lock:
            self._voice_command_text = str(command).upper()
            self._voice_overlay_until = time.time() + self.VOICE_OVERLAY_SECONDS

    def _draw_voice_command_overlay(self) -> None:
        """Draw voice command overlay in top-right corner (above countdown)."""
        try:
            if not self._voice_command_text:
                return
            
            # Render command text (smaller font)
            command_text = self.small_font.render(self._voice_command_text, True, self.WHITE)
            
            # Position in top-right corner ABOVE countdown timer
            # Countdown is at y=50, so place this at y=10 with good separation
            margin_right = 50  # Same right margin as countdown
            margin_top = 10    # Higher than countdown
            text_rect = command_text.get_rect()
            text_rect.topright = (self.screen_width - margin_right, margin_top)
            
            # Draw background rectangle for better readability
            bg_rect = text_rect.inflate(20, 10)
            pygame.draw.rect(self.screen, (0, 100, 0, 200), bg_rect)  # Dark green background
            pygame.draw.rect(self.screen, self.WHITE, bg_rect, 2)  # White border
            
            # Draw text
            self.screen.blit(command_text, text_rect)
            
        except Exception as e:
            self.logger.error(f"Error drawing voice command overlay: {e}")
    
    def _redisplay_current_photo(self, slide: dict) -> None:
        """Re-display the current photo to clear overlays."""
        try:
            self.logger.info(f"[REDISPLAY] Attempting to re-display slide: {slide.get('type', 'unknown')}")
            
            if slide.get('type') in ['portrait_pair', 'single_portrait', 'single_landscape']:
                photo_data = slide.get('photo_data')
                location_string = slide.get('location_string', '')
                slideshow_timer = slide.get('slide_timer', 10)
                
                self.logger.info(f"[REDISPLAY] Photo data available: {photo_data is not None}")
                self.logger.info(f"[REDISPLAY] Location: {location_string}")
                self.logger.info(f"[REDISPLAY] Timer: {slideshow_timer}")
                
                if photo_data:
                    self.logger.info(f"[REDISPLAY] Calling display_photo()")
                    self.display_photo(photo_data, location_string, slideshow_timer)
                    self.logger.info(f"[REDISPLAY] display_photo() completed")
                else:
                    self.logger.error(f"[REDISPLAY] No photo_data in slide: {list(slide.keys())}")
            else:
                self.logger.warning(f"[REDISPLAY] Unsupported slide type: {slide.get('type')}")
                
        except Exception as e:
            self.logger.error(f"Error re-displaying current photo: {e}")
            import traceback
            self.logger.error(f"Traceback: {traceback.format_exc()}")
    
    def show_countdown(self, remaining_seconds: int, manager_id: str = "UNKNOWN") -> None:
        """Record the seconds left on the slide. Safe from any thread: it only stores a number;
        the main loop draws it (see tick_overlays)."""
        if remaining_seconds and remaining_seconds > 0 and self.config.get('show_countdown_timer', False):
            self._pending_countdown = int(remaining_seconds)

    def tick_overlays(self) -> bool:
        """Draw the countdown and voice-command overlays. MAIN THREAD ONLY (call every loop).

        The slide as first shown is remembered, and the top-right corner is restored from it
        before redrawing, so a changing number never leaves black patches on the photo.
        Returns True if the screen was updated.
        """
        if self.video_playing or not self.screen or not pygame.display.get_surface():
            return False                              # a playing video paints its own info box
        info = self._current_info()
        with self._voice_command_lock:
            voice = self._voice_command_text if time.time() < self._voice_overlay_until else None
            if self._voice_command_text and voice is None:
                self._voice_command_text = None
        wanted = (self._pending_countdown, voice, info)
        if wanted == self._drawn_overlays:
            return False
        try:
            with self._surface_lock:
                if self._base_frame is None:
                    if self._drawn_overlays != (None, None, None):
                        return False          # something else redrew; wait for the next slide
                    self._base_frame = self.screen.copy()
                corner = pygame.Rect(max(0, self.screen_width - 420), 0, 420, 130)
                restore = corner.copy()
                if self._info_rect is not None:
                    restore.union_ip(self._info_rect)        # the WHOLE old box, not just a corner
                self._info_rect = None
                info_box = self._render_info_box(info) if info else None
                if info_box is not None:
                    restore.union_ip(info_box[1])
                restore = restore.clip(self.screen.get_rect())
                self.screen.blit(self._base_frame, restore.topleft, restore)
                if self._pending_countdown:
                    self._countdown_text = self.font.render(f"{self._pending_countdown}s", True, self.WHITE)
                    self._countdown_rect = self._countdown_text.get_rect(topright=(self.screen_width - 50, 50))
                    bg = self._countdown_rect.inflate(10, 5)
                    shade = pygame.Surface(bg.size)
                    shade.set_alpha(128)
                    self.screen.blit(shade, bg.topleft)
                    self.screen.blit(self._countdown_text, self._countdown_rect)
                    self._last_countdown = self._pending_countdown
                if voice:
                    self._draw_voice_command_overlay()
                if info_box is not None:
                    self.screen.blit(info_box[0], info_box[1].topleft)
                    self._info_rect = info_box[1]
                pygame.display.flip()
            self._drawn_overlays = wanted
            return True
        except pygame.error as e:
            self.logger.warning(f"[OVERLAY] Could not draw overlays: {e}")
            return False

    @staticmethod
    def _normalize_image(pil_image):
        """Apply every EXIF orientation (incl. mirrored ones) and convert to RGB for pygame."""
        try:
            pil_image = ImageOps.exif_transpose(pil_image)
        except Exception:
            pass                      # corrupt EXIF: show the image unrotated
        if pil_image.mode != 'RGB':
            pil_image = pil_image.convert('RGB')
        return pil_image

    def blank_screen(self) -> None:
        """Fill the screen black (used while the frame is asleep). Main thread only."""
        with self._surface_lock:
            if self.screen and pygame.display.get_surface():
                try:
                    self._end_video()
                    self._reset_countdown_state()
                    self.screen.fill(self.BLACK)
                    pygame.display.flip()
                except pygame.error as e:
                    self.logger.warning(f"[BLANK] Could not blank the screen: {e}")

    def clear_countdown_timer(self) -> None:
        """Forget the countdown (e.g. when a slide ends). Does not draw, so any thread may call it;
        the next tick_overlays() or new slide repaints the corner."""
        self._pending_countdown = None

    def _reset_countdown_state(self) -> None:
        """New slide: forget the countdown and the remembered base frame."""
        self._last_countdown = None
        self._countdown_text = None
        self._countdown_rect = None
        self._pending_countdown = None
        self._base_frame = None
        self._drawn_overlays = (None, None, None)
        with self._info_lock:                  # a new slide dismisses the info box
            self._info_lines = None
        self._info_rect = None
        self._video_info_drawn = None

    # ---- on-frame info box (health summary) ---------------------------------------------------
    INFO_MAX_LINES = 12
    INFO_MAX_CHARS = 80
    INFO_BG = (20, 20, 28)
    INFO_BORDER = (200, 200, 200)

    @classmethod
    def _clean_info_line(cls, text) -> str:
        text = ''.join(ch if ch.isprintable() else ' ' for ch in str(text))
        text = ' '.join(text.split())
        return text if len(text) <= cls.INFO_MAX_CHARS else text[:cls.INFO_MAX_CHARS - 3] + '...'

    def show_info_overlay(self, lines, seconds: float = 15) -> None:
        """Show a read-only text box. Safe from any thread: it only stores state; the main loop
        draws it (tick_overlays for photos, tick_video for videos). Cleared by a new slide."""
        clean = tuple(self._clean_info_line(l) for l in list(lines)[:self.INFO_MAX_LINES])
        with self._info_lock:
            self._info_lines = clean or None
            self._info_until = self._clock() + float(seconds)

    def clear_info_overlay(self) -> None:
        """Dismiss the info box (stores state only; any thread)."""
        with self._info_lock:
            self._info_lines = None

    def _current_info(self):
        """The lines to show right now, or None (expires the box when its time is up)."""
        with self._info_lock:
            if self._info_lines is not None and self._clock() >= self._info_until:
                self._info_lines = None
            return self._info_lines

    def info_overlay_active(self) -> bool:
        return self._current_info() is not None

    def _render_info_box(self, lines):
        """Render the box to a surface; returns (surface, rect) or None. Main thread only."""
        try:
            font = self._get_font(26)
            pad = 14
            max_w = max(100, self.screen_width - 80 - 2 * pad)
            surfs = []
            for line in lines:
                text = line
                surf = font.render(text, True, self.WHITE)
                while surf.get_width() > max_w and len(text) > 4:
                    text = text[:-4] + '...'
                    surf = font.render(text, True, self.WHITE)
                surfs.append(surf)
            line_h = font.get_linesize()
            w = max(s.get_width() for s in surfs) + 2 * pad
            h = line_h * len(surfs) + 2 * pad
            box = pygame.Surface((w, h))
            box.fill(self.INFO_BG)
            pygame.draw.rect(box, self.INFO_BORDER, box.get_rect(), 2)
            for i, surf in enumerate(surfs):
                box.blit(surf, (pad, pad + i * line_h))
            rect = box.get_rect(topleft=(40, 40)).clip(self.screen.get_rect())
            return box, rect
        except Exception as e:
            self.logger.error(f"Error rendering info overlay: {e}")
            return None

    # REMOVED: Duplicate _add_video_overlays method that overrides the proper one above
    
    def _render_slideshow_countdown(self, slideshow_timer: int) -> None:
        """Render slideshow countdown timer using the calculated slideshow_timer value."""
        try:
            countdown_enabled = self.config.get('show_countdown_timer', False)
            if not countdown_enabled:
                return
            
            if slideshow_timer <= 0:
                return
            
            # Calculate elapsed time from controller's last_advance_time
            current_time = time.time()
            if hasattr(self, 'controller') and self.controller and hasattr(self.controller, 'last_advance_time'):
                elapsed = current_time - self.controller.last_advance_time
                remaining = max(0, int(slideshow_timer - elapsed))
            else:
                # Fallback: use current time if controller reference not available
                if not hasattr(self, '_countdown_start_time'):
                    self._countdown_start_time = current_time
                elapsed = current_time - self._countdown_start_time
                remaining = max(0, int(slideshow_timer - elapsed))
            
            if remaining <= 0:
                self.logger.debug(f"Countdown remaining time <= 0: {remaining}")
                return
            
            # Only update countdown text when value changes to prevent flicker
            if remaining != self._last_countdown:
                countdown_text = f"{remaining}s"
                self._countdown_text = self.font.render(countdown_text, True, self.WHITE)
                self._countdown_rect = self._countdown_text.get_rect(topright=(self.screen_width - 50, 50))
                self._last_countdown = remaining
            
            # Draw countdown with background
            if self._countdown_text and self._countdown_rect:
                # Create a semi-transparent background rectangle for better visibility
                bg_rect = self._countdown_rect.copy()
                bg_rect.inflate_ip(10, 5)
                
                # Create a surface for the semi-transparent background
                bg_surface = pygame.Surface((bg_rect.width, bg_rect.height))
                bg_surface.set_alpha(128)
                bg_surface.fill((0, 0, 0))
                
                # Draw background and text
                self.screen.blit(bg_surface, bg_rect.topleft)
                self.screen.blit(self._countdown_text, self._countdown_rect)
                
        except Exception as e:
            self.logger.error(f"Error rendering slideshow countdown: {e}")
    
    def update(self) -> None:
        """Update display (compatibility method)."""
        pygame.display.flip()
    
    def destroy(self) -> None:
        """Destroy display manager (compatibility method)."""
        self.cleanup()
    
    # Removed tkinter compatibility methods - using pure pygame approach
    
    def _wrap_overlay_text(self, text: str, font: pygame.font.Font, max_width: int) -> list:
        """Wrap overlay text into lines that fit within max_width.

        Splitting strategy:
        1. If text fits on one line, return as-is
        2. Split at ' . ' separators first (natural date/location boundary)
        3. Word-wrap any line that still exceeds max_width
        4. As a last resort, shrink font for a single word that exceeds max_width
        """
        # Check if it fits on one line
        if font.render(text, True, (0, 0, 0)).get_width() <= max_width:
            return [text]

        # Split at ' . ' separators first (natural content boundaries)
        segments = text.split(' \u2022 ')
        lines = []

        for segment in segments:
            # Check if this segment fits
            if font.render(segment, True, (0, 0, 0)).get_width() <= max_width:
                lines.append(segment)
            else:
                # Word-wrap this segment
                words = segment.split(' ')
                current_line = ''
                for word in words:
                    test_line = f"{current_line} {word}".strip() if current_line else word
                    if font.render(test_line, True, (0, 0, 0)).get_width() <= max_width:
                        current_line = test_line
                    else:
                        if current_line:
                            lines.append(current_line)
                        current_line = word
                if current_line:
                    lines.append(current_line)

        return lines if lines else [text]

    def _get_font(self, size: int) -> pygame.font.Font:
        """Get a cached font object at the given size. Creates and caches on first use."""
        if size not in self._font_cache:
            try:
                self._font_cache[size] = pygame.font.SysFont('Arial', size)
            except Exception:
                self._font_cache[size] = pygame.font.Font(None, size)
        return self._font_cache[size]

    def _calculate_optimal_font_size(self, text: str, initial_font_size: int, max_width: int) -> int:
        """Calculate optimal font size to fit text within given width (v2.0 compliant)."""
        try:
            # Reserve some padding (40px total - 20px on each side) - matching v2.0 exactly
            available_width = max_width - 40

            font_size = initial_font_size
            min_font_size = 12  # Don't go below 12px - matching v2.0

            while font_size >= min_font_size:
                test_font = self._get_font(font_size)
                text_surface = test_font.render(text, True, (0, 0, 0))
                text_width = text_surface.get_width()

                if text_width <= available_width:
                    return font_size

                # Reduce font size by 2 and try again - matching v2.0 behavior
                font_size -= 2

            return min_font_size

        except Exception as e:
            self.logger.debug(f"Error calculating optimal font size: {e}")
            return initial_font_size
    
    # REMOVED: show_filename_overlay method (per requirements - no filename/hotkey overlays)
    
    # ========== SETTINGS WINDOW METHODS ==========
    
    def show_settings(self) -> None:
        """Show the settings window."""
        if self.settings_window is None:
            self.logger.error("Cannot show settings: settings_window not initialized")
            return
        self.logger.info("Showing settings window")
        self.settings_window.show()
    
    def hide_settings(self) -> None:
        """Hide the settings window."""
        if self.settings_window is None:
            self.logger.error("Cannot hide settings: settings_window not initialized")
            return
        self.logger.info("Hiding settings window")
        self.settings_window.hide()
    
    def is_settings_open(self) -> bool:
        """Check if settings window is currently open."""
        return self.settings_window is not None and self.settings_window.is_open()
    
    # ========== TEST HELPER METHODS ==========
    
    def enable_video_failure_test_mode(self, failure_type: str = 'load') -> None:
        """Enable test mode to simulate video failures.
        
        Args:
            failure_type: Type of failure to simulate: 'load', 'codec', or 'playback'
        """
        valid_types = ['load', 'codec', 'playback']
        if failure_type not in valid_types:
            self.logger.error(f"[TEST-MODE] Invalid failure type: {failure_type}. Must be one of {valid_types}")
            return
        
        self._test_video_failure_mode = True
        self._test_failure_type = failure_type
        self.logger.warning(f"[TEST-MODE] Video failure test mode ENABLED - simulating '{failure_type}' errors")
        self.logger.warning(f"[TEST-MODE] Next video playback will fail with simulated {failure_type} error")
    
    def disable_video_failure_test_mode(self) -> None:
        """Disable test mode and return to normal video playback."""
        self._test_video_failure_mode = False
        self._test_failure_type = None
        self.logger.info(f"[TEST-MODE] Video failure test mode DISABLED - normal playback resumed")
    
    def is_test_mode_enabled(self) -> bool:
        """Check if test mode is currently enabled."""
        return self._test_video_failure_mode
    
    def get_test_failure_type(self) -> str:
        """Get the current test failure type."""
        return self._test_failure_type if self._test_video_failure_mode else None
