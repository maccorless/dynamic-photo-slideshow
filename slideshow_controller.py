"""
Slideshow controller for Dynamic Photo Slideshow.
Handles timing, navigation, and coordination between components.
"""

import json
import logging
import os
import subprocess
import sys
import time
import random
import re
import threading
from queue import Queue, Empty
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime
from anniversary import is_anniversary
from enum import Enum
from slideshow_exceptions import DisplayError, NavigationError, SlideshowError
from slide_timer_manager import SlideTimerManager
from health import HealthMonitor
from schedule import SleepWindow

def _error_type(err) -> Optional[str]:
    """Exception class name only; messages can contain file paths and must not leave the app."""
    m = re.match(r"([A-Za-z_][A-Za-z0-9_.]{0,60}):", str(err or ""))
    return m.group(1) if m else None


class TriggerType(Enum):
    """Types of triggers that can cause slideshow advancement."""
    TIMER = "timer"
    KEY_NEXT = "key_next"
    KEY_PREVIOUS = "key_previous"
    VOICE_NEXT = "voice_next"
    VOICE_PREVIOUS = "voice_previous"
    MOUSE = "mouse"
    REMOTE = "remote"
    STARTUP = "startup"

class Direction(Enum):
    """Direction of slideshow advancement."""
    NEXT = "next"
    PREVIOUS = "previous"

from location_service import LocationService
from path_config import PathConfig
from photo_health import NEUTRAL_REASONS, mount_vanished
from voice_command_service import VoiceCommandService


