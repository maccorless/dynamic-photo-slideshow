#!/usr/bin/env python3
"""
Dynamic Photo Slideshow - Pygame Main Application
A fullscreen photo slideshow that connects to Apple Photos with pygame-based display.
"""

import sys
import warnings
import logging
import logging.handlers
import pygame
import os
import time
from pathlib import Path

# Suppress noisy pygame_gui font pre-load warnings (cosmetic, not functional errors)
warnings.filterwarnings("ignore", "Trying to pre-load font", UserWarning)

from config import SlideshowConfig
from photo_manager import PhotoManager
from pygame_display_manager import PygameDisplayManager
from slideshow_controller import SlideshowController, TriggerType, Direction
from settings_manager import SettingsManager
from cache_manager import CacheManager
from path_config import PathConfig
from slideshow_exceptions import SlideshowError, ConfigurationError


def setup_logging(verbose: bool = False, level_name: str = "INFO") -> None:
    """Setup logging. `verbose` forces DEBUG; otherwise `level_name` (settings: log_level) applies."""
    log_level = logging.DEBUG if verbose else getattr(logging, str(level_name).upper(), logging.INFO)
    log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    
    logging.basicConfig(
        level=log_level,
        format=log_format,
        handlers=[
            # Rotate so the log can't grow without bound (5 MB x 3 backups)
            logging.handlers.RotatingFileHandler(
                PathConfig.create_from_env().log_file, maxBytes=5 * 1024 * 1024, backupCount=3),
            logging.StreamHandler(sys.stdout) if verbose else logging.NullHandler()
        ]
    )
    
    # Suppress osxphotos platform warning (library works fine on newer macOS)
    logging.getLogger('osxphotos').setLevel(logging.ERROR)


