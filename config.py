"""
Configuration management for Dynamic Photo Slideshow.
Handles loading, validation, and defaults for user configuration.
"""

import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional

from path_config import PathConfig
from schedule import is_valid_hhmm


def is_valid_bind(value: Any) -> bool:
    """An IP address, or 'localhost'."""
    import ipaddress
    if value == "localhost":
        return True
    try:
        ipaddress.ip_address(value)
        return True
    except (ValueError, TypeError):
        return False


class SlideshowConfig:
    """Manages slideshow configuration with validation and defaults."""
    
    # Default configuration values
    DEFAULT_CONFIG = {
        "album_name": "All Photos",
        "FILTER_PEOPLE": [],
        "FILTER_PLACES": [],
        "FILTER_KEYWORD": [],
        "FILTER_AND_OR": "AND",
        "shuffle_photos": True,
        "PHOTO_TIMER": 10,
        "PORTRAIT_PHOTO_PAIRING": True,
        "MONITOR_RESOLUTION": "auto",
        "OVERLAY_PLACEMENT": "TOP",
        "OVERLAY_ALIGNMENT": "CENTER",
        "TRANSITION_EFFECT": "fade",
        "TRANSITION_DURATION": 500,  # milliseconds for fade transition
        "CACHE_SIZE_LIMIT_GB": 20,
        "FORCE_CACHE_REFRESH": False,
        "max_recent_photos": 50,
        "fallback_photo_limit": 20,
        "min_fallback_photos": 10,
        "progress_log_interval": 1000,
        "download_batch_size": 100,
        "max_year_percentage": 0.3,
        "cache_refresh_check_interval": 3600,
        "new_photo_check_interval": 86400,
        "include_unanalyzed_recent_days": 7,   # people filter also admits recent photos Photos hasn't face-scanned yet (0 = off; faceless photos match too, so keep it short)
        "NAV_HISTORY_SIZE": 100,
        # Shuffle & memories
        "SMART_SHUFFLE": True,             # show every photo once before any repeats
        "RECENT_SHUFFLE_ENABLED": True,    # recent photos appear more often (needs SMART_SHUFFLE)
        "RECENT_SHUFFLE_DAYS": 30,         # "recent" = taken within this many days
        "RECENT_SHUFFLE_WEIGHT": 3,        # recent photos appear this many times per cycle
        "ON_THIS_DAY_MODE": "off",         # off | mixed (some memories) | only (memories only)
        "ON_THIS_DAY_WEIGHT": 0.25,        # in mixed mode: chance a slide is a memory
        "ANNIVERSARY_BOOST": 1,            # shuffle copies of an exact-anniversary photo (1 = off)
        "ON_THIS_DAY_WINDOW_DAYS": 3,      # +- days around today's date, earlier years only
        # Play history and failing-photo quarantine
        "PLAYED_LOG_ENABLED": True,
        "PLAYED_LOG_RETENTION_DAYS": 365,
        "QUARANTINE_AFTER_FAILURES": 3,
        "QUARANTINE_RETRY_DAYS": 7,
        # Night schedule: blank (and optionally sleep the display) between these times
        "SCHEDULE_ENABLED": False,
        "SCHEDULE_SLEEP_START": "23:00",
        "SCHEDULE_SLEEP_END": "07:00",
        "SCHEDULE_DISPLAY_SLEEP": False,   # also run `pmset displaysleepnow` while asleep
        # Phone remote control (off by default; see remote_server.py for the security notes)
        "REMOTE_CONTROL_ENABLED": False,
        "REMOTE_CONTROL_PORT": 8765,
        "REMOTE_CONTROL_BIND": "0.0.0.0",
        "STALL_RECOVERY_ENABLED": True,    # force a new slide if the show silently stops advancing
        "DEBUG_SCALING": False,
        "LOGGING_VERBOSE": False,
        "log_level": "INFO",  # DEBUG / INFO / WARNING / ERROR
        # Video playback settings for v3.0
        'video_playback_enabled': True,
        'VIDEO_MAX_TIMER': 15, # seconds - maximum video length to play
        'AUDIO_ENABLED': True, # Enable audio playback for videos
        'VIDEO_VOLUME': 0.0, # 0.0 = muted, 1.0 = full volume (muted by default for picture frame)
        'video_auto_play': True, # Automatically play videos in slideshow
        'video_loop': False, # Loop videos if shorter than slideshow interval
        'video_thumbnail_enabled': True, # Generate thumbnails for videos
        'video_formats_supported': ['.mp4', '.mov', '.avi', '.mkv', '.wmv'], # Supported formats
        
        # Voice command settings
        'voice_commands_enabled': True,
        'voice_provider': 'google', # Voice recognition provider ('google', 'mock')
        'voice_confidence_threshold': 0.7, # Minimum confidence for recognition
        'voice_command_timeout': 2.0, # Seconds to listen for a command
        'voice_command_variants_path': 'voice_command_variants.json', # Path to voice command variants file
        'custom_voice_variants': {}, # Custom voice command variants (overrides defaults)
        # Settings-UI keyword lists (comma-separated). Not applied yet: voice support is on hold.
        'voice_next_keywords': 'next,forward,advance',
        'voice_back_keywords': 'back,previous,backward',
        'voice_pause_keywords': 'pause,stop,halt',
        'voice_resume_keywords': 'resume,play,go,start',
        'voice_keywords': {
            "next": ["next", "forward", "advance", "right"],
            "back": ["back", "previous", "backward", "left"],
            "pause": ["stop", "pause", "halt"],
            "resume": ["blueberry", "start", "resume", "play", "continue"]
        },
        "show_countdown_timer": True,
        "show_date_overlay": True,
        "show_location_overlay": True,
        "ANNIVERSARY_HIGHLIGHT": True,     # exact-anniversary photos get a yellow date box
        "ANNIVERSARY_FRAME": True,         # ... and a thin yellow frame (photos only)
        "OVERLAY_FONT_SIZE": 72,  # Font size for date/location overlay (12-120)
        
        # Test/Debug settings
        'video_test_mode': False  # If True, only shows videos in rotation for testing
    }
    
    # Valid values for validation
    VALID_VALUES = {
        "OVERLAY_PLACEMENT": ["TOP", "BOTTOM"],
        "OVERLAY_ALIGNMENT": ["LEFT", "CENTER", "RIGHT"],
        "TRANSITION_EFFECT": ["fade", "crossfade", "cut"],
        "FILTER_AND_OR": ["AND", "OR"],
        "log_level": ["DEBUG", "INFO", "WARNING", "ERROR"],
        "ON_THIS_DAY_MODE": ["off", "mixed", "only"],
    }
    
    def __init__(self, path_config: Optional[PathConfig] = None):
        self.path_config = path_config or PathConfig()
        self.config_path = self.path_config.config_file
        self.config = self.DEFAULT_CONFIG.copy()
        self.logger = logging.getLogger(__name__)
    
    @classmethod
    def from_file(cls, config_file_path: str, path_config: Optional[PathConfig] = None) -> 'SlideshowConfig':
        """Factory method to create SlideshowConfig from a specific file path."""
        instance = cls(path_config)
        instance.config_path = Path(config_file_path)
        instance.load_config()
        return instance
    
    def load_config(self) -> None:
        """Load configuration from file, using defaults for missing/invalid values."""
        try:
            if self.config_path.exists():
                with open(self.config_path, 'r') as f:
                    user_config = json.load(f)
                
                # Validate and merge user config with defaults
                for key, value in user_config.items():
                    if key in self.DEFAULT_CONFIG:
                        if self._validate_config_value(key, value):
                            self.config[key] = value
                        else:
                            self.logger.warning(f"Invalid value for {key}: {value}. Using default: {self.DEFAULT_CONFIG.get(key, value)}")
                    else:
                        # Allow additional config keys not in defaults
                        self.config[key] = value
                
                self.logger.debug(f"Configuration loaded from {self.config_path}")
            else:
                self.logger.info("No config file found, using defaults")
                self._create_default_config()
        
        except (json.JSONDecodeError, IOError) as e:
            self.logger.error(f"Error loading config file: {e}. Using defaults.")
            self.config = self.DEFAULT_CONFIG.copy()
    
    # Keys validated by shape. (bool is a subclass of int in Python, so ints exclude it.)
    BOOL_KEYS = (
        "FORCE_CACHE_REFRESH", "DEBUG_SCALING", "LOGGING_VERBOSE", "PORTRAIT_PHOTO_PAIRING",
        "shuffle_photos", "show_countdown_timer", "show_date_overlay", "show_location_overlay",
        "SMART_SHUFFLE", "SCHEDULE_ENABLED", "SCHEDULE_DISPLAY_SLEEP", "REMOTE_CONTROL_ENABLED",
        "STALL_RECOVERY_ENABLED", "PLAYED_LOG_ENABLED", "ANNIVERSARY_HIGHLIGHT", "ANNIVERSARY_FRAME", "RECENT_SHUFFLE_ENABLED",
        "voice_commands_enabled", "AUDIO_ENABLED", "video_test_mode", "video_playback_enabled",
        "video_auto_play", "video_loop", "video_thumbnail_enabled",
    )
    POSITIVE_INT_KEYS = (
        "max_recent_photos", "fallback_photo_limit", "min_fallback_photos",
        "progress_log_interval", "download_batch_size", "cache_refresh_check_interval",
        "new_photo_check_interval",
    )
    STRING_LIST_KEYS = ("FILTER_PEOPLE", "FILTER_PLACES", "FILTER_KEYWORD")

    @staticmethod
    def _is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _is_number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def _validate_config_value(self, key: str, value: Any) -> bool:
        """Validate a configuration value."""
        if key == "PHOTO_TIMER":
            return self._is_int(value) and 1 <= value <= 86400
        elif key == "CACHE_SIZE_LIMIT_GB":
            return self._is_int(value) and 1 <= value <= 100
        elif key in self.VALID_VALUES:
            return value in self.VALID_VALUES[key]
        elif key == "MONITOR_RESOLUTION":
            if value == "auto":
                return True
            if isinstance(value, str) and 'x' in value:
                try:
                    width, height = value.split('x')
                    return int(width) > 0 and int(height) > 0
                except ValueError:
                    return False
            return False
        elif key in self.BOOL_KEYS:
            return isinstance(value, bool)
        elif key == "album_name":
            return isinstance(value, str)
        elif key in self.STRING_LIST_KEYS:
            return isinstance(value, list) and all(isinstance(v, str) for v in value)
        elif key == "include_unanalyzed_recent_days":
            return self._is_int(value) and 0 <= value <= 365
        elif key in self.POSITIVE_INT_KEYS:
            return self._is_int(value) and value > 0
        elif key in ("SCHEDULE_SLEEP_START", "SCHEDULE_SLEEP_END"):
            return is_valid_hhmm(value)
        elif key == "ON_THIS_DAY_WEIGHT":
            return self._is_number(value) and 0 <= value <= 1
        elif key == "ON_THIS_DAY_WINDOW_DAYS":
            return self._is_int(value) and 0 <= value <= 30
        elif key == "PLAYED_LOG_RETENTION_DAYS":
            return self._is_int(value) and 30 <= value <= 3650
        elif key == "QUARANTINE_AFTER_FAILURES":
            return self._is_int(value) and 1 <= value <= 10
        elif key == "QUARANTINE_RETRY_DAYS":
            return self._is_int(value) and 1 <= value <= 90
        elif key == "RECENT_SHUFFLE_DAYS":
            return self._is_int(value) and 1 <= value <= 365
        elif key == "ANNIVERSARY_BOOST":
            return self._is_int(value) and 1 <= value <= 10
        elif key == "RECENT_SHUFFLE_WEIGHT":
            return self._is_int(value) and 1 <= value <= 10
        elif key == "REMOTE_CONTROL_PORT":
            return self._is_int(value) and 1024 <= value <= 65535
        elif key == "REMOTE_CONTROL_BIND":
            return is_valid_bind(value)
        elif key == "NAV_HISTORY_SIZE":
            return self._is_int(value) and 1 <= value <= 10000
        elif key == "VIDEO_MAX_TIMER":
            return self._is_int(value) and 1 <= value <= 3600
        elif key == "TRANSITION_DURATION":
            return self._is_int(value) and 0 <= value <= 10000
        elif key == "OVERLAY_FONT_SIZE":
            return self._is_int(value) and 12 <= value <= 120
        elif key == "voice_confidence_threshold":
            return self._is_number(value) and 0 <= value <= 1
        elif key == "VIDEO_VOLUME":
            return self._is_number(value) and 0 <= value <= 1
        elif key == "max_year_percentage":
            return self._is_number(value) and 0 < value <= 1

        return True

    def _create_default_config(self) -> None:
        """Create default configuration file."""
        try:
            with open(self.config_path, 'w') as f:
                json.dump(self.DEFAULT_CONFIG, f, indent=2)
            self.logger.info(f"Created default config file at {self.config_path}")
        except IOError as e:
            self.logger.error(f"Could not create config file: {e}")
    
    def get(self, key: str, default: Any = None) -> Any:
        """Get configuration value."""
        return self.config.get(key, default)
    
    def set(self, key: str, value: Any) -> bool:
        """
        Set configuration value with validation.
        
        Args:
            key: Configuration key
            value: New value
            
        Returns:
            True if value was set, False if validation failed
        """
        if not self._validate_config_value(key, value):
            self.logger.error(f"Validation failed for {key} = {value}")
            return False
        
        self.config[key] = value
        self.logger.info(f"Config updated: {key} = {value}")
        return True
    
    def get_all(self) -> Dict[str, Any]:
        """Get all configuration values."""
        return self.config.copy()