class SlideshowController:
    """Controls slideshow timing, navigation, and photo sequencing."""
    
    def __init__(self, config, photo_manager, display_manager, path_config=None):
        self.config = config
        self.photo_manager = photo_manager
        self.display_manager = display_manager
        self.path_config = path_config
        self.location_service = LocationService(config, path_config)
        self.logger = logging.getLogger(__name__)
        
        # Initialize voice command service
        try:
            self.logger.debug(f"Creating VoiceCommandService...")
            self.voice_service = VoiceCommandService(self, config)
            self.logger.debug(f"VoiceCommandService created successfully, is_enabled={self.voice_service.is_enabled}")
        except Exception as e:
            self.logger.error(f"[VOICE-INIT] Failed to create VoiceCommandService: {e}")
            import traceback
            traceback.print_exc()
            # Create a dummy service that's always unavailable
            class DummyVoiceService:
                is_enabled = False
                is_listening = False
                def is_available(self): return False
                def start_listening(self): return False
                def stop_listening_service(self): pass
            self.voice_service = DummyVoiceService()
        
        # Set controller reference in display manager for overlay state checking
        self.display_manager.set_controller_reference(self)
        
        # Initialize state
        self.current_photo_pair = None
        self.current_index = 0
        self.is_playing = False
        self.is_running = False
        self.is_paused = False
        
        # Timer management - NEW: Use SlideTimerManager for clean abstraction
        self.current_timer_manager: Optional[SlideTimerManager] = None
        self.paused_remaining_time: Optional[float] = None
        
        # REMOVED: Legacy timer variables - replaced by SlideTimerManager
        # self.timer_thread = None  # REMOVED
        # self.slideshow_timer = None  # REMOVED
        
        self.current_slide_id = 0  # Track current slide to prevent duplicate timers
        self.last_cache_check = time.time()
        self.cache_refresh_interval = config.get('cache_refresh_check_interval', 3600)  # Default 1 hour
        self.show_filename = False  # Initialize filename display state
        
        # Navigation history for anti-repetition
        self.recent_photos = []
        self.max_recent = config.get('max_recent_photos')
        
        # Slide history cache for previous navigation
        self.slide_history = []
        self.history_position = -1
        self.max_history = config.get('NAV_HISTORY_SIZE', 100)
        
        # Timer advancement flag for main thread processing (macOS compatibility)
        self.timer_advance_requested = False
        
        # Voice command queue for thread-safe main thread processing (macOS/pygame compatibility)
        self.voice_command_queue = Queue()  # Thread-safe FIFO queue for voice commands
        
        # Pause state tracking
        self.pause_start_time = None  # Track when pause started
        self.paused_remaining_time = None  # Track remaining time when paused
        
        # Current slide being displayed
        self.current_slide = None
        
        # Statistics tracking
        self.stats_total_slides = 0
        self.stats_photos_displayed = 0
        self.stats_videos_displayed = 0

        self._init_services(path_config)

    # ========================================
    # SINGLE ENTRY POINT - All advancement goes through here
    # ========================================
    
    def advance_slideshow(self, trigger: TriggerType, direction: Direction = Direction.NEXT) -> bool:
        """Advance the slideshow in the specified direction.

        Input is blocked for the duration of the transition and is ALWAYS unblocked
        again, whatever path the advance takes (early return, failure, exception).
        """
        if not self.is_running:
            return False

        # Block input during slide transition to prevent rapid navigation
        if hasattr(self, 'block_input'):
            self.block_input(f"slide navigation ({trigger.value}, {direction.value})")

        try:
            return self._advance_slideshow_locked(trigger, direction)
        finally:
            if hasattr(self, 'unblock_input'):
                self.unblock_input()

    def _advance_slideshow_locked(self, trigger: TriggerType, direction: Direction) -> bool:
        """Body of advance_slideshow; caller guarantees input is blocked/unblocked."""
        self.logger.debug(f"Advancing slideshow: {trigger.value} -> {direction.value}")

        # While the frame is asleep, any user input wakes it (instead of navigating blind)
        # and timer ticks are ignored.
        if getattr(self, 'is_asleep', False):
            if trigger in (TriggerType.TIMER, TriggerType.STARTUP):
                return False
            self.wake(manual=True)
            return True

        # NOTE: Timer cleanup is handled by _display_slide_with_timer() -> _cleanup_previous_slide_timers()
        # DO NOT call _stop_current_timer() here as it causes duplicate cleanup and orphaned threads

        # Don't advance if paused (except for navigation keys/voice)
        if (self.is_paused and
            trigger not in [TriggerType.KEY_NEXT, TriggerType.KEY_PREVIOUS,
                           TriggerType.VOICE_NEXT, TriggerType.VOICE_PREVIOUS,
                           TriggerType.REMOTE]):
            self.logger.debug(f"Slideshow paused, ignoring {trigger.value}")
            return False

        # Auto-skip failed slides (bounded). This loop is the ONLY place that skips
        # forward after a display failure.
        self._retry_advance_at = None
        max_skips = 3
        skips = 0
        while True:
            slide = self._determine_next_slide(direction)
            if not slide:
                self.logger.error(f"Failed to determine next slide ({self._picker_diagnostics()})")
                self._schedule_retry_advance()      # the retry was cleared above; keep one pending
                return False

            if self._display_slide_with_timer(slide):
                return True

            if skips >= max_skips:
                self.logger.error(f"Failed to display slide after {max_skips} skip attempts")
                self._schedule_retry_advance()
                return False
            skips += 1
            self.logger.warning(f"Slide failed to display, auto-skipping (attempt {skips}/{max_skips})")
            direction = Direction.NEXT

    def _picker_diagnostics(self) -> str:
        """One-line state of the photo picker, for the 'could not pick a slide' error. Never raises."""
        try:
            pm = self.photo_manager
            cache = getattr(pm, 'photos_cache', None)
            bag = getattr(pm, '_bag', None)
            return (f"history_pos={getattr(self, 'history_position', '?')}, "
                    f"photos={len(cache) if cache is not None else 'None'}, "
                    f"bag={len(bag) if bag is not None else 'None'}, "
                    f"last_pick={getattr(pm, '_last_bag_idx', '?')}, "
                    f"candidate={'set' if getattr(self, '_next_candidate', None) else 'none'}, "
                    f"refresh_running={getattr(pm, '_refresh_running', '?')}, "
                    f"staged={'yes' if getattr(pm, '_staged_cache', None) else 'no'}")
        except Exception as e:
            return f"diagnostics unavailable: {e}"

    def _schedule_retry_advance(self) -> None:
        """Every candidate in a row failed: try again later (5, 15, 60, 300 s) so the show can't stall."""
        step = min(self._retry_step, len(self.RETRY_BACKOFF) - 1)
        self._retry_delay = self.RETRY_BACKOFF[step]
        self._retry_step = step + 1
        self._retry_advance_at = time.monotonic() + self._retry_delay

    # ========================================
    # SLIDE DETERMINATION - Single responsibility
    # ========================================
    
    def _determine_next_slide(self, direction: Direction) -> Optional[Dict[str, Any]]:
        """
        Determine what the next slide should be.
        
        This method handles ALL slide determination logic:
        - Navigation state updates
        - History retrieval vs new slide creation
        - Video test mode logic
        
        Args:
            direction: Direction to advance (NEXT or PREVIOUS)
            
        Returns:
            Dict: The slide to display, or None if failed
        """
        if direction == Direction.NEXT:
            return self._determine_next_slide_forward()
        elif direction == Direction.PREVIOUS:
            return self._determine_next_slide_backward()
        else:
            self.logger.error(f"Unknown direction: {direction}")
            return None
    
    def _determine_next_slide_forward(self) -> Optional[Dict[str, Any]]:
        """Determine next slide when going forward."""
        # Update navigation state
        self._navigate_next()
        
        # Get slide based on current navigation state
        if self.history_position >= 0:
            # We're in history mode - get from history
            if self.history_position < len(self.slide_history):
                slide = self.slide_history[self.history_position]
                if self._validate_slide(slide):
                    self.logger.debug(f"Retrieved slide from history position {self.history_position}")
                    return slide
                else:
                    self.logger.warning(f"Invalid slide in history, creating new one")
        
        # Create new slide (includes video test mode logic)
        return self._create_new_slide()
    
    def _determine_next_slide_backward(self) -> Optional[Dict[str, Any]]:
        """Determine next slide when going backward."""
        # Update navigation state
        success = self._navigate_previous()
        if not success:
            self.logger.debug("Cannot go back further in history")
            return None
        
        # Get slide from history
        if self.history_position >= 0 and self.history_position < len(self.slide_history):
            slide = self.slide_history[self.history_position]
            if self._validate_slide(slide):
                self.logger.debug(f"Retrieved slide from history position {self.history_position}")
                return slide
        
        self.logger.error("Failed to retrieve slide from history")
        return None
    
    def _stop_current_timer(self) -> None:
        """Stop the current timer if running."""
        # Use new timer manager to stop timers
        if self.current_timer_manager:
            self.logger.debug("[TIMER] Stopping current timer manager")
            self.current_timer_manager.cancel_all_timers()
            self.current_timer_manager = None
    
    FFPROBE_TIMEOUT_SECONDS = 3

    def _get_video_duration(self, video_path: str) -> float:
        """Get video duration in seconds using ffprobe (cached per path).

        This runs while a slide is being built, i.e. on the display thread, so it is
        bounded by a short timeout and each file is probed at most once. On any
        failure the configured VIDEO_MAX_TIMER is used.
        """
        fallback = self.config.get('VIDEO_MAX_TIMER', 15)
        cache = self.__dict__.setdefault('_video_duration_cache', {})
        if video_path in cache:
            return cache[video_path]

        try:
            import shutil
            ffprobe_bin = shutil.which('ffprobe') or '/opt/homebrew/bin/ffprobe'
            cmd = [
                ffprobe_bin, '-v', 'quiet', '-print_format', 'json',
                '-show_format', video_path
            ]
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=self.FFPROBE_TIMEOUT_SECONDS)

            if result.returncode == 0:
                data = json.loads(result.stdout)
                duration = float(data['format']['duration'])
                cache[video_path] = duration
                self.logger.debug(f"Video duration for {os.path.basename(video_path)}: {duration}s")
                return duration

            self.logger.warning(f"Could not get duration for {video_path}: {result.stderr}")
        except Exception as e:
            self.logger.error(f"Error getting video duration for {video_path}: {e}")

        cache[video_path] = fallback  # don't re-probe (and re-stall) a file that failed
        return fallback

    def _calculate_slideshow_timer(self, photo_data) -> int:
        """Calculate slideshow timer duration for current slide composition."""
        try:
            # Check if this is a video
            if isinstance(photo_data, dict) and photo_data.get('path'):
                file_path = photo_data['path']
                if file_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.m4v')):
                    # Get actual video duration
                    video_duration = self._get_video_duration(file_path)
                    config_max = self.config.get('VIDEO_MAX_TIMER', 15)
                    
                    # Use minimum of video duration and config max
                    calculated_duration = min(int(video_duration), config_max)
                    self.logger.debug(f"Video slideshow timer: {calculated_duration}s (video: {video_duration}s, config: {config_max}s)")
                    return calculated_duration
            
            elif isinstance(photo_data, list):
                # Photo pair or list - check if any are videos
                for item in photo_data:
                    if isinstance(item, dict) and item.get('path'):
                        file_path = item['path']
                        if file_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv', '.m4v')):
                            # If any item in pair is video, treat as video
                            video_duration = self._get_video_duration(file_path)
                            config_max = self.config.get('VIDEO_MAX_TIMER', 15)
                            calculated_duration = min(int(video_duration), config_max)
                            self.logger.debug(f"Mixed content slideshow timer: {calculated_duration}s")
                            return calculated_duration
            
            # Default to photo slideshow interval for photos
            photo_duration = self.config.get('PHOTO_TIMER', 10)
            self.logger.debug(f"Photo slideshow timer: {photo_duration}s")
            return photo_duration
            
        except Exception as e:
            self.logger.error(f"Error calculating slideshow timer: {e}")
            return self.config.get('PHOTO_TIMER', 10)  # Safe fallback
    
    
    def start_slideshow(self) -> None:
        """Start the slideshow with automatic advancement."""
        try:
            # Check for new photos on startup
            self.photo_manager.check_and_load_new_photos()
            
            photo_count = self.photo_manager.get_photo_count()
            if photo_count == 0:
                self.logger.error("No photos available for slideshow")
                return
            
            self.logger.debug(f"Slideshow ready - {photo_count} photos loaded")
            self.is_running = True
            self.is_playing = True  # Set playing state to True when slideshow starts
            self.last_cache_check = time.time()
            
            # Start voice command service if available
            if self.voice_service.is_available():
                if self.voice_service.start_listening():
                    self.logger.debug("Voice commands enabled: say 'next', 'back', 'stop', or 'go'")
                else:
                    self.logger.warning("Voice commands failed to start")
            else:
                self.logger.debug("Voice service not available")
            
            # Display first slide using single entry point
            self.advance_slideshow(TriggerType.STARTUP, Direction.NEXT)
            
            # Start main event loop
            self.display_manager.start_event_loop(self._handle_key_event)
            
        except Exception as e:
            self.logger.error(f"Error starting slideshow: {e}")
            raise
    
    def stop(self) -> None:
        """Stop the slideshow and cleanup resources."""
        self.logger.info("Stopping slideshow...")
        
        # Log statistics summary
        self.logger.info(f"Session Summary: {self.stats_total_slides} slides displayed ({self.stats_photos_displayed} photos, {self.stats_videos_displayed} videos)")
        
        self.is_running = False
        self.is_playing = False

        if getattr(self, 'remote_server', None):
            self.remote_server.stop()
            self.remote_server = None

        # Stop voice commands FIRST to prevent new callbacks
        if hasattr(self, 'voice_service') and self.voice_service:
            self.voice_service.stop_listening_service()
        
        # Stop timers using new timer manager (fast shutdown - don't wait for threads)
        if self.current_timer_manager:
            self.current_timer_manager.cancel_all_timers(wait_for_threads=False)
            self.current_timer_manager = None
        
        # Stop display manager
        if hasattr(self.display_manager, 'stop'):
            self.display_manager.stop()

        self._finish_current_play()
        self._close_played_log()
    
    
    
    def _check_cache_refresh(self) -> None:
        """Check if it's time to refresh the photo cache and do so if needed."""
        try:
            self.photo_manager.maybe_start_daily_refresh()
        except Exception as e:
            self.logger.debug(f"Daily refresh trigger failed: {e}")
        current_time = time.time()
        if current_time - self.last_cache_check >= self.cache_refresh_interval:
            self.logger.debug("Checking for new photos (periodic cache refresh)")
            if self.photo_manager.check_and_load_new_photos():
                self.logger.debug("New photos detected and loaded during slideshow")
            self.last_cache_check = current_time
    
    def _get_current_slide(self) -> Optional[Dict[str, Any]]:
        """Get the current slide based on navigation state."""
        self._check_cache_refresh()
        
        photo_count = self.photo_manager.get_photo_count()
        if photo_count == 0:
            return None
        
        # Check if we're navigating through slide history
        if self.history_position >= 0 and self.history_position < len(self.slide_history):
            slide = self.slide_history[self.history_position]
            
            # Validate that the slide's photos still exist
            if self._validate_slide(slide):
                self.logger.debug(f"Retrieved slide from history position {self.history_position}, type: {slide['type']}")
                return slide
            else:
                self.logger.error(f"Slide at position {self.history_position} contains invalid photos, skipping")
                # Skip this invalid slide and try to move to next valid one
                return None
        
        # Generate new slide if no valid slide from history
        return self._create_new_slide()
    
    def _validate_slide(self, slide: Dict[str, Any]) -> bool:
        """Validate that a slide's photos still exist and are accessible."""
        try:
            for photo_index in slide.get('photo_indices', []):
                photo = self.photo_manager.get_photo_by_index(photo_index)
                if not photo:
                    return False
                if self.photo_manager.is_excluded(photo):
                    return False
            return True
        except Exception as e:
            self.logger.error(f"[SLIDE-VALIDATION] Error validating slide: {e}")
            return False
    
    def _create_new_slide(self) -> Optional[Dict[str, Any]]:
        """Create a new slide from a random photo or video."""
        self.logger.debug(f"Creating new slide, video_test_mode: {self.config.get('video_test_mode', False)}")
        
        # Check if video test mode is enabled first to avoid photo flash
        if self.config.get('video_test_mode', False):
            test_video = self._get_test_video_if_applicable()
            if test_video:
                self.logger.debug(f"Using test video: {test_video.get('filename', 'unknown')}")
                return self._create_slide_from_video(test_video, 0)
        
        # Normal slide creation logic
        photo, photo_index = self._get_random_photo()
        if not photo:
            return None
        
        # Determine if this is a video or photo and create appropriate slide
        if self._is_video_content(photo):
            self.logger.debug(f"Random selection was video: {photo.get('filename', 'unknown')}")
            # Use the cached video directly (respects same filter as photos)
            return self._create_slide_from_video(photo, photo_index)
        else:
            return self._create_slide_from_photo(photo, photo_index)
    
    # ========================================
    # SLIDE DISPLAY - Single responsibility
    # ========================================
    
    def _display_slide_with_timer(self, slide: Dict[str, Any]) -> bool:
        """
        Display a slide and set up its timer.
        
        This method handles ALL display responsibilities:
        - Slide display (photos, videos, pairs)
        - Timer setup and starting
        - History management
        - State updates
        
        Args:
            slide: The slide dictionary to display
            
        Returns:
            bool: True if display was successful
        """
        try:
            if not slide:
                self.logger.error("[DISPLAY] No slide provided")
                return False
            
            # CRITICAL: Clean up ALL previous timers BEFORE displaying new slide
            # This ensures no residual timer state from pause/resume cycles
            self._cleanup_previous_slide_timers()
            
            # Capture the slide ID BEFORE updating current_slide (for race condition check later)
            incoming_slide_id = slide.get('slide_id')
            
            # The previous slide is leaving the screen: close its play record
            self._finish_current_play()

            # Update current slide state
            self.current_slide = slide
            self.slideshow_timer = slide['slide_timer']
            
            # Display the slide content (photos/videos)
            self._slide_failures = []
            result = self._display_slide_content(slide)
            self._record_outcome_safely(slide, bool(result))
            slide_type = slide.get('type', 'unknown')
            self.logger.debug(f"[DISPLAY] Displayed {slide_type} slide: success={result}")
            
            # CRITICAL: If display failed (especially for videos), skip to next slide
            if not result:
                # advance_slideshow() skips to the next slide; don't also schedule an advance
                # here or one bad slide would be skipped twice.
                self.logger.error(f"[DISPLAY] Failed to display {slide_type} slide")
                return False
            
            # Add to history if it's a new slide (not from history navigation)
            if self.history_position == -1:
                self._add_slide_to_history(slide)
            
            # Track statistics
            self.stats_total_slides += 1
            self.health.note_advance()

            # Prefetch iCloud content for upcoming slides in background
            self._prefetch_upcoming_content()

            # Timer creation - Check we're still on this slide (prevents race condition with async video display)
            # Use the captured incoming_slide_id from before current_slide was updated
            current_slide_id = self.current_slide.get('slide_id') if self.current_slide else None
            
            if incoming_slide_id and current_slide_id and incoming_slide_id != current_slide_id:
                self.logger.info(f"[TIMER-MGR-CHECK] Skipping timer creation - slide changed")
                return True
            
            # Timer creation - NEW: Always create timer manager regardless of pause state
            self._create_slide_timer_manager(slide)
            
            # Start timer only if playing and not video (videos start their own timers)
            if self.is_playing and slide_type != 'video':
                # Photos display immediately, start timer now
                self._start_timer_manager()
            elif slide_type == 'video':
                # Video will start timer when ready (handled by video display manager)
                self.logger.debug(f"[TIMER-MGR] Video slide - timer will start when ready")
            else:
                # Slideshow is paused - timer manager created but not started
                self.logger.info(f"[TIMER-MGR] Timer manager created but not started - paused")
            return True
            
        except (OSError, MemoryError) as e:
            self.logger.error(f"[DISPLAY] Error displaying slide: {e}")
            return False
        except Exception as e:
            self.logger.error(f"[DISPLAY] Unexpected error displaying slide: {e}")
            return False
    
    # ---- play log / photo health -----------------------------------------------------------
    def _record_outcome_safely(self, slide: Dict[str, Any], ok: bool) -> None:
        """A bug in the bookkeeping must never turn a displayed slide into a failure."""
        try:
            self._record_outcome(slide, ok)
        except Exception as e:
            self.logger.error(f"[HEALTH] Could not record slide outcome: {e}")

    @staticmethod
    def _slide_kind(slide: Dict[str, Any]) -> str:
        t = slide.get('type')
        return 'video' if t == 'video' else 'pair' if t == 'portrait_pair' else 'photo'

    def _record_outcome(self, slide: Dict[str, Any], ok: bool) -> None:
        health = self.photo_manager.photo_health
        log = getattr(self.photo_manager, 'played_log', None)
        if ok:
            self._retry_step = 0
            self._retry_advance_at = None
            kind = self._slide_kind(slide)
            plays = []
            for photo in slide.get('photos') or []:
                if not isinstance(photo, dict) or not photo.get('uuid'):
                    continue
                health.note_success(photo['uuid'], photo.get('filename', ''))
                if log is not None:
                    pid = log.record_play(photo['uuid'], photo.get('filename', ''), kind, 'shown')
                    plays.append((pid, time.monotonic()))
            self._current_plays = plays
            return
        now = time.monotonic()
        for photo, reason, err in list(self._slide_failures):
            uuid = photo.get('uuid') if isinstance(photo, dict) else None
            if not uuid:
                continue
            filename = photo.get('filename', '')
            before = health.total_fails(uuid)
            health.note_failure(uuid, filename, reason, err)
            struck = health.total_fails(uuid) > before
            if not struck:
                # Not a strike (outage, cooldown, neutral reason): log at most one row per
                # reason per few minutes so an outage cannot flood the log.
                if not hasattr(self, '_last_neutral_row'):
                    self._last_neutral_row = {}
                last = self._last_neutral_row.get(reason)
                if last is not None and now - last < self.NEUTRAL_ROW_INTERVAL:
                    continue
                if reason not in NEUTRAL_REASONS:
                    continue            # an un-struck real failure is a retry of a known one
                self._last_neutral_row[reason] = now
            if log is not None:
                log.record_play(uuid, filename, self._slide_kind(slide), reason, error=str(err)[:300])

    def _finish_current_play(self) -> None:
        """Record how long the slide on screen was shown. Idempotent."""
        plays, self._current_plays = self._current_plays, []
        log = getattr(self.photo_manager, 'played_log', None)
        if not plays or log is None:
            return
        now = time.monotonic()
        for pid, started in plays:
            try:
                log.set_seconds(pid, max(0.0, min(3600.0, now - started)))
            except Exception as e:
                self.logger.debug(f"set_seconds failed: {e}")

    def _close_played_log(self) -> None:
        log = getattr(self.photo_manager, 'played_log', None)
        if log is None:
            return
        try:
            log.flush(1.0)
            log.close()
        except Exception as e:
            self.logger.debug(f"Closing play log failed: {e}")

    def _note_display_exception(self, slide: Dict[str, Any], e: BaseException) -> None:
        photos = [p for p in (slide.get('photos') or []) if isinstance(p, dict)]
        reason = 'memory' if isinstance(e, MemoryError) else 'display_error'
        self._slide_failures = [(photos[0] if photos else {}, reason, f"{type(e).__name__}: {e}")]

    def _display_slide_content(self, slide: Dict[str, Any]) -> bool:
        """Display the actual slide content (photos/videos)."""
        slide_type = slide['type']
        
        try:
            if slide_type == 'portrait_pair':
                return self._display_portrait_pair_content(slide)
            elif slide_type == 'video':
                return self._display_video_content(slide)
            elif slide_type in ['landscape', 'single_portrait']:
                return self._display_single_photo_content(slide)
            else:
                self.logger.error(f"[DISPLAY] Unknown slide type: {slide_type}")
                return False
        except Exception as e:
            self.logger.error(f"[DISPLAY] Error displaying {slide_type} content: {e}")
            self._note_display_exception(slide, e)
            return False
    
    # REMOVED: _start_slide_timer - replaced by _start_slide_timer_new (SlideTimerManager)
    # This legacy method was causing double timers and timing conflicts
    
    # NEW TIMER MANAGER METHODS
    # ========================================
    
    def _cleanup_previous_slide_timers(self) -> None:
        """Clean up all timers from previous slide before starting new one."""
        self.logger.debug("Cleaning up previous slide timers")
        
        if self.current_timer_manager:
            # Cancel all timers (this includes join() which will wait)
            self.current_timer_manager.cancel_all_timers()
            self.current_timer_manager = None
        
        # Clear any advancement flags
        self.timer_advance_requested = False
        
        # Clear any paused timing state to ensure clean slate
        self.paused_remaining_time = None
    
    def _create_slide_timer_manager(self, slide: Dict[str, Any]) -> None:
        """Create timer manager for slide (always called regardless of pause state)."""
        # Create new timer manager for this slide (cleanup already done in _display_slide_with_timer)
        self.current_timer_manager = SlideTimerManager(self, self.logger)
        
        slide_timer = slide.get('slide_timer', 10)  # Default 10 seconds
        slide_type = slide.get('type', 'unknown')
        
        self.logger.debug(f"Created timer manager for {slide_type} slide ({slide_timer}s)")
        
        # Store slide info for potential timer start
        self._pending_slide_timer = slide_timer
        self._pending_slide_type = slide_type
    
    def _start_timer_manager(self) -> None:
        """Start the timer manager (only called when slideshow is playing)."""
        if self.current_timer_manager and hasattr(self, '_pending_slide_timer'):
            slide_timer = self._pending_slide_timer
            slide_type = self._pending_slide_type
            
            self.current_timer_manager.start_slide_timing(slide_timer, slide_type)
            
            # Clean up pending info
            delattr(self, '_pending_slide_timer')
            delattr(self, '_pending_slide_type')
        else:
            self.logger.warning(f"Cannot start timer - no manager or pending info")
    
    def _start_slide_timer_new(self, slide: Dict[str, Any]) -> None:
        """Legacy method - now routes to split create/start approach."""
        self._create_slide_timer_manager(slide)
        if self.is_playing:
            self._start_timer_manager()
    
    def _pause_timer_new(self) -> None:
        """Pause timer using new SlideTimerManager (replaces _pause_timer)."""
        if self.current_slide and self.current_slide.get('type') == 'video':
            # Video slides have no photo timer: the display manager pauses/resumes the video
            # itself (tick_video) and reports completion through its callback.
            self.paused_remaining_time = None
            return
        if self.current_timer_manager:
            remaining_time = self.current_timer_manager.pause_timing()
            if remaining_time is None:
                # Manager was never started (slide created while paused) or was already
                # paused. For photos, None makes resume start the slide's full timer.
                # Videos have no photo timer: keep the long-standing behaviour of
                # advancing when resumed (0 => expired).
                is_video = bool(self.current_slide and self.current_slide.get('type') == 'video')
                remaining_time = 0.0 if is_video else None
            self.paused_remaining_time = remaining_time
            if remaining_time is None:
                self.logger.debug("Timer paused before it started; full timer will run on resume")
            else:
                self.logger.debug(f"Timer paused with {remaining_time:.1f}s remaining")
        else:
            self.logger.warning(f"No timer manager to pause")
            self.paused_remaining_time = 5.0  # Fallback
    
    def _resume_timer_new(self) -> None:
        """Resume timer using new SlideTimerManager (replaces _resume_timer)."""
        if self.current_slide and self.current_slide.get('type') == 'video':
            return                    # the video itself resumes (see _pause_timer_new)
        if self.current_timer_manager and self.paused_remaining_time is not None:
            # Resume existing paused timer
            slide_type = self.current_slide.get('type', 'unknown') if self.current_slide else 'unknown'
            self.logger.debug(f"Resuming timer with {self.paused_remaining_time:.1f}s remaining")
            self.current_timer_manager.resume_timing(self.paused_remaining_time, slide_type)
            self.paused_remaining_time = None
        elif self.current_timer_manager and hasattr(self, '_pending_slide_timer'):
            # Timer manager exists but was never started (created during pause) - start it now
            # Use current slide info, not stale pending info
            if self.current_slide:
                current_slide_type = self.current_slide.get('type', 'unknown')
                current_slide_timer = self.current_slide.get('slide_timer', 10)
                self.logger.debug(f"Starting timer for current slide: {current_slide_type} ({current_slide_timer}s)")
                self.current_timer_manager.start_slide_timing(current_slide_timer, current_slide_type)
                # Clean up pending info
                if hasattr(self, '_pending_slide_timer'):
                    delattr(self, '_pending_slide_timer')
                if hasattr(self, '_pending_slide_type'):
                    delattr(self, '_pending_slide_type')
            else:
                self.logger.warning(f"No current slide available for resume")
                self._start_timer_manager()
        else:
            self.logger.warning(f"Cannot resume timer - missing manager or timing info")
    
    def start_video_timer(self, slide: Dict[str, Any]) -> None:
        """Video timer start - NOT NEEDED since video completion callback handles advancement."""
        if not self.is_playing or not slide:
            self.logger.warning(f"Video not playing or no slide data")
    
    def _schedule_advancement_on_main_thread(self) -> None:
        """Schedule slideshow advancement on the main thread to avoid macOS threading issues."""
        try:
            # Pygame version - set flag for main event loop to check
            # This avoids calling pygame operations from background threads
            self.timer_advance_requested = True
            self.logger.debug("[TIMER] Set timer_advance_requested flag for main thread processing")
        except Exception as e:
            self.logger.error(f"[TIMER] Error scheduling advancement: {e}")
            # Fallback: set flag
            self.timer_advance_requested = True
    
    # Legacy method for compatibility during transition
    def _display_slide(self, slide: Optional[Dict[str, Any]]) -> None:
        """Legacy method - now routes to unified display method."""
        if slide:
            self._display_slide_with_timer(slide)
    
    def _display_portrait_pair_content(self, slide: Dict[str, Any]) -> bool:
        """Display portrait pair content only (no timer logic)."""
        try:
            photos = slide['photos']
            location_string = slide['location_string']
            slideshow_timer = slide['slide_timer']
            
            self.current_photo_pair = photos
            self.logger.debug(f"Displaying portrait pair: {photos[0].get('filename', 'Unknown')}, {photos[1].get('filename', 'Unknown')}")

            # Export images from iCloud if needed
            for photo in photos:
                if photo.get('media_type') == 'image' and self.photo_manager.export_backed(photo):
                    self.photo_manager.export_image_if_needed(photo)

            # Slide ID already assigned during slide creation

            # Display the photo pair
            shown = bool(self.display_manager.display_photo(photos, location_string, slideshow_timer))
            self._slide_failures = list(getattr(self.display_manager, 'last_display_failures', []) or [])
            if not shown:
                return False

            # Track statistics - portrait pair counts as 2 photos
            self.stats_photos_displayed += 2
            return True
            
        except Exception as e:
            self.logger.error(f"Error displaying portrait pair: {e}")
            self._note_display_exception(slide, e)
            return False
    
    # REMOVED: _display_slide_portrait_pair - dead code, replaced by _display_slide_with_timer()
    
    def _display_single_photo_content(self, slide: Dict[str, Any]) -> bool:
        """Display single photo content only (no timer logic)."""
        try:
            photo = slide['photos'][0]
            location_string = slide['location_string']
            slideshow_timer = slide['slide_timer']
            
            self.current_photo_pair = photo
            self.logger.debug(f"Displaying single photo: {photo.get('filename', 'Unknown')}")

            # Export image from iCloud if needed
            if photo.get('media_type') == 'image' and self.photo_manager.export_backed(photo):
                self.photo_manager.export_image_if_needed(photo)

            # Slide ID already assigned during slide creation

            # Display the photo
            shown = bool(self.display_manager.display_photo(photo, location_string, slideshow_timer))
            self._slide_failures = list(getattr(self.display_manager, 'last_display_failures', []) or [])
            if not shown:
                return False

            # Track statistics - single photo
            self.stats_photos_displayed += 1
            return True
            
        except Exception as e:
            self.logger.error(f"Error displaying single photo: {e}")
            self._note_display_exception(slide, e)
            return False
    
    # REMOVED: _display_slide_single_photo - dead code, replaced by _display_slide_with_timer()
    
    def _display_video_content(self, slide: Dict[str, Any]) -> bool:
        """Display video content only (no timer logic)."""
        try:
            video = slide['photos'][0]  # Videos are stored in photos array for consistency
            location_string = slide['location_string']
            slideshow_timer = slide['slide_timer']
            
            self.current_photo_pair = video
            self.logger.debug(f"Displaying video: {video.get('filename', 'Unknown')}")
            
            # Slide ID already assigned during slide creation
            slide_id = slide.get('slide_id', 'UNKNOWN')
            
            # Display the video using existing video display logic
            video_path = video.get('path')
            
            # Handle videos that need to be exported from Apple Photos
            if (not video_path or not os.path.exists(video_path)) and self.photo_manager.export_backed(video):
                self.logger.debug(f"Video needs export, calling photo_manager._export_video_temporarily")
                video_path = self.photo_manager._export_video_temporarily(video)
                if video_path:
                    self.logger.debug(f"Successfully exported video to: {video_path}")
                    # Update the video data with the exported path
                    video['path'] = video_path
                    video['needs_export'] = False
                else:
                    self.logger.error(f"Failed to export video: {video.get('filename', 'unknown')}")
                    self.logger.error(f"Video data for debugging: {video}")
                    self._slide_failures = [(video, 'export_failed', 'video export failed')]
                    return False
            
            if video_path:
                # Skip immediately if file isn't on disk (iCloud-optimized / offline)
                if not os.path.exists(video_path):
                    self.logger.warning(f"Video file not on disk, skipping: {os.path.basename(video_path)}")
                    reason = 'transient' if mount_vanished(video_path) else 'file_missing'
                    self._slide_failures = [(video, reason, f"not on disk: {os.path.basename(video_path)}")]
                    return False

                video_index = slide.get('photo_indices', [0])[0]
                total_count = self.photo_manager.get_photo_count()
                overlays = self._create_video_overlays(video, video_index, total_count, location_string)
                display_duration = slideshow_timer
                
                # Create completion callback to handle video completion
                def video_completion_callback():
                    self.logger.debug(f"Video completed - advancing to next slide")
                    # Videos don't use timer managers - advance directly
                    self._schedule_advancement_on_main_thread()
                
                success = self.display_manager.display_video(video_path, overlays, display_duration, video_completion_callback, video)
                
                if success:
                    self.logger.debug(f"Successfully displayed video: {video_path}")
                    # Track statistics - video displayed
                    self.stats_videos_displayed += 1
                    return True
                else:
                    self.logger.error(f"Failed to display video: {video_path}")
                    self._slide_failures = (list(getattr(self.display_manager, 'last_display_failures', []) or [])
                                            or [(video, 'video_failed', 'display_video returned False')])
                    return False
            else:
                self.logger.error("Video path not found in slide")
                self._slide_failures = [(video, 'file_missing', 'no video path')]
                return False
                
        except Exception as e:
            self.logger.error(f"Error displaying video: {e}")
            self._note_display_exception(slide, e)
            return False
    
    # REMOVED: _display_slide_video - dead code, replaced by _display_slide_with_timer()
    
    
    # REMOVED: _display_current_photo - dead code, replaced by _display_slide_with_timer()
    
    # REMOVED: _display_next_photo - dead code, replaced by advance_slideshow()
    
    # REMOVED: _get_next_photo - dead code, replaced by _determine_next_slide()
    
    # REMOVED: _get_photo_from_history - dead code, replaced by slide-based history in _determine_next_slide()
    
    # REMOVED: _handle_history_photo_pair - dead code, replaced by slide-based history
    
    def _get_random_photo(self) -> tuple[Optional[Dict[str, Any]], Optional[int]]:
        """Generate a new random photo."""
        # Video test mode logic moved to _create_new_slide() to avoid photo flash

        # Use the photo chosen (and prefetched) while the previous slide was showing.
        candidate = getattr(self, '_next_candidate', None)
        self._next_candidate = None
        if candidate:
            cand_index, cand_uuid = candidate
            cand_photo = self.photo_manager.get_photo_by_index(cand_index)
            if (cand_photo and cand_photo.get('uuid') == cand_uuid
                    and not self.photo_manager.is_excluded(cand_photo)):
                return cand_photo, cand_index

        attempts = 0
        while attempts < 10:
            photo_index = self.photo_manager.get_random_photo_index()
            candidate_photo = self.photo_manager.get_photo_by_index(photo_index)

            if candidate_photo:
                return candidate_photo, photo_index
            attempts += 1

        return None, None

    def _get_random_photo_only(self) -> tuple[Optional[Dict[str, Any]], Optional[int]]:
        """Generate a random photo (excluding videos)."""
        attempts = 0
        while attempts < 20:  # More attempts since we're filtering out videos
            photo_index = self.photo_manager.get_random_photo_index()
            candidate_photo = self.photo_manager.get_photo_by_index(photo_index)
            
            if candidate_photo and not self._is_video_content(candidate_photo):
                return candidate_photo, photo_index
            attempts += 1
        
        return None, None
    
    def _get_filtered_video(self) -> Optional[Dict[str, Any]]:
        """Get a random video from the already-filtered photo cache.

        This respects the same FILTER_PEOPLE/PLACES/KEYWORD and album settings
        as regular photos, since the cache was built by photo_manager's filter logic.
        """
        try:
            if not self.photo_manager.photos_cache:
                self.logger.warning("No photos cache available for video selection")
                return None

            # Find videos in the already-filtered cache
            import random
            candidate_videos = [
                p for p in self.photo_manager.photos_cache
                if p.get('media_type') == 'video' and not self.photo_manager.is_excluded(p)
            ]

            if not candidate_videos:
                self.logger.debug("No videos found in filtered photo cache")
                return None

            selected = random.choice(candidate_videos)
            self.logger.debug(f"Selected video from cache: {selected.get('filename', 'unknown')} "
                            f"({len(candidate_videos)} candidates)")
            return selected

        except Exception as e:
            self.logger.error(f"Error getting filtered video: {e}")
            return None
    
    def _get_test_video_if_applicable(self) -> Optional[Dict[str, Any]]:
        """Get real video from Apple Photos for video test mode if applicable."""
        if not self.config.get('video_test_mode', False):
            return None
        
        # Initialize slide count if not set
        if not hasattr(self, 'slide_count'):
            self.slide_count = 0
        
        # Increment slide count for this new slide
        self.slide_count += 1
        
        self.logger.debug(f"Checking slide {self.slide_count} for real video from Apple Photos")
        
        if self.slide_count == 2 or self.slide_count == 5:
            # Get filtered video for slides 2 and 5 using unified method
            self.logger.debug(f"Getting filtered video for slide {self.slide_count}")
            return self._get_filtered_video()
        
        self.logger.debug(f"No test video for slide {self.slide_count}")
        return None
    
    # REMOVED: _get_real_video_for_test - replaced by unified _get_filtered_video method
    
    # REMOVED: _create_test_video_dict - replaced by _get_filtered_video using Apple Photos
    
    # REMOVED: _handle_photo_display - dead code, replaced by _create_slide_from_photo()
    
    # REMOVED: _handle_portrait_photo_display - dead code, replaced by _create_slide_from_photo()
    
    # REMOVED: _display_photo_pair - dead code, replaced by _display_portrait_pair_content()

    # REMOVED: _display_single_photo - dead code, replaced by _display_single_photo_content()
    
    def _is_video_content(self, content: Dict[str, Any]) -> bool:
        """Check if content is a video file."""
        if not self.display_manager.is_video_supported():
            return False
        
        # Check media_type first (most reliable for Apple Photos)
        if content.get('media_type') == 'video':
            return True
        
        # Fallback to file extension check
        file_path = content.get('path') or content.get('filename', '')
        if file_path:
            return self.photo_manager.video_manager and self.photo_manager.video_manager.is_video_file(file_path)
        
        return False
    
    # Old duplicate method removed - using new unified _display_video_content method above
    
    # REMOVED: _display_photo_content - dead code, replaced by _display_single_photo_content()
    
    def _create_video_overlays(self, video: Dict[str, Any], video_index: int, total_count: int, location_string: str) -> List[Dict[str, Any]]:
        """Create overlay information for video display (matching photo overlay format)."""
        overlays = []
        self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Creating overlays for video: {video.get('filename', 'unknown')}")
        self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Video date_taken: {video.get('date_taken')}")
        self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Location string: {location_string}")
        
        # Add date overlay if available and enabled (same as photos)
        if self.config.get('show_date_overlay', True) and video.get('date_taken'):
            date_str = video['date_taken'].strftime('%d-%b-%y')
            overlays.append({
                'type': 'date',
                'text': date_str,
                'position': 'bottom_right',  # date: bottom-right corner
                'highlight': bool(self.config.get('ANNIVERSARY_HIGHLIGHT', True)
                                  and is_anniversary(video, datetime.now())),
            })
            self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Added date overlay: {date_str}")
        else:
            self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Date overlay disabled or no date_taken available")
        
        # Add location overlay if available and enabled (same as photos)
        if self.config.get('show_location_overlay', True) and location_string:
            overlays.append({
                'type': 'location',
                'text': location_string,
                'position': 'top_center'  # location: top-center
            })
            self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Added location overlay: {location_string}")
        else:
            self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Location overlay disabled or no location available")
        
        # Add filename overlay if enabled
        if self.show_filename:
            overlays.append({
                'type': 'filename',
                'text': video.get('filename', 'Unknown Video'),
                'position': 'bottom_left'
            })
        
        # Add video info overlay
        overlays.append({
            'type': 'video_info',
            'text': f"Video {video_index+1}/{total_count}",
            'position': 'top_left'
        })
        
        self.logger.debug(f"[VIDEO-OVERLAY-CREATE] Created {len(overlays)} total overlays: {[o['type'] for o in overlays]}")
        return overlays
    
    def pause_video(self) -> None:
        """Pause video playback if currently playing."""
        if self.display_manager.is_video_playing():
            self.display_manager.pause_video()
            self.logger.info("Video paused")
    
    def resume_video(self) -> None:
        """Resume video playback if paused."""
        if self.display_manager.is_video_supported():
            self.display_manager.resume_video()
            self.logger.info("Video resumed")
    
    def stop_video(self) -> None:
        """Stop video playback."""
        if self.display_manager.is_video_supported():
            self.display_manager.stop_video()
            self.logger.info("Video stopped")
    
    def _get_location_string(self, photo: Dict[str, Any]) -> Optional[str]:
        """Get location string from photo GPS coordinates if available."""
        if 'gps_coordinates' not in photo:
            return None
        
        coords = photo['gps_coordinates']
        return self.location_service.get_location_string(
            coords['latitude'], coords['longitude']
        )

    def _find_pairing_partner(self, first_photo: Dict[str, Any], first_photo_index: int) -> (Optional[Dict[str, Any]], Optional[int]):
        """Find a portrait partner for a portrait photo.

        Only still images are ever paired. Videos always play standalone, so neither
        the first photo nor the partner may be a video or live photo.
        """
        if first_photo.get('media_type', 'image') != 'image':
            return None, None

        # Try to find a partner image for 10 attempts
        for _ in range(10):
            partner_index = self.photo_manager.get_random_portrait_image_index()
            if partner_index is None or partner_index == first_photo_index:
                continue
            partner_photo = self.photo_manager.get_photo_by_index(partner_index)
            if partner_photo and partner_photo.get('media_type') == 'image':
                return partner_photo, partner_index

        return None, None

    def _update_recent_photos(self, photos) -> None:
        """Update the list of recently displayed photos to avoid repetition."""
        if isinstance(photos, list):
            for photo in photos:
                if photo and 'uuid' in photo:
                    self.recent_photos.append(photo['uuid'])
        elif photos and 'uuid' in photos:
            self.recent_photos.append(photos['uuid'])
        
        # Keep only the most recent photos
        if len(self.recent_photos) > self.max_recent:
            self.recent_photos = self.recent_photos[-self.max_recent:]
    
    def _create_slide_from_photo(self, photo: Dict[str, Any], photo_index: int) -> Dict[str, Any]:
        """Create a slide from a photo, handling portrait pairing."""
        photo_count = self.photo_manager.get_photo_count()
        
        # Generate slide ID
        self.current_slide_id += 1
        slide_id = self.current_slide_id
        
        # Check if portrait pairing is enabled and this is a portrait photo
        if (self.config.get('PORTRAIT_PHOTO_PAIRING', True) and photo.get('orientation') == 'portrait'):
            second_photo, second_photo_index = self._find_pairing_partner(photo, photo_index)
            
            if second_photo:
                # Create portrait pair slide
                photo_pair = [photo, second_photo]
                slideshow_timer = self._calculate_slideshow_timer(photo_pair)
                location_string = self._get_location_string(photo)
                
                slide = {
                    'type': 'portrait_pair',
                    'photos': photo_pair,
                    'slide_timer': slideshow_timer,
                    'location_string': location_string,
                    'photo_indices': [photo_index, second_photo_index],
                    'slide_id': slide_id
                }
                
                self.logger.debug(f"Created portrait pair slide: {photo.get('filename', 'Unknown')}, {second_photo.get('filename', 'Unknown')} ({photo_index+1}, {second_photo_index+1} of {photo_count})")
                return slide
        
        # Create single photo slide (landscape or single portrait)
        slideshow_timer = self._calculate_slideshow_timer([photo])
        location_string = self._get_location_string(photo)
        
        slide = {
            'type': 'landscape' if photo.get('orientation') != 'portrait' else 'single_portrait',
            'photos': [photo],
            'slide_timer': slideshow_timer,
            'location_string': location_string,
            'photo_indices': [photo_index],
            'slide_id': slide_id
        }
        
        self.logger.debug(f"Created single photo slide: {photo.get('filename', 'Unknown')} ({photo_index+1} of {photo_count})")
        return slide
    
    def _create_slide_from_video(self, video: Dict[str, Any], video_index: int) -> Dict[str, Any]:
        """Create a slide from a video."""
        video_count = self.photo_manager.get_photo_count()
        
        # Generate slide ID
        self.current_slide_id += 1
        slide_id = self.current_slide_id
        
        # Calculate video duration and timer
        slideshow_timer = self._calculate_slideshow_timer([video])
        location_string = self._get_location_string(video)
        
        slide = {
            'type': 'video',
            'photos': [video],  # Keep consistent naming even for videos
            'slide_timer': slideshow_timer,
            'location_string': location_string,
            'photo_indices': [video_index],
            'slide_id': slide_id
        }
        
        self.logger.debug(f"Created video slide: {video.get('filename', 'Unknown')} ({video_index+1} of {video_count})")
        return slide
    
    def _prefetch_upcoming_content(self) -> None:
        """Choose the next random photo now and prefetch its iCloud content.

        The chosen photo is remembered in _next_candidate and used by
        _get_random_photo(), so the prefetch warms exactly what is shown next.
        """
        try:
            if self.photo_manager.get_photo_count() == 0:
                return
            idx = self.photo_manager.get_random_photo_index()
            photo = self.photo_manager.get_photo_by_index(idx)
            if photo:
                self._next_candidate = (idx, photo.get('uuid'))
                self.photo_manager.prefetch_upcoming_content([photo], count=1)
        except Exception as e:
            self.logger.debug(f"Prefetch error (non-critical): {e}")

    def _add_slide_to_history(self, slide: Dict[str, Any]) -> None:
        """Add slide to the history cache."""
        # If we're not at the end of history, truncate everything after current position
        if self.history_position >= 0 and self.history_position < len(self.slide_history) - 1:
            self.slide_history = self.slide_history[:self.history_position + 1]
        
        # Add new slide to history
        self.slide_history.append(slide)
        
        # Keep history within size limit
        if len(self.slide_history) > self.max_history:
            self.slide_history = self.slide_history[-self.max_history:]
        
        # Reset history position to indicate we're at the current slide
        self.history_position = -1
        
        self.logger.debug(f"Added slide to history. History length: {len(self.slide_history)}, type: {slide['type']}")
    
    # REMOVED: _add_to_history - dead code, replaced by _add_slide_to_history()
    
    def _navigate_to_random(self) -> None:
        """Navigate to a new random slide (exit history mode)."""
        self.history_position = -1
        self.logger.debug("Navigating to new random slide")
    
    def _navigate_previous(self) -> bool:
        """Navigate to previous slide in history. Returns True if navigation was successful."""
        if not self.slide_history:
            self.logger.debug("No slide history available - cannot go back")
            return False
        
        # If we're at the current slide, start from the one before the last item in history
        if self.history_position == -1:
            # Need at least two slides in history to go back
            if len(self.slide_history) < 2:
                self.logger.debug("Need at least 2 slides in history to go back")
                return False
            self.history_position = len(self.slide_history) - 2
            self.logger.debug(f"Moving to slide history position {self.history_position}")
        # Otherwise, move back in history
        elif self.history_position > 0:
            self.history_position -= 1
            self.logger.debug(f"Moving back to slide history position {self.history_position}")
        else:
            # Already at the oldest slide in history
            self.logger.debug("Already at oldest slide in history")
            return False
        
        self.logger.debug(f"Successfully navigated to slide history position {self.history_position}")
        return True
    
    def _navigate_next(self) -> None:
        """Navigate to next slide (forward in history or new random slide)."""
        if self.history_position >= 0:
            # We're in history navigation mode
            if self.history_position < len(self.slide_history) - 1:
                # Move forward in history
                self.history_position += 1
                self.logger.debug(f"Moving forward to slide history position {self.history_position}")
            else:
                # At the end of history, generate new slide
                self.history_position = -1
                self.logger.debug("At end of slide history, will generate new slide")
        else:
            # Normal mode, generate new slide (history_position stays at -1)
            pass
    
    def _handle_key_event(self, event) -> None:
        """Handle keyboard input."""
        try:
            key = event.keysym.lower()
            current_time = time.time()

            if getattr(self, 'is_asleep', False):
                self.wake(manual=True)       # any key wakes a sleeping frame
                return
            
            self.logger.debug(f"Key pressed: {key}")
            
            if key == 'escape':
                self._stop_slideshow()
            elif key == 'space':
                self.toggle_pause()  # Use same method as voice commands
            elif key == 'left':
                self.previous_photo()  # Use same method as voice commands
            elif key == 'right':
                self.next_photo()  # Use same method as voice commands
            elif key == 'shift_l' or key == 'shift_r':
                self._toggle_filename_display()
            elif key == 'x':
                self.block_current_slide()       # never show this photo again
            elif key == 'u':
                self.undo_last_block()
            elif key == 'h':
                self.toggle_health_overlay()
            
        except Exception as e:
            self.logger.error(f"Error handling key event: {e}")
    
    # REMOVED: _handle_mouse_event - dead code, not called anywhere
    
    def _toggle_play_pause(self) -> None:
        """Toggle slideshow play/pause state."""
        # Block input during state transition to prevent GPU crashes
        if hasattr(self, 'block_input'):
            action = "resume" if not self.is_playing else "pause"
            self.block_input(f"pause/resume transition ({action})")
        
        self.is_playing = not self.is_playing
        self.is_paused = not self.is_playing
        if self.is_playing:
            self.logger.debug("Slideshow resumed")
            # IMPORTANT: Resume the current slide, don't advance to next
            
            # Clear STOPPED overlay when resuming
            if hasattr(self, 'display_manager') and self.display_manager:
                self.display_manager.clear_stopped_overlay()
            
            # Re-display current slide after clearing overlay
            if self.current_slide:
                # Use self.current_slide directly - DON'T call _get_current_slide() as it may create new slides
                slide = self.current_slide
                # Re-display the current slide without creating a new one
                slide_type = slide.get('type', 'unknown')
                if slide_type in ['portrait_pair', 'single_portrait', 'single_landscape']:
                    # For photos, re-display using display manager
                    photo_data = slide.get('photo_data') or slide.get('photos') or slide.get('images')
                    location_string = slide.get('location_string', '')
                    slideshow_timer = slide.get('slide_timer', 10)
                    
                    if photo_data and hasattr(self, 'display_manager'):
                        try:
                            # Export images from iCloud if needed
                            if isinstance(photo_data, list):
                                for photo in photo_data:
                                    if photo.get('media_type') == 'image' and self.photo_manager.export_backed(photo):
                                        self.photo_manager.export_image_if_needed(photo)
                            elif isinstance(photo_data, dict):
                                if photo_data.get('media_type') == 'image' and self.photo_manager.export_backed(photo_data):
                                    self.photo_manager.export_image_if_needed(photo_data)

                            # Re-draw of a slide already counted/logged: the result is
                            # intentionally ignored (no play or strike for a resume).
                            self.display_manager.display_photo(photo_data, location_string, slideshow_timer)
                        except Exception as e:
                            self.logger.error(f"Error re-displaying photo after resume: {e}")
                    else:
                        self.logger.warning(f"Cannot re-display photo - missing data or display manager")
                    # For videos, let the video loop handle re-display
            
            # Restart timer with preserved remaining time for CURRENT slide
            self._resume_timer_new()  # NEW: Use timer manager
            
            # Unblock input after resume completes
            if hasattr(self, 'unblock_input'):
                self.unblock_input()
        else:
            self.logger.debug("Slideshow paused")
            # Show STOPPED overlay when pausing
            if hasattr(self, 'display_manager') and self.display_manager:
                self.display_manager.show_stopped_overlay()
            # Pause timer and preserve remaining time
            self._pause_timer_new()  # NEW: Use timer manager
            
            # Unblock input after pause completes
            if hasattr(self, 'unblock_input'):
                self.unblock_input()
    
    # REMOVED: _advance_to_next_photo - dead code, replaced by advance_slideshow()
    
    def _toggle_filename_display(self) -> None:
        """Toggle filename overlay display."""
        self.show_filename = not self.show_filename
        # Re-display current slide with updated filename setting
        if self.current_slide:
            slide = self._get_current_slide()
            self._display_slide(slide)
    
    # REMOVED: _start_timer - dead code, replaced by SlideTimerManager (_create_slide_timer_manager / _start_timer_manager)
    
    # REMOVED: _start_main_timer_only - dead code, replaced by _start_slide_timer()
    
    # REMOVED: _stop_timer - replaced by SlideTimerManager
    
    # REMOVED: _pause_timer - replaced by _pause_timer_new (SlideTimerManager)
    
    # REMOVED: _resume_timer - replaced by _resume_timer_new (SlideTimerManager)
    
    # REMOVED: _restart_timer - replaced by _resume_timer_new (SlideTimerManager)
    
    # REMOVED: _auto_advance and _auto_advance_helper - dead code, replaced by _start_slide_timer()
    
    
    # ========================================
    # SERVICES: commands, block list, sleep schedule, health, remote control
    # ========================================

    COMMANDS = ("next", "back", "toggle_pause", "pause", "resume", "block", "unblock", "sleep", "wake")

    def _init_services(self, path_config=None) -> None:
        """State for the command queue, block list undo, sleep window and health monitor."""
        self.command_queue = Queue()
        self.is_asleep = False
        self._manual_sleep = False
        self._paused_for_sleep = False
        self._sleep_override = False       # user woke the frame inside the scheduled window
        self._block_history: List[List[str]] = []
        self._last_maintenance = 0.0
        self.started_at = time.time()
        self.remote_server = None
        self.path_config = path_config if path_config is not None else getattr(self, 'path_config', None)
        health_path = None
        if self.path_config is not None:
            health_path = self.path_config.get_custom_path('.photo_slideshow_health.json', 'cache')
        self.health = HealthMonitor(health_path)
        # Play log / photo health (the log itself lives on the PhotoManager)
        self._current_plays: List[tuple] = []          # [(play_id, monotonic start)] of what is on screen
        self._slide_failures: List[tuple] = []         # [(photo, reason, error)] from the last display
        self._retry_advance_at: Optional[float] = None
        self._retry_delay = 0
        self._retry_step = 0
        self._last_neutral_row: Dict[str, float] = {}
        self._attach_health()

    # Class-level defaults keep partially constructed controllers (tests) working.
    _retry_advance_at: Optional[float] = None
    _retry_delay = 0
    _retry_step = 0
    _current_plays: tuple = ()
    _slide_failures: tuple = ()
    RETRY_BACKOFF = (5, 15, 60, 300)
    NEUTRAL_ROW_INTERVAL = 300.0

    def _attach_health(self) -> None:
        """Open the play log once at startup (never for a controller without a path config)."""
        if self.path_config is None or not hasattr(self.photo_manager, 'attach_health'):
            return
        try:
            self.photo_manager.attach_health(self.path_config, self.config)
            log = getattr(self.photo_manager, 'played_log', None)
            if log is not None:
                threading.Thread(target=log.prune, name="PlayedLogPrune", daemon=True).start()
        except Exception as e:
            self.logger.warning(f"Play log unavailable: {e}")

    # ---- commands (remote control / future inputs) -------------------------------------
    ARG_COMMANDS = ("unlock", "unblock_id")
    STATS_LIST_CAP = 200
    STATS_TTL = 30.0
    _stats_cache: Optional[tuple] = None   # (monotonic ts, summary, library size, never_shown)
    _stats_clock = staticmethod(time.monotonic)
    _stats_lock = threading.Lock()

    def submit_command(self, cmd: str, arg: Optional[str] = None) -> bool:
        """Queue a command from any thread; it runs on the main thread."""
        if cmd in self.ARG_COMMANDS:
            if not isinstance(arg, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", arg):
                return False
            self.command_queue.put((cmd, arg))
            return True
        if cmd not in self.COMMANDS or arg is not None:
            return False
        self.command_queue.put(cmd)
        return True

    def process_pending_commands(self) -> int:
        """Run queued commands. Call from the main thread (the pygame loop)."""
        done = 0
        while True:
            try:
                item = self.command_queue.get_nowait()
            except Empty:
                break
            done += 1
            cmd, arg = item if isinstance(item, tuple) else (item, None)
            try:
                self._execute_command(cmd, arg)
            except Exception as e:
                self.health.note_error()
                self.logger.error(f"[COMMAND] '{cmd}' failed: {e}", exc_info=True)
        return done

    def _execute_command(self, cmd: str, arg: Optional[str] = None) -> None:
        self.logger.debug(f"[COMMAND] {cmd}")
        if cmd == 'unlock' and arg:
            if self.photo_manager.photo_health.unlock(arg):
                self.photo_manager.reinstate_uuid(arg)
            self._stats_cache = None
        elif cmd == 'unblock_id' and arg:
            if self.photo_manager.blocklist.remove(arg):
                self.photo_manager.reinstate_uuid(arg)
            self._stats_cache = None
        elif cmd == 'next':
            self.advance_slideshow(TriggerType.REMOTE, Direction.NEXT)
        elif cmd == 'back':
            self.advance_slideshow(TriggerType.REMOTE, Direction.PREVIOUS)
        elif cmd == 'toggle_pause':
            self.toggle_pause()
        elif cmd == 'pause':
            if self.is_playing and not self.is_asleep:
                self._toggle_play_pause()
        elif cmd == 'resume':
            if self.is_asleep:
                self.wake(manual=True)
            elif not self.is_playing:
                self._toggle_play_pause()
        elif cmd == 'block':
            self.block_current_slide()
        elif cmd == 'unblock':
            self.undo_last_block()
        elif cmd == 'sleep':
            self.enter_sleep(manual=True)
        elif cmd == 'wake':
            self.wake(manual=True)

    # ---- "never show again" --------------------------------------------------------------
    def block_current_slide(self) -> int:
        """Add every photo on the current slide to the block list, then move on."""
        slide = self.current_slide or {}
        entries = [(p.get('uuid'), p.get('filename', '')) for p in (slide.get('photos') or [])
                   if isinstance(p, dict)]
        added = self.photo_manager.blocklist.add_many(entries)
        if added:
            self._block_history.append(added)
            self.logger.info(f"[BLOCK] {len(added)} photo(s) will not be shown again")
            self.advance_slideshow(TriggerType.REMOTE, Direction.NEXT)
        return len(added)

    def undo_last_block(self) -> int:
        """Restore the photos blocked by the most recent block action."""
        if not self._block_history:
            return 0
        restored = 0
        for uuid in self._block_history.pop():
            if self.photo_manager.blocklist.remove(uuid):
                restored += 1
        return restored

    # ---- sleep schedule ------------------------------------------------------------------
    def enter_sleep(self, manual: bool = False) -> None:
        """Pause the show and blank the screen (optionally put the display to sleep)."""
        if self.is_asleep:
            return
        self.is_asleep = True
        self._manual_sleep = manual
        self._paused_for_sleep = bool(self.is_playing)
        self._finish_current_play()
        if self._paused_for_sleep:
            self._toggle_play_pause()
        self.display_manager.blank_screen()
        if self.config.get('SCHEDULE_DISPLAY_SLEEP', False):
            self._run_quietly(['pmset', 'displaysleepnow'])
        self.logger.info(f"[SLEEP] Frame asleep ({'manual' if manual else 'scheduled'})")

    def wake(self, manual: bool = False) -> None:
        """Wake the frame. A manual wake inside the scheduled window lasts until the window ends."""
        if not self.is_asleep:
            return
        if manual and self._schedule_says_asleep():
            self._sleep_override = True
        self.exit_sleep()

    def exit_sleep(self) -> None:
        if not self.is_asleep:
            return
        self.is_asleep = False
        self._manual_sleep = False
        if self.config.get('SCHEDULE_DISPLAY_SLEEP', False):
            self._run_quietly(['caffeinate', '-u', '-t', '2'])   # wakes a sleeping display
        if self._paused_for_sleep:
            self._paused_for_sleep = False
            self._toggle_play_pause()
            self.advance_slideshow(TriggerType.REMOTE, Direction.NEXT)   # start on a fresh slide
        self.health.reset_advance_clock()
        self.logger.info("[SLEEP] Frame awake")

    def _schedule_says_asleep(self, now=None) -> bool:
        return SleepWindow.from_config(self.config).is_asleep(now)

    @staticmethod
    def _run_quietly(cmd) -> None:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    # ---- periodic work (about once a second from the main loop) ---------------------------
    def periodic_maintenance(self, now=None, force: bool = False) -> None:
        """Sleep schedule, stall recovery and heartbeat. Cheap; safe to call every loop."""
        mono = time.monotonic()
        if not force and mono - self._last_maintenance < 1.0:
            return
        self._last_maintenance = mono

        self._apply_staged_photos()

        want_sleep = self._schedule_says_asleep(now)
        if not want_sleep:
            self._sleep_override = False
        if want_sleep and not self.is_asleep and not self._sleep_override:
            self.enter_sleep(manual=False)
        elif not want_sleep and self.is_asleep and not self._manual_sleep:
            self.exit_sleep()

        # While a retry is pending (a run of bad slides) the backoff owns recovery.
        if (self.config.get('STALL_RECOVERY_ENABLED', True) and self._retry_advance_at is None
                and self.is_running and self.is_playing
                and not self.is_paused and not self.is_asleep):
            expected = 10.0
            if self.current_slide:
                expected = float(self.current_slide.get('slide_timer', 10) or 10)
                if self.current_slide.get('type') == 'video':
                    expected = max(expected, float(self.config.get('VIDEO_MAX_TIMER', 60) or 60))
            if self.health.stalled(expected):
                self.logger.error(f"[HEALTH] No new slide for {self.health.seconds_since_advance():.0f}s "
                                  f"(expected every {expected:.0f}s); forcing advance")
                self.health.stall_recoveries += 1
                self.health.note_error()
                self.health.reset_advance_clock()
                self.advance_slideshow(TriggerType.TIMER, Direction.NEXT)

        self._maintain_photo_health(mono)

        if self.health.beat_due():
            self.health.beat(**self._health_state())

    def _maintain_photo_health(self, mono: float) -> None:
        try:
            self.photo_manager.reinstate_due()          # rate-limited to once a minute inside
        except Exception as e:
            self.logger.debug(f"reinstate_due failed: {e}")
        if (self._retry_advance_at is not None and mono >= self._retry_advance_at
                and self.is_running and not self.is_paused and not self.is_asleep):
            self.logger.info("[HEALTH] Retrying after a run of failed slides")
            self.advance_slideshow(TriggerType.TIMER, Direction.NEXT)

    def _apply_staged_photos(self) -> None:
        """Swap in a photo list prepared by a background reload (e.g. after a filter change).
        Indices in the history and prefetch refer to the old list, so they are dropped."""
        if self.photo_manager.apply_staged() is not None:
            self.slide_history.clear()
            self.history_position = -1
            self._next_candidate = None

    def _health_state(self) -> Dict[str, Any]:
        return {
            "paused": bool(self.is_paused),
            "asleep": bool(self.is_asleep),
            "photo_count": self.photo_manager.get_photo_count(),
            **self._photo_health_state(),
        }

    def _photo_health_state(self) -> Dict[str, Any]:
        try:
            counts = self.photo_manager.photo_health.counts()
            log = getattr(self.photo_manager, 'played_log', None)
            return {"quarantined": counts["quarantined"], "locked": counts["locked"],
                    "played_log_ok": bool(log.ok) if log is not None else None,
                    "plays_dropped": int(log.dropped) if log is not None else 0}
        except Exception:
            return {"quarantined": 0, "locked": 0, "played_log_ok": None, "plays_dropped": 0}

    # ---- stats for the dashboard (called from the HTTP thread: read snapshots only) ---------
    def get_stats(self) -> Dict[str, Any]:
        """Dashboard data. The expensive part (play-log aggregates, library size, never_shown) is
        cached for STATS_TTL seconds. never_shown is an approximation: photos in the cached
        library with no show_count>0 in PhotoHealth's state (it restarts from zero if the log is
        disabled or reset)."""
        pm = self.photo_manager
        with self._stats_lock:
            cached = self._stats_cache
            if cached is None or self._stats_clock() - cached[0] > self.STATS_TTL:
                log = getattr(pm, 'played_log', None)
                summary = {}
                if log is not None:
                    try:
                        summary = log.summary(with_ever=False) or {}
                    except Exception as e:
                        self.logger.debug(f"stats summary failed: {e}")
                photos = pm.get_cached_photos()              # a copy, safe off the main thread
                library = {p.get('uuid') for p in photos if isinstance(p, dict) and p.get('uuid')}
                cached = (self._stats_clock(), summary, len(photos),
                          len(library - pm.photo_health.shown_uuids()))
                self._stats_cache = cached
        _, summary, library_n, never_shown = cached
        problems = pm.photo_health.problems()
        blocked_all = pm.blocklist.entries()
        cap = self.STATS_LIST_CAP

        def trim(rows):
            return [{"uuid": r.get("uuid"), "filename": r.get("filename"), "reason": r.get("reason"),
                     "error_type": _error_type(r.get("error")), "since": r.get("since"), "retry_at": r.get("retry_at")}
                    for r in rows[:cap]]
        return {
            "generated_at": time.time(),
            "library": library_n,
            "shown_today": summary.get("shown_today", 0),
            "shown_7d": summary.get("shown_7d", 0),
            "shown_total": summary.get("shown_total", 0),
            "never_shown": never_shown,
            "top_shown": summary.get("top_shown", []),
            "failures_by_reason": summary.get("failures_by_reason", {}),
            "quarantined": trim(problems["quarantined"]),
            "failing": trim(problems["failing"]),
            "locked": trim(problems["locked"]),
            "blocked": blocked_all[:cap],
            # true totals (the lists above are capped)
            "counts": {"quarantined": len(problems["quarantined"]), "failing": len(problems["failing"]),
                       "locked": len(problems["locked"]), "blocked": len(blocked_all)},
        }

    HEALTH_OVERLAY_SECONDS = 15

    def health_overlay_lines(self) -> List[str]:
        """At most 12 short text lines summarising library health (read-only)."""
        st = self.get_stats()
        lines = ["Photo library health",
                 f"Library: {st['library']} photos",
                 f"Shown: today {st['shown_today']}, 7d {st['shown_7d']}, total {st['shown_total']}",
                 f"Never shown: {st['never_shown']}",
                 f"Quarantined {st['counts']['quarantined']}, failing {st['counts']['failing']}, "
                 f"locked {st['counts']['locked']}, blocked {st['counts']['blocked']}"]
        for status in ("quarantined", "failing", "locked", "blocked"):
            for row in st[status]:
                if len(lines) >= 10:
                    break
                lines.append(f"{status}: {(row or {}).get('filename') or (row or {}).get('uuid') or '?'}")
        return lines[:12]

    def toggle_health_overlay(self) -> None:
        """Key h: show the health summary on the frame, or dismiss it if already showing.
        Only stores state on the display manager; drawing happens on the main thread."""
        dm = getattr(self, 'display_manager', None)
        if dm is None or not hasattr(dm, 'show_info_overlay'):
            return
        if dm.info_overlay_active():
            dm.clear_info_overlay()
        else:
            dm.show_info_overlay(self.health_overlay_lines(), seconds=self.HEALTH_OVERLAY_SECONDS)

    # ---- status for the remote page / health file -------------------------------------------
    def get_status(self) -> Dict[str, Any]:
        slide = self.current_slide or {}
        photos = [p for p in (slide.get('photos') or []) if isinstance(p, dict)]
        first = photos[0] if photos else {}
        taken = first.get('date_taken')
        refresh = getattr(self.photo_manager, 'get_last_refresh_check', lambda: None)()
        newest = getattr(self.photo_manager, 'get_newest_photo_date', lambda: None)()
        status = self.health.snapshot(
            paused=bool(self.is_paused),
            asleep=bool(self.is_asleep),
            running=bool(self.is_running),
            photo_count=self.photo_manager.get_photo_count(),
            blocked_count=len(self.photo_manager.blocklist),
            current={
                "filename": ", ".join(p.get('filename', '') for p in photos),
                "date": taken.isoformat() if hasattr(taken, 'isoformat') else first.get('date'),
                "type": slide.get('type'),
                "location": slide.get('location_string'),
            },
            last_refresh=refresh.isoformat() if refresh else None,
            newest_photo_date=newest.isoformat() if newest else None,
        )
        status.pop("pid", None)
        return status

    # ---- remote control -----------------------------------------------------------------------
    def start_remote_control(self):
        """Start the optional phone remote (REMOTE_CONTROL_ENABLED). Returns the server or None."""
        if not self.config.get('REMOTE_CONTROL_ENABLED', False) or self.path_config is None:
            return None
        from remote_server import RemoteServer, load_or_create_token, lan_ip
        token = load_or_create_token(self.path_config.get_custom_path('.photo_slideshow_remote_token', 'cache'))
        host = str(self.config.get('REMOTE_CONTROL_BIND', '0.0.0.0'))
        server = RemoteServer(self.submit_command, self.get_status, token, host,
                              int(self.config.get('REMOTE_CONTROL_PORT', 8765)),
                              stats=self.get_stats)
        if not server.start():
            return None
        self.remote_server = server
        shown_host = lan_ip() if host in ('0.0.0.0', '') else host
        url_file = self.path_config.get_custom_path('.photo_slideshow_remote_url.txt', 'cache')
        try:
            fd = os.open(str(url_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(f"http://{shown_host}:{server.bound_port}/?t={token}\n")
            self.logger.info(f"Remote control URL (with secret token) saved to {url_file}")
        except OSError as e:
            self.logger.warning(f"Could not write remote control URL file: {e}")
        return server

    # ========================================
    # PUBLIC API - All route to single entry point
    # ========================================
    
    def next_photo(self) -> None:
        """Public API for next navigation."""
        self.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT)
    
    def previous_photo(self) -> None:
        """Public API for previous navigation."""
        self.advance_slideshow(TriggerType.KEY_PREVIOUS, Direction.PREVIOUS)
    
    def voice_next(self) -> None:
        """Public API for voice next command."""
        # Add to queue for thread-safe main thread processing (pygame/macOS compatibility)
        self.voice_command_queue.put('next')
        self.logger.debug("[VOICE] Added 'next' to voice command queue")
    
    def voice_previous(self) -> None:
        """Public API for voice previous command."""
        # Add to queue for thread-safe main thread processing (pygame/macOS compatibility)
        self.voice_command_queue.put('back')
        self.logger.debug("[VOICE] Added 'back' to voice command queue")
    
    def pause_for_voice_command(self) -> None:
        """Pause the timer temporarily for voice command processing."""
        # Store the remaining time and the timer manager ID to avoid race condition
        if self.current_timer_manager and self.current_timer_manager.is_active:
            remaining_time = self.current_timer_manager.pause_timing()
            self.paused_remaining_time = remaining_time
            self.paused_timer_manager_id = id(self.current_timer_manager)
            self.logger.debug(f"[VOICE] Paused timer, saved {remaining_time:.1f}s remaining")

    def resume_after_voice_command(self) -> None:
        """Resume the timer after voice command processing if slideshow is playing."""
        # Only resume if:
        # 1. We actually paused a timer
        # 2. Slideshow is still playing
        # 3. We're still on the SAME slide (timer manager hasn't changed)
        # If navigation happened (next/back), a NEW timer was already created, don't resume old one
        if (self.is_playing and 
            self.paused_remaining_time is not None and
            self.current_timer_manager and
            id(self.current_timer_manager) == getattr(self, 'paused_timer_manager_id', None)):
            # Still on same slide, resume the timer with saved remaining time
            slide_type = self.current_slide.get('type', 'unknown') if self.current_slide else 'unknown'
            self.current_timer_manager.resume_timing(self.paused_remaining_time, slide_type)
            self.logger.debug(f"[VOICE] Resumed timer with {self.paused_remaining_time:.1f}s remaining")
        else:
            if self.paused_remaining_time is not None:
                self.logger.debug(f"[VOICE] Skipping resume - slide changed or no longer playing")
        
        # Clear saved state
        self.paused_remaining_time = None
        self.paused_timer_manager_id = None

    def toggle_pause(self) -> None:
        """Public method for voice commands to toggle pause/resume."""
        if getattr(self, 'is_asleep', False):
            self.wake(manual=True)
            return
        # Use same logic as spacebar
        self._toggle_play_pause()
    
    # REMOVED: _start_countdown_timer and _stop_countdown_timer - dead code, replaced by _start_slide_timer()
    
    def _stop_slideshow(self) -> None:
        """Stop the slideshow and exit."""
        self.logger.info("Stopping slideshow")
        self.is_running = False
        self.is_playing = False
        
        # Stop timers using new timer manager
        if self.current_timer_manager:
            self.current_timer_manager.cancel_all_timers()
            self.current_timer_manager = None
        
        # Stop voice command service
        if hasattr(self, 'voice_service'):
            self.voice_service.stop_listening_service()
        
        self._finish_current_play()
        self._close_played_log()
        self.display_manager.destroy()
    
    # REMOVED: _run_event_loop - dead code, replaced by display_manager.start_event_loop()