class PygameSlideshowController:
    """Pygame-compatible slideshow controller with event handling."""
    
    def __init__(self, config, photo_manager, display_manager, path_config=None):
        # Initialize the original controller
        self.controller = SlideshowController(config, photo_manager, display_manager, path_config)
        self.display_manager = display_manager
        self.logger = logging.getLogger(__name__)
        
        # REMOVED: Timer management - now handled by slideshow controller
        
        # Removed: Key state tracking for filename displays (per requirements)
        
        # Scroll wheel debouncing - prevent rapid-fire events
        self.last_scroll_time = 0
        self.scroll_debounce_ms = 500  # Minimum 500ms between scroll events
        
        # Input blocking during state transitions to prevent GPU crashes
        self.input_blocked = False
        self.input_block_reason = None
        
        # Set up controller reference for video navigation
        self.display_manager.set_controller_reference(self.controller)
        
        # Give controller access to input blocking
        self.controller.block_input = self.block_input
        self.controller.unblock_input = self.unblock_input
        
        # Set up pygame event loop
        self.controller.display_manager.start_event_loop = self._pygame_event_loop
    
    def block_input(self, reason: str) -> None:
        """Block all input during state transitions."""
        self.input_blocked = True
        self.input_block_reason = reason
        self.logger.debug(f"Input blocked: {reason}")
    
    def unblock_input(self) -> None:
        """Unblock input after state transition completes."""
        # Add 50ms delay to ensure countdown thread's first flip() completes
        # This prevents race condition where input is processed in same millisecond as unblock
        time.sleep(0.05)  # 50ms delay
        
        self.input_blocked = False
        self.input_block_reason = None
        self.logger.debug(f"Input unblocked")
    
    def _open_settings(self) -> None:
        """Open settings window (pause slideshow first)."""
        self.logger.debug("Opening settings window")
        
        # Check if settings window is initialized
        if self.display_manager.settings_window is None:
            self.logger.error("[SETTINGS] Settings window not initialized yet")
            return
        
        # Pause the slideshow while Settings is open, but remember whether the user had already
        # paused it: closing Settings must not resume a show they paused themselves.
        was_paused = bool(self.controller.is_paused)
        if not was_paused:
            self.logger.debug("Pausing slideshow before showing settings")
            self.controller.toggle_pause()

        def on_settings_close():
            if was_paused:
                self.logger.debug("Settings closed; slideshow was paused before, leaving it paused")
                self.display_manager.show_stopped_overlay()
            else:
                self.logger.debug("Settings closed, resuming slideshow")
                if self.controller.is_paused:
                    self.controller.toggle_pause()

        self.display_manager.settings_window.set_on_close_callback(on_settings_close)
        
        # Show settings window
        self.display_manager.show_settings()
    
    def _pygame_event_loop(self, key_callback):
        """Pygame-based event loop for slideshow control."""
        clock = pygame.time.Clock()
        self.last_advance_time = pygame.time.get_ticks()
        
        while self.display_manager.is_running():
            current_time = pygame.time.get_ticks()
            
            # No callback processing needed - pure pygame approach
            
            # Handle pygame events
            # Note: display_manager.handle_events() already processes settings window events
            # and filters them out if settings are open, so we don't need to handle them here
            events = self.display_manager.handle_events()
            
            for event in events:
                if event.type == pygame.QUIT:
                    self.display_manager.stop()
                    self.controller.stop()
                    break
                elif event.type == pygame.KEYDOWN:
                    # Check if input is blocked
                    if self.input_blocked:
                        self.logger.debug(f"Keyboard event ignored: {self.input_block_reason}")
                        continue
                    # Handle ESC key for immediate exit
                    if event.key == pygame.K_ESCAPE:
                        self.logger.debug("ESC key pressed - initiating immediate shutdown")
                        # Stop controller FIRST to cancel timers and stop threads
                        self.controller.stop()
                        # Give threads a moment to exit gracefully
                        time.sleep(0.1)
                        # Then stop display manager and quit pygame
                        self.display_manager.stop()
                        pygame.quit()
                        return  # Exit immediately without cleanup loop
                    # Handle Cmd+Q on macOS
                    elif event.key == pygame.K_q and (pygame.key.get_pressed()[pygame.K_LMETA] or pygame.key.get_pressed()[pygame.K_RMETA]):
                        self.logger.debug("Cmd+Q pressed - initiating immediate shutdown")
                        # Stop controller FIRST to cancel timers and stop threads
                        self.controller.stop()
                        # Give threads a moment to exit gracefully
                        time.sleep(0.1)
                        # Then stop display manager and quit pygame
                        self.display_manager.stop()
                        pygame.quit()
                        return  # Exit immediately without cleanup loop
                    # Handle Cmd+S (macOS) or Ctrl+S (Windows/Linux) for settings
                    elif event.key == pygame.K_s:
                        mods = pygame.key.get_mods()
                        if (mods & pygame.KMOD_META) or (mods & pygame.KMOD_CTRL):
                            self.logger.debug("Cmd+S/Ctrl+S pressed - opening settings")
                            self._open_settings()
                            continue
                    # Removed: Shift key handling for filename display (per requirements)
                    else:
                        # Convert pygame key events to normalized format
                        self._handle_pygame_key(event, key_callback)
                # Removed: KEYUP event handling for Shift key (per requirements)
                elif event.type == pygame.MOUSEBUTTONDOWN:
                    # Check if input is blocked
                    if self.input_blocked:
                        self.logger.debug(f"Mouse event ignored: {self.input_block_reason}")
                        continue
                    
                    # Handle mouse button clicks and scroll wheel
                    if event.button == 1:  # Left click
                        self.logger.debug("Left mouse click - going to previous slide")
                        self.controller.advance_slideshow(TriggerType.MOUSE, Direction.PREVIOUS)
                    elif event.button == 3:  # Right click
                        self.logger.debug("Right mouse click - going to next slide")
                        self.controller.advance_slideshow(TriggerType.MOUSE, Direction.NEXT)
                    elif event.button == 4 or event.button == 5:  # Scroll wheel UP or DOWN
                        # Debounce scroll wheel to prevent rapid-fire events
                        current_time = pygame.time.get_ticks()
                        if current_time - self.last_scroll_time >= self.scroll_debounce_ms:
                            self.last_scroll_time = current_time
                            direction = "UP" if event.button == 4 else "DOWN"
                            self.logger.debug(f"Scroll wheel {direction} - toggling pause")
                            self.controller.toggle_pause()
                        else:
                            self.logger.debug(f"Scroll wheel event ignored (debounced, {current_time - self.last_scroll_time}ms since last)")
            
            # Check for timer-triggered advancement (macOS thread safety)
            if hasattr(self.controller, 'timer_advance_requested') and self.controller.timer_advance_requested:
                self.controller.timer_advance_requested = False
                try:
                    self.logger.debug("[PYGAME-MAIN] Processing timer advancement on main thread")
                    self.controller.advance_slideshow(TriggerType.TIMER, Direction.NEXT)
                except Exception as e:
                    self.logger.error(f"[PYGAME-MAIN] Error in timer advancement: {e}")
            
            # Commands queued by the remote control, plus the sleep schedule, stall recovery
            # and heartbeat. All run here so pygame is only ever touched from the main thread.
            try:
                self.controller.process_pending_commands()
                self.controller.display_manager.tick_video()
                self.controller.display_manager.tick_overlays()
                self.controller.periodic_maintenance()
            except Exception as e:
                self.logger.error(f"[PYGAME-MAIN] Error in commands/maintenance: {e}", exc_info=True)

            # Check for voice-triggered commands (macOS/pygame thread safety)
            # Process all pending voice commands from queue
            if hasattr(self.controller, 'voice_command_queue'):
                while not self.controller.voice_command_queue.empty():
                    try:
                        command = self.controller.voice_command_queue.get_nowait()
                        self.logger.debug(f"[PYGAME-MAIN] Processing voice command '{command}' on main thread")
                        
                        if command == 'next':
                            self.controller.advance_slideshow(TriggerType.VOICE_NEXT, Direction.NEXT)
                        elif command == 'back':
                            self.controller.advance_slideshow(TriggerType.VOICE_PREVIOUS, Direction.PREVIOUS)
                        elif command == 'pause' or command == 'resume':
                            self.controller.toggle_pause()
                        
                        self.controller.voice_command_queue.task_done()
                    except Exception as e:
                        self.logger.error(f"[PYGAME-MAIN] Error processing voice command: {e}")
                        break  # Stop processing on error
            
            # Update and draw settings window if open
            if self.display_manager.is_settings_open():
                time_delta = clock.tick(60) / 1000.0  # Higher FPS for UI responsiveness
                self.display_manager.settings_window.update(time_delta)
                self.display_manager.settings_window.draw()
                pygame.display.flip()
            else:
                # Maintain reasonable frame rate
                clock.tick(30)  # Reduce to 30 FPS to prevent excessive CPU usage
        
        # Cleanup
        self.display_manager.cleanup()
    
    def _handle_pygame_key(self, pygame_event, key_callback):
        """Convert pygame key events to normalized format."""
        # Create a mock event object for compatibility
        class MockEvent:
            def __init__(self, keysym):
                self.keysym = keysym
        
        # Handle test mode keyboard shortcuts (Shift+T, Shift+C, Shift+D)
        mods = pygame.key.get_mods()
        shift_pressed = mods & pygame.KMOD_SHIFT
        
        if shift_pressed:
            if pygame_event.key == pygame.K_t:
                # Shift+T: Enable video load failure test mode
                self.display_manager.enable_video_failure_test_mode('load')
                self.logger.warning("[TEST-MODE] Video LOAD failure test enabled - next video will fail")
                return
            elif pygame_event.key == pygame.K_c:
                # Shift+C: Enable video codec failure test mode
                self.display_manager.enable_video_failure_test_mode('codec')
                self.logger.warning("[TEST-MODE] Video CODEC failure test enabled - next video will fail")
                return
            elif pygame_event.key == pygame.K_d:
                # Shift+D: Disable test mode
                self.display_manager.disable_video_failure_test_mode()
                self.logger.debug("Video failure test mode DISABLED - normal playback")
                return
        
        # Map pygame keys to normalized key identifiers
        key_mapping = {
            pygame.K_SPACE: 'space',
            pygame.K_ESCAPE: 'Escape',
            pygame.K_LEFT: 'Left',
            pygame.K_RIGHT: 'Right',
            pygame.K_UP: 'Up',
            pygame.K_DOWN: 'Down',
            pygame.K_p: 'p',
            pygame.K_n: 'n',
            pygame.K_b: 'b',
            pygame.K_f: 'f',
            pygame.K_q: 'q',
            pygame.K_x: 'x',   # never show this photo again
            pygame.K_u: 'u',   # undo the last never-show
            pygame.K_h: 'h',   # health summary overlay
        }
        
        if pygame_event.key in key_mapping:
            mock_event = MockEvent(key_mapping[pygame_event.key])
            key_callback(mock_event)
            
            # Handle immediate exit for escape key
            if pygame_event.key == pygame.K_ESCAPE:
                self.logger.debug("ESC key pressed - initiating immediate shutdown")
                self.display_manager.stop()
                self.controller.stop()
                return  # Exit immediately
    
    def start_slideshow(self):
        """Start the slideshow using pygame."""
        return self.controller.start_slideshow()


def main() -> None:
    """Main application entry point using pygame display."""
    try:
        # Initialize path configuration
        path_config = PathConfig.create_from_env()
        
        # Load user configuration file
        config = SlideshowConfig(path_config)
        config.load_config()
        
        # Setup logging and get logger
        setup_logging(config.get('verbose', False), config.get('log_level', 'INFO'))
        logger = logging.getLogger(__name__)
        
        # Log user configuration summary
        logger.info(f"Slideshow config: PHOTO_TIMER={config.get('PHOTO_TIMER')}s, VIDEO_MAX_TIMER={config.get('VIDEO_MAX_TIMER')}s, Display={config.get('MONITOR_RESOLUTION', 'auto')}")

        # Create pygame display manager first so we can show a loading screen
        display_manager = PygameDisplayManager(config)
        display_manager.show_loading_screen("Loading photos...")

        # Initialize photo manager and load photos
        photo_manager = PhotoManager(config, path_config)
        photos = photo_manager.load_photos()
        if photos:
            photo_manager.mark_library_checked()

        if not photos:
            display_manager.show_loading_screen("No photos found. Check album configuration.")
            pygame.time.wait(3000)
            display_manager.stop()
            logger.error("Please add photos to this album in Photos.")
            return
        
        # Create settings manager using the SAME config file as SlideshowConfig
        # This ensures settings changes are persisted to the correct file
        settings_manager = SettingsManager(
            schema_path=str(Path(__file__).resolve().parent / "config_schema.json"),
            config_path=str(config.config_path)  # Use SlideshowConfig's path
        )
        
        # Create pygame-compatible controller
        controller = PygameSlideshowController(config, photo_manager, display_manager, path_config)
        
        # Initialize settings window with controller and settings manager
        display_manager.set_controller(controller.controller, settings_manager)
        
        controller.controller.start_remote_control()
        controller.start_slideshow()
        
    except KeyboardInterrupt:
        logger.info("Slideshow stopped by user.")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
