"""
Photo and Video management for Dynamic Photo Slideshow v3.0.
Handles Apple Photos integration, album verification, photo loading, and video detection.
"""

import logging
import os
import tempfile
import random
from collections import deque
import threading
import time
from typing import List, Dict, Any, Optional
from pathlib import Path
from datetime import datetime, timedelta, timezone

try:
    import osxphotos
except ImportError:
    osxphotos = None

from anniversary import is_anniversary
from blocklist import BlockList
from cache_manager import CacheManager
from photo_health import PhotoHealth
from played_log import PlayedLog
from path_config import PathConfig
from slideshow_exceptions import (
    PhotoLibraryError, AlbumNotFoundError, PhotoLoadError, 
    PhotoMetadataError, SlideshowError, VideoProcessingError
)
from video_manager import VideoManager


class PhotoManager:
    """Manages photo and video loading with Apple Photos integration."""
    
    def __init__(self, config_path_or_dict, path_config: Optional[PathConfig] = None):
        # Handle both config file path and config dict
        if isinstance(config_path_or_dict, str):
            from config import SlideshowConfig
            self.config = SlideshowConfig.from_file(config_path_or_dict, path_config)
        else:
            self.config = config_path_or_dict
            
        self.path_config = path_config or PathConfig()
        self.logger = logging.getLogger(__name__)
        self.photos_db = None
        self.album_name = self.config.get('album_name', 'photoframe')
        self.photos_cache = []
        self.cache_manager = CacheManager(self.config, self.path_config)

        # "Never show again" list (persisted next to the other cache files)
        self.blocklist = BlockList(self.path_config.get_custom_path('.photo_slideshow_blocklist.json', 'cache'))

        # Per-photo health and play log. In-memory/no-op until the controller calls
        # attach_health(); scratch managers and bare PhotoManager(cfg) never create a db/thread.
        self.played_log = None
        self.photo_health = PhotoHealth(None)
        self._last_reinstate = float('-inf')
        self._reinstated: Dict[str, Any] = {}

        # No-repeat shuffle: a shuffled "bag" of cache indices, refilled when empty.
        self._bag: List[int] = []
        self._bag_len = 0            # cache length the bag has been built against
        self._last_bag_idx = None
        self._bag_sig = None         # identity of the cache's first photo (detects a replaced list)
        self._recent_partners = deque(maxlen=50)
        self._recent_otd = deque(maxlen=50)
        self._staged_cache = None
        self._staged_lock = threading.Lock()

        # "On this day" lookup, rebuilt lazily when the cache changes
        self._otd_key = None
        self._otd_by_day: Dict[tuple, List[int]] = {}
        self.last_cache_check = None
        self._personal_uuid_map = None


        # Daily new-photo refresh state (startup already did a full load)
        self._refresh_interval = self.config.get('new_photo_check_interval', 86400) or 86400
        self._next_refresh_at = time.time() + self._refresh_interval
        self._refresh_lock = threading.Lock()
        self._refresh_running = False
        self._refresh_thread = None
        self._last_refresh_check = None
        self._bag_day = None
        self._newest_cache_key = None
        self._newest_cache_value = None
        
        # Initialize video manager for v3.0 video support
        try:
            self.video_manager = VideoManager(self.logger)
            self.video_support_enabled = True
            self.logger.debug("Video processing support enabled")
        except VideoProcessingError as e:
            self.video_manager = None
            self.video_support_enabled = False
            self.logger.warning(f"Video support disabled: {e}")
        
        # Check if osxphotos is available
        if osxphotos is None:
            raise PhotoLibraryError("osxphotos library is required but not installed. Please install with: pip install osxphotos")
    
    def _connect_to_photos(self) -> bool:
        """Connect to Photos library using osxphotos."""
        try:
            self.photos_db = osxphotos.PhotosDB()
            self._personal_uuid_map = None  # invalidate on reconnect
            self.logger.debug("Successfully connected to Photos library")
            return True
        except (OSError, PermissionError) as e:
            self.logger.error(f"Failed to connect to Photos library: {e}")
            self.logger.error("Make sure Photos is installed and accessible.")
            return False
        except Exception as e:
            raise PhotoLibraryError(f"Unexpected error connecting to Photos library: {e}")
    
    def verify_album(self) -> bool:
        """Verify that the specified album exists in the Photos library."""
        try:
            album_names = []
            smart_albums = []
            shared_album_names = []

            for album in self.photos_db.album_info:
                try:
                    title = album.title
                    if callable(title):
                        title = title()
                    title_str = str(title)
                    album_names.append(title_str)
                    if hasattr(album, 'smart') and album.smart:
                        smart_albums.append(title_str)
                except (AttributeError, TypeError) as e:
                    self.logger.debug(f"Error processing album: {e}")
                    continue

            for album in self.photos_db.album_info_shared:
                try:
                    shared_album_names.append(album.title)
                except (AttributeError, TypeError):
                    continue

            self.logger.info(f"Found {len(album_names)} personal albums, {len(shared_album_names)} shared albums in Photos library")

            for name in album_names:
                if name.lower() == self.album_name.lower():
                    album_type = "Smart Album" if name in smart_albums else "Album"
                    self.logger.info(f"{album_type} '{name}' found in Photos library")
                    return True

            for name in shared_album_names:
                if name.lower() == self.album_name.lower():
                    self.logger.info(f"Shared Album '{name}' found in Photos library")
                    return True

            self.logger.warning(f"Album '{self.album_name}' not found in personal or shared albums.")
            self.logger.info("To use a specific album:")
            self.logger.info("1. Open settings (Cmd+S) and change 'Album Name'")
            self.logger.info("2. Or create a new album/Smart Album in Photos app")
            self.logger.info("Using all photos from library as fallback for now...")
            return True  # Allow fallback

        except (OSError, AttributeError) as e:
            self.logger.error(f"Error verifying album: {e}")
            return True  # Allow fallback
        except Exception as e:
            raise AlbumNotFoundError(f"Unexpected error verifying album '{self.album_name}': {e}")

    def _find_album(self, name: str):
        """Find an album by name, searching personal albums first then shared albums."""
        # photos_db.albums returns strings; album_info returns AlbumInfo objects with .title/.photos
        for album in self.photos_db.album_info:
            try:
                title = album.title
                if callable(title):
                    title = title()
                if str(title).lower() == name.lower():
                    return album
            except (AttributeError, TypeError):
                continue

        for album in self.photos_db.album_info_shared:
            try:
                if album.title.lower() == name.lower():
                    self.logger.info(f"Found '{name}' as a shared album")
                    return album
            except (AttributeError, TypeError):
                continue

        return None

    def _has_active_filters(self) -> bool:
        """Return True if any photo filter (people/places/keywords) is configured."""
        return bool(
            self.config.get('FILTER_PEOPLE', []) or
            self.config.get('FILTER_PLACES', []) or
            self.config.get('FILTER_KEYWORD', [])
        )

    def _get_personal_uuid_map(self) -> dict:
        """Return a UUID→photo lookup for all personal library photos. Cached per DB connection."""
        if self._personal_uuid_map is None:
            self._personal_uuid_map = {p.uuid: p for p in self.photos_db.photos()}
        return self._personal_uuid_map

    def _load_from_album(self, album, log_search: bool = True) -> List[Dict[str, Any]]:
        """Load all photos from an album object (personal or shared), bypassing people/keyword filters.

        For shared albums, photos also present in the personal library are loaded
        from there instead — the personal library version has the full-resolution
        original, while the shared album scope only stores compressed copies.
        """
        photos = []
        try:
            album_photos = album.photos
            if callable(album_photos):
                album_photos = album_photos()

            if not album_photos:
                self.logger.warning(f"Album '{album.title}' has no accessible photos")
                return []

            if log_search:
                self.logger.info(f"Loading {len(album_photos)} photos from album '{album.title}' (filters bypassed)")

            # Build a UUID → personal library photo lookup so we can prefer the
            # full-res personal library version over the shared album's compressed copy.
            personal_by_uuid = self._get_personal_uuid_map()
            upgraded = 0

            for photo in album_photos:
                effective = personal_by_uuid.get(photo.uuid, photo)
                if effective is not photo:
                    upgraded += 1
                photo_data = self._extract_photo_metadata(effective)
                if photo_data:
                    photos.append(photo_data)

            if log_search and upgraded:
                self.logger.info(f"Used full-res personal library version for {upgraded}/{len(album_photos)} photos")

            if self.config.get('shuffle_photos', True):
                random.shuffle(photos)

            self.photos_cache = photos

            if log_search:
                self.logger.info(f"Loaded {len(photos)} photos from album '{album.title}'")

            return photos

        except (OSError, AttributeError, MemoryError) as e:
            self.logger.error(f"Error loading from album '{getattr(album, 'title', '?')}': {e}")
            return []
    
    def _load_combined(self, log_search: bool = True) -> List[Dict[str, Any]]:
        """Load photos from album + people/keyword filters, merged and deduplicated.

        Returns the union: all album photos plus any filter-matched photos from
        the broader library that aren't already in the album.
        """
        seen_uuids = set()
        photos = []

        # First: all photos from the album (no filter restriction), with full-res upgrade.
        album = self._find_album(self.album_name)
        if album:
            try:
                album_photos_raw = album.photos
                if callable(album_photos_raw):
                    album_photos_raw = album_photos_raw()

                if album_photos_raw:
                    personal_by_uuid = self._get_personal_uuid_map()
                    upgraded = 0
                    for photo in album_photos_raw:
                        effective = personal_by_uuid.get(photo.uuid, photo)
                        if effective is not photo:
                            upgraded += 1
                        photo_data = self._extract_photo_metadata(effective)
                        if photo_data and photo_data['uuid'] not in seen_uuids:
                            seen_uuids.add(photo_data['uuid'])
                            photos.append(photo_data)
                    if log_search:
                        self.logger.info(f"Combined: {len(photos)} photos from album '{self.album_name}'")
                    if log_search and upgraded:
                        self.logger.info(f"Used full-res personal library version for {upgraded}/{len(album_photos_raw)} album photos")
            except (OSError, AttributeError, MemoryError) as e:
                self.logger.error(f"Combined load: error reading album '{self.album_name}': {e}")
        else:
            self.logger.warning(f"Album '{self.album_name}' not found in combined mode — using filters only")

        # Second: filter-matched photos from the broader library not already included.
        filter_photos = self._load_photos_with_filters(log_search=log_search)
        added = 0
        for p in filter_photos:
            if p['uuid'] not in seen_uuids:
                seen_uuids.add(p['uuid'])
                photos.append(p)
                added += 1

        if log_search:
            self.logger.info(f"Combined: added {added} filter-matched photos, {len(photos)} total")

        if self.config.get('shuffle_photos', True):
            random.shuffle(photos)

        self.photos_cache = photos
        return photos

    def load_photos(self) -> List[Dict[str, Any]]:
        """Load photos from album + filters (combined), album only, filters only, or all."""
        if not self.photos_db:
            if not self._connect_to_photos():
                return []

        try:
            use_filters = self._has_active_filters()

            if self.album_name and use_filters:
                # Both configured: album photos that match the filters (intersection)
                return self._load_combined()

            if self.album_name:
                # Album only
                album = self._find_album(self.album_name)
                if album:
                    return self._load_from_album(album)
                self.logger.warning(f"Album '{self.album_name}' not found — falling back to full library")
                return self._load_photos_with_filters()

            # Filters only (or neither — loads full library)
            return self._load_photos_with_filters()

        except (OSError, MemoryError) as e:
            self.logger.error(f"Error loading photos: {e}")
            return []
        except Exception as e:
            raise PhotoLoadError(f"Unexpected error loading photos: {e}")
    
    def _unanalyzed_recent_uuids(self, photos) -> set:
        """UUIDs of recent photos Photos hasn't run face analysis on yet.

        A people filter can't match these (no faces detected, so no person assigned), which
        silently hides new photos until Photos catches up. Admit recent ones instead.
        """
        days = self.config.get('include_unanalyzed_recent_days', 7) or 0
        if days <= 0:
            return set()
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        out = set()
        for p in photos:
            try:
                d = p.date
                if d.tzinfo is None:
                    d = d.replace(tzinfo=timezone.utc)
                if d >= cutoff and not p.face_info and not p.persons:
                    out.add(p.uuid)
            except (AttributeError, TypeError, ValueError):
                continue
        return out

    def _load_photos_with_filters(self, log_search: bool = True) -> List[Dict[str, Any]]:
        """Load photos using configured filters (people, places, keywords).

        Filter logic (FILTER_AND_OR):
        - AND: photo must match ALL active filter types (e.g., person AND place)
        - OR:  photo must match ANY active filter type
        Within a single filter type, multiple values always use OR
        (e.g., ["Alice", "Bob"] matches photos with Alice OR Bob).
        """
        try:
            # Get filter configurations
            filter_people_names = self.config.get('FILTER_PEOPLE', [])
            filter_places = self.config.get('FILTER_PLACES', [])
            filter_keywords = self.config.get('FILTER_KEYWORD', [])
            filter_logic = self.config.get('FILTER_AND_OR', 'AND')

            # Log active filters
            if log_search:
                total_library_count = len(list(self.photos_db.photos()))
                self.logger.info(f"Photo library: {total_library_count} total items (photos + videos)")
                filters = []
                if filter_people_names:
                    filters.append(f"people={filter_people_names}")
                if filter_places:
                    filters.append(f"places={filter_places}")
                if filter_keywords:
                    filters.append(f"keywords={filter_keywords}")
                filter_str = f" {filter_logic} ".join(filters) if filters else "None"
                self.logger.info(f"Filters: {filter_str}")

            # Step 1: Build people UUID set via osxphotos direct search
            people_uuids = None
            if filter_people_names:
                people_uuids = set()
                for person_name in filter_people_names:
                    try:
                        person_photos = self.photos_db.photos(persons=[person_name.strip()])
                        people_uuids.update(p.uuid for p in person_photos)
                        self.logger.debug(f"Found {len(person_photos)} photos with person '{person_name}'")
                    except (OSError, AttributeError, ValueError) as e:
                        self.logger.warning(f"Error searching for person '{person_name}': {e}")
                unanalyzed = self._unanalyzed_recent_uuids(self.photos_db.photos())
                if unanalyzed:
                    self.logger.info(f"People filter: also admitting {len(unanalyzed - people_uuids)} recent "
                                     f"photos not yet face-analyzed by Photos")
                    people_uuids |= unanalyzed
                self.logger.debug(f"People filter: {len(people_uuids)} unique photos")

            # Determine candidate set:
            # - AND mode with only people filter: use people-matched photos (faster)
            # - OR mode with multiple filters: must scan full library
            has_other_filters = bool(filter_places or filter_keywords)
            if filter_people_names and not (filter_logic == 'OR' and has_other_filters):
                # AND mode or people-only: start from people-matched photos
                all_photos = [p for p in self.photos_db.photos() if p.uuid in people_uuids]
            else:
                all_photos = list(self.photos_db.photos())

            # Step 2: Apply places and keywords filters with FILTER_AND_OR logic
            photos = []
            processed_count = 0
            rejected_count = 0
            for photo in all_photos:
                try:
                    # Evaluate each active filter type
                    results = []
                    if filter_people_names:
                        results.append(photo.uuid in people_uuids if people_uuids else False)
                    if filter_places:
                        results.append(self._check_places_filter(photo, filter_places, 'OR'))
                    if filter_keywords:
                        results.append(self._check_keywords_filter(photo, filter_keywords))

                    # Combine results using configured logic
                    if filter_logic == 'AND':
                        passes_filter = all(results)
                    else:  # OR
                        passes_filter = any(results)

                    if passes_filter:
                        photo_data = self._extract_photo_metadata(photo)
                        if photo_data:
                            photos.append(photo_data)
                        else:
                            rejected_count += 1

                except (AttributeError, OSError, ValueError) as e:
                    self.logger.debug(f"Error filtering photo: {e}")
                    rejected_count += 1
                    continue

                processed_count += 1
                if processed_count % self.config.get('progress_log_interval') == 0:
                    self.logger.debug(f"Processed {processed_count}/{len(all_photos)} photos, found {len(photos)} matches")
            
            # Use all available photos - no need to limit since they're all locally cached
            if self.config.get('shuffle_photos', True):
                random.shuffle(photos)
                self.logger.debug(f"Using all {len(photos)} photos in random order")

            if log_search:
                matched_count = len(all_photos)
                # DIAGNOSTIC: Count final videos vs photos after all filtering
                final_videos = [p for p in photos if p.get('media_type') == 'video']
                final_images = [p for p in photos if p.get('media_type') == 'image']
                final_live = [p for p in photos if p.get('media_type') == 'live_photo']
                self.logger.info(f"Filter results: {matched_count} items matched filters, {len(photos)} loaded ({rejected_count} rejected)")
                self.logger.info(f"Final media breakdown: {len(final_images)} images, {len(final_videos)} videos, {len(final_live)} live photos")
            
            # Clear any existing cache and force fresh load
            old_cache_count = len(self.photos_cache) if self.photos_cache else 0
            self.photos_cache = photos
            
            if log_search:
                new_count = len(photos) - old_cache_count
                if new_count > 0:
                    self.logger.info(f"Cache status: {len(photos)} items in cache ({new_count} new this session)")
                else:
                    self.logger.info(f"Cache status: {len(photos)} items in cache (0 new this session)")
            
            return photos
            
        except (OSError, MemoryError) as e:
            self.logger.error(f"Error applying filters: {e}")
            return []
        except Exception as e:
            raise PhotoLoadError(f"Unexpected error applying filters: {e}")
    
    def _check_places_filter(self, photo, filter_places, logic):
        """Check if photo matches places filter with substring matching."""
        if not hasattr(photo, 'place') or not photo.place:
            return False
        
        place_name = getattr(photo.place, 'name', str(photo.place))
        if not place_name or place_name == 'None':
            return False
        
        place_name_lower = place_name.lower()
        
        if logic == 'AND':
            # All place filters must match
            return all(place_filter.lower() in place_name_lower for place_filter in filter_places)
        else:  # OR
            # Any place filter must match
            return any(place_filter.lower() in place_name_lower for place_filter in filter_places)
    
    def _check_keywords_filter(self, photo, filter_keywords):
        """Check if photo matches keywords filter."""
        if not hasattr(photo, 'keywords') or not photo.keywords:
            return False
        
        photo_keywords = [k.lower() for k in photo.keywords]
        return any(keyword.lower() in photo_keywords for keyword in filter_keywords)
    
    def _extract_photo_metadata(self, photo) -> Optional[Dict[str, Any]]:
        """Extract metadata from a photo object."""
        try:
            # Skip hidden photos and RAW images
            if photo.hidden or photo.has_raw:
                self.logger.debug(f"[EXTRACT-DEBUG] Rejecting {photo.filename}: hidden={photo.hidden}, has_raw={photo.has_raw}")
                return None

            # Determine media type
            media_type = 'image'
            if photo.ismovie:
                media_type = 'video'
            elif photo.live_photo:
                media_type = 'live_photo'

            # Get basic photo information with error handling
            photo_date = getattr(photo, 'date', None)
            date_str = None
            if photo_date:
                try:
                    date_str = photo_date.isoformat()
                except Exception:
                    date_str = str(photo_date)

            photo_data = {
                'uuid': photo.uuid,
                'filename': photo.filename,
                'path': photo.path,
                'media_type': media_type,
                'date_taken': photo_date,
                'date': date_str,
                'width': photo.width,
                'height': photo.height,
                'orientation': 'landscape', # default
                'exif_orientation': 1 # default
            }

            # Try to get EXIF orientation from osxphotos
            try:
                if hasattr(photo, 'exif_info') and photo.exif_info:
                    exif_info = photo.exif_info
                    if hasattr(exif_info, 'orientation'):
                        photo_data['exif_orientation'] = exif_info.orientation
                    elif hasattr(exif_info, 'get'):
                        photo_data['exif_orientation'] = exif_info.get('Orientation', 1)
            except (AttributeError, KeyError, ValueError) as e:
                self.logger.debug(f"Could not extract EXIF orientation: {e}")

            # Determine orientation safely
            if photo_data['width'] and photo_data['height']:
                photo_data['orientation'] = self._determine_orientation(photo_data['width'], photo_data['height'])

            # Extract GPS coordinates if available
            try:
                if hasattr(photo, 'location') and photo.location:
                    photo_data['gps_coordinates'] = {
                        'latitude': photo.location[0],
                        'longitude': photo.location[1]
                    }
            except (AttributeError, TypeError):
                pass  # GPS not available

            # Handle photos/videos that need to be exported from Apple Photos
            if not photo_data['path'] or photo_data['path'] == '':
                self.logger.debug(f"[EXTRACT-DEBUG] {photo_data['filename']}: path is empty, media_type={media_type}, hasattr(export)={hasattr(photo, 'export')}")
                
                # Check if photo is missing (in iCloud but not downloadable)
                is_missing = getattr(photo, 'ismissing', False)
                if is_missing:
                    # Try to use derivative/thumbnail as fallback for missing photos
                    if hasattr(photo, 'path_derivatives') and photo.path_derivatives:
                        import os
                        # Use the largest derivative (usually the last one)
                        for derivative_path in reversed(photo.path_derivatives):
                            if os.path.exists(derivative_path):
                                photo_data['path'] = derivative_path
                                photo_data['is_derivative'] = True
                                self.logger.debug(f"[EXTRACT-DEBUG] Using derivative for missing {media_type}: {photo_data.get('filename', 'unknown')} -> {os.path.basename(derivative_path)}")
                                break
                        
                        # If we found a derivative, use it — but only downgrade a
                        # video to image when the derivative is a still (e.g. JPEG
                        # thumbnail). A .mov/.mp4 derivative is still playable video.
                        if photo_data.get('path'):
                            if photo_data['media_type'] == 'video':
                                _, ext = os.path.splitext(photo_data['path'])
                                if ext.lower() not in {'.mov', '.mp4', '.m4v', '.avi', '.mkv'}:
                                    photo_data['media_type'] = 'image'
                                    self.logger.debug(f"[EXTRACT-DEBUG] Downgraded video to image (still derivative): {photo_data['filename']}")
                            return photo_data
                    
                    # No derivatives available, reject the photo
                    self.logger.debug(f"[EXTRACT-DEBUG] Rejecting {media_type} - ismissing=True and no derivatives available: {photo_data.get('filename', 'unknown')}")
                    return None
                
                if hasattr(photo, 'export'):
                    # For photos/videos without direct paths, we'll handle export during display
                    photo_data['needs_export'] = True
                    photo_data['osxphoto_object'] = photo  # Store reference for export
                    self.logger.debug(f"[EXTRACT-DEBUG] {media_type} needs export: {photo_data.get('filename', 'unknown')}")
                else:
                    self.logger.debug(f"[EXTRACT-DEBUG] Rejecting {media_type} due to missing path and no export capability: {photo_data.get('filename', 'unknown')}")
                    return None

            self.logger.debug(f"[EXTRACT-DEBUG] Returning photo_data for {photo_data['filename']}: needs_export={photo_data.get('needs_export', False)}")
            return photo_data

        except (OSError, AttributeError, ValueError) as e:
            self.logger.warning(f"Error extracting metadata for photo {photo.filename if hasattr(photo, 'filename') else 'unknown'}: {e}")
            return None
        except Exception as e:
            raise PhotoMetadataError(f"Unexpected error extracting photo metadata: {e}")
    
    def _determine_orientation(self, width: int, height: int) -> str:
        """Determine photo orientation based on dimensions."""
        if height > width:
            return 'portrait'
        else:
            return 'landscape'
    
    def get_cached_photos(self) -> List[Dict[str, Any]]:
        """Get cached photos list."""
        return list(self.photos_cache or [])
    
    def get_photo_count(self) -> int:
        """Get total number of photos in cache."""
        return len(self.photos_cache or [])
    
    def get_photo_by_index(self, index: int) -> Optional[Dict[str, Any]]:
        """Get photo by index (0-based)."""
        cache = self.photos_cache or []
        if 0 <= index < len(cache):
            return cache[index]
        return None
    
    # ---- replacing the photo list (filter changes) ---------------------------------------------
    def load_photos_off_thread(self) -> List[Dict[str, Any]]:
        """Load the full photo list (album + filters, exactly like startup) WITHOUT touching the
        live cache, so it is safe to call from a background thread. Hand the result to
        stage_replacement()."""
        photos = self._make_scratch_manager().load_photos()
        if photos:
            self.mark_library_checked()
        return photos

    def mark_library_checked(self) -> None:
        """Record that the Photos library was just queried (shown in Settings as 'last check')."""
        self._last_refresh_check = datetime.now()

    def stage_replacement(self, new_photos) -> bool:
        """Offer a freshly loaded list from ANY thread; apply_staged() swaps it in on the main
        thread. An empty list is refused so a bad filter can't blank the frame."""
        if not new_photos:
            self.logger.warning("Filter reload matched no photos; keeping the current photo list")
            return False
        with self._staged_lock:
            self._staged_cache = list(new_photos)
        return True

    def apply_staged(self) -> Optional[int]:
        """Main thread: swap in a staged list. Returns the new photo count, or None if nothing staged."""
        with self._staged_lock:
            staged, self._staged_cache = self._staged_cache, None
        if staged is None:
            return None
        self.photos_cache = staged
        self._bag, self._bag_len, self._bag_sig = [], 0, None
        self._last_bag_idx = None
        self._otd_key = None
        self.logger.info(f"Photo list replaced: {len(staged)} photos")
        return len(staged)

    # ---- photo selection ---------------------------------------------------------------
    def is_blocked(self, photo) -> bool:
        uuid = photo.get('uuid') if isinstance(photo, dict) else photo
        return bool(uuid) and uuid in self.blocklist

    def is_excluded(self, photo) -> bool:
        """Blocked by the user, or quarantined/locked by the health tracker."""
        uuid = photo.get('uuid') if isinstance(photo, dict) else photo
        return bool(uuid) and (uuid in self.blocklist or self.photo_health.is_excluded(uuid))

    def attach_health(self, path_config=None, config=None) -> None:
        """Build the real PlayedLog + PhotoHealth. Called once by the controller at startup."""
        if self.played_log is not None:
            return                      # already attached: never leak a second writer thread
        path_config = path_config or self.path_config
        config = config if config is not None else self.config
        enabled = bool(config.get('PLAYED_LOG_ENABLED', True))
        path = (path_config.get_custom_path('.photo_slideshow_played.db', 'cache')
                if enabled else None)
        log = PlayedLog(path, retention_days=int(config.get('PLAYED_LOG_RETENTION_DAYS', 365)))
        self.played_log = log if enabled else None
        self.photo_health = PhotoHealth(
            log if enabled else None,
            strikes=int(config.get('QUARANTINE_AFTER_FAILURES', 3)),
            retry_days=int(config.get('QUARANTINE_RETRY_DAYS', 7)))

    def reinstate_due(self, min_interval: float = 60.0) -> int:
        """Put photos whose quarantine has expired back into the shuffle bag (at random spots)."""
        now = time.monotonic()
        if now - self._last_reinstate < min_interval:
            return 0
        self._last_reinstate = now
        due = self.photo_health.due_for_retry()
        # Reinsert once per probation: remember (uuid, quarantined_at); a new episode or a
        # success/unlock changes or drops the key, allowing a fresh reinstatement.
        keys = {u: self.photo_health.quarantined_at(u) for u in due}
        self._reinstated = {u: q for u, q in self._reinstated.items() if keys.get(u) == q}
        due = {u for u in due if self._reinstated.get(u) != keys[u]}
        if not due:
            return 0
        cache = self.photos_cache or []
        self._refresh_bag(cache)
        in_bag = set(self._bag)
        n = 0
        for i, photo in enumerate(cache):
            if photo.get('uuid') in due and i not in in_bag:
                self._bag.insert(random.randint(0, len(self._bag)), i)
                n += 1
        for u in due:
            self._reinstated[u] = keys[u]
        return n

    def reinstate_uuid(self, uuid: str) -> bool:
        """Put one photo (e.g. just unlocked/unblocked) back into the bag, once. True if inserted."""
        if not uuid:
            return False
        cache = self.photos_cache or []
        self._refresh_bag(cache)
        if uuid in self.blocklist or self.photo_health.is_excluded(uuid):
            return False
        in_bag = set(self._bag)
        for i, photo in enumerate(cache):
            if photo.get('uuid') == uuid:
                if i in in_bag:
                    return False
                self._bag.insert(random.randint(0, len(self._bag)), i)
                return True
        return False

    def _now(self) -> datetime:
        """Current local time (naive). Tests patch this for determinism."""
        return datetime.now()

    def _recent_settings(self):
        """(days, weight) when recent weighting is active, else None."""
        try:
            if not self.config.get('RECENT_SHUFFLE_ENABLED', True):
                return None
            days = max(1, int(self.config.get('RECENT_SHUFFLE_DAYS', 30)))
            weight = max(1, min(10, int(self.config.get('RECENT_SHUFFLE_WEIGHT', 3))))
        except (TypeError, ValueError):
            return None
        return (days, weight) if weight > 1 else None

    @staticmethod
    def _is_recent(photo, now: datetime, days: int = 30) -> bool:
        """True if the photo was taken within `days` before `now` (or up to a day ahead).

        Tolerates tz-aware/naive datetimes, None, non-datetimes and absurd dates."""
        try:
            d = photo.get('date_taken') if isinstance(photo, dict) else None
            if not isinstance(d, datetime):
                return False
            if d.tzinfo is not None:
                d = d.astimezone().replace(tzinfo=None)
            if now.tzinfo is not None:
                now = now.astimezone().replace(tzinfo=None)
            return now - timedelta(days=days) <= d <= now + timedelta(days=1)
        except (OverflowError, OSError, ValueError, TypeError, AttributeError):
            return False

    def _anniversary_weight(self) -> int:
        """Shuffle copies of an exact-anniversary photo (1 = no boost)."""
        try:
            return max(1, min(10, int(self.config.get('ANNIVERSARY_BOOST', 1))))
        except (TypeError, ValueError):
            return 1

    def _build_bag(self, cache: List[Dict[str, Any]], start: int = 0) -> List[int]:
        """Shuffled indices start..len(cache)-1: each once; recent and anniversary photos more often
        (a photo that is both gets the larger of the two weights)."""
        idxs = list(range(start, len(cache)))
        rs = self._recent_settings()
        aw = self._anniversary_weight()
        if rs or aw > 1:
            now = self._now()
            for i in range(start, len(cache)):
                w = 1
                if rs and self._is_recent(cache[i], now, rs[0]):
                    w = rs[1]
                if aw > 1 and is_anniversary(cache[i], now):
                    w = max(w, aw)
                idxs += [i] * (w - 1)
        random.shuffle(idxs)
        return idxs

    def _boost_anniversaries_if_new_day(self, cache: List[Dict[str, Any]]) -> None:
        """A shuffle cycle can span days: when the date rolls over, mix today's anniversary photos
        into the remaining bag (extra copies), so they show on their day, not weeks later."""
        now = self._now()
        today = now.date()
        previous, self._bag_day = self._bag_day, today
        aw = self._anniversary_weight()
        if previous is None or previous == today or aw <= 1:
            return
        for i, p in enumerate(cache):
            if is_anniversary(p, now) and not self.is_excluded(p):
                for _ in range(aw):
                    self._bag.insert(random.randint(0, len(self._bag)), i)

    def _refresh_bag(self, cache: List[Dict[str, Any]]) -> None:
        """Keep the shuffle bag consistent with the cache (which only ever grows in place)."""
        n = len(cache)
        sig = cache[0].get('uuid') if n else None
        if sig != self._bag_sig or n < self._bag_len:
            # Different list (filters changed / reload) or it shrank: start a fresh cycle.
            self._bag = self._build_bag(cache)
            self._last_bag_idx = None
            self._bag_day = self._now().date()
        elif n > self._bag_len:
            # New photos were appended: mix them into the remaining bag at random positions.
            for idx in self._build_bag(cache, self._bag_len):
                self._bag.insert(random.randint(0, len(self._bag)), idx)
            self._boost_anniversaries_if_new_day(cache)
        else:
            self._boost_anniversaries_if_new_day(cache)
        self._bag_sig, self._bag_len = sig, n

    def _next_from_bag(self, cache: List[Dict[str, Any]]) -> int:
        """Next index with no repeats until every photo has been shown once (skips excluded).

        Never the same index twice in a row unless it is the only eligible candidate."""
        self._refresh_bag(cache)
        last = self._last_bag_idx
        deferred: List[int] = []
        for _ in range(2):                       # at most one refill
            while self._bag:
                idx = self._bag.pop()
                if idx >= len(cache) or self.is_excluded(cache[idx]):
                    continue
                if idx == last:
                    deferred.append(idx)         # same as previous pick: try later
                    continue
                for d in deferred:
                    self._bag.insert(random.randint(0, len(self._bag)), d)
                self._last_bag_idx = idx
                return idx
            self._bag = self._build_bag(cache)
            if deferred:
                deferred = deferred[:1]          # extra weighted copies are dropped
        if deferred:                             # the only eligible photo
            return deferred[0]
        return self._fallback_index(cache)   # everything excluded: don't loop forever

    def _fallback_index(self, cache) -> int:
        """Nothing eligible from the usual paths: prefer any non-excluded photo, else anything."""
        ok = [i for i, p in enumerate(cache) if not self.is_excluded(p)]
        return random.choice(ok) if ok else random.randint(0, len(cache) - 1)

    def _consume_from_bag(self, idx: int) -> None:
        """Photos shown some other way (as a pair partner, as a memory) count as shown this cycle."""
        try:
            self._bag.remove(idx)
        except ValueError:
            pass

    def get_random_photo_index(self) -> int:
        """Pick the next photo: optionally an "On this day" memory, else the no-repeat bag."""
        cache = self.photos_cache or []
        if not cache:
            return 0
        mode = str(self.config.get('ON_THIS_DAY_MODE', 'off')).lower()
        if mode in ('mixed', 'only'):
            weight = 1.0 if mode == 'only' else float(self.config.get('ON_THIS_DAY_WEIGHT', 0.25))
            if random.random() < weight:
                idx = self.get_on_this_day_index()
                if idx is not None:
                    return idx
        if self.config.get('SMART_SHUFFLE', True):
            return self._next_from_bag(cache)
        for _ in range(20):
            idx = random.randint(0, len(cache) - 1)
            if not self.is_excluded(cache[idx]):
                return idx
        return self._fallback_index(cache)

    def _on_this_day_map(self, cache) -> Dict[tuple, List[int]]:
        key = (id(cache), len(cache))
        if key != self._otd_key:
            by_day: Dict[tuple, List[int]] = {}
            for i, p in enumerate(cache):
                d = p.get('date_taken')
                if isinstance(d, datetime):
                    by_day.setdefault((d.month, d.day), []).append(i)
            self._otd_by_day, self._otd_key = by_day, key
        return self._otd_by_day

    def get_on_this_day_index(self, today: Optional[datetime] = None) -> Optional[int]:
        """A random photo taken within +-ON_THIS_DAY_WINDOW_DAYS of today in an earlier year."""
        cache = self.photos_cache or []
        if not cache:
            return None
        today = today or datetime.now()
        window = max(0, int(self.config.get('ON_THIS_DAY_WINDOW_DAYS', 3)))
        by_day = self._on_this_day_map(cache)
        candidates = []
        for offset in range(-window, window + 1):
            day = today + timedelta(days=offset)
            for i in by_day.get((day.month, day.day), ()):
                if i >= len(cache):
                    continue
                taken = cache[i].get('date_taken')
                if taken.year != today.year and not self.is_excluded(cache[i]):
                    candidates.append(i)
        if not candidates:
            return None
        fresh = [i for i in candidates if cache[i].get('uuid') not in self._recent_otd]
        choice = random.choice(fresh or candidates)
        self._recent_otd.append(cache[choice].get('uuid'))
        self._consume_from_bag(choice)
        return choice

    def _get_random_portrait_index_by_type(self, media_types: List[str]) -> Optional[int]:
        """A random portrait index for the given media types: never blocked, not recently used."""
        cache = self.photos_cache or []
        portrait_indices = [i for i, photo in enumerate(cache)
                            if photo.get('orientation') == 'portrait'
                            and photo.get('media_type') in media_types
                            and not self.is_excluded(photo)]
        if not portrait_indices:
            return None
        # Prefer portraits that haven't been shown yet in this shuffle cycle, then ones not
        # used as a partner recently, so a pair never repeats a photo before the cycle ends.
        self._refresh_bag(cache)
        unseen = set(self._bag)
        fresh = [i for i in portrait_indices
                 if i in unseen and cache[i].get('uuid') not in self._recent_partners]
        fresh = fresh or [i for i in portrait_indices if cache[i].get('uuid') not in self._recent_partners]
        choice = random.choice(fresh or portrait_indices)
        self._recent_partners.append(cache[choice].get('uuid'))
        self._consume_from_bag(choice)
        return choice

    def get_random_portrait_image_index(self) -> Optional[int]:
        """Get a random portrait image index."""
        return self._get_random_portrait_index_by_type(['image'])

    def get_random_portrait_video_index(self) -> Optional[int]:
        """Get a random portrait video or live photo index."""
        return self._get_random_portrait_index_by_type(['video', 'live_photo'])

    def get_random_portrait_index(self) -> Optional[int]:
        """Get a random portrait photo index, or None if no portraits available."""
        return self._get_random_portrait_index_by_type(['image', 'video', 'live_photo'])
    
    def check_and_load_new_photos(self) -> bool:
        """Check for new photos and load them incrementally. Returns True if new photos were loaded.

        Always re-queries the Photos library when the refresh interval has elapsed,
        so new photos added directly to Apple Photos are picked up automatically.
        The signal file from download scripts can also trigger an early refresh.
        """
        # Check if a download script wrote a signal file (triggers immediate refresh)
        signal_triggered = self.cache_manager.check_for_new_photos() is not None

        # First call happens right after the startup load, which is already fresh:
        # just start the interval clock instead of re-querying the whole library.
        if self.last_cache_check is None:
            self.last_cache_check = datetime.now(timezone.utc)
            return False

        # Also refresh on the regular interval, regardless of signal file
        if not signal_triggered and not self.cache_manager.should_check_cache(self.last_cache_check):
            return False

        # Re-query the library in an isolated scratch manager and MERGE the result.
        # The loaders shuffle and replace photos_cache, which would invalidate every
        # index held in slide history ("back" would show different photos), so the live
        # cache is only ever appended to / updated in place (see _merge_fresh).
        old_count = len(self.photos_cache or [])
        self.logger.debug(f"Checking for new photos (had {old_count} photos)")

        try:
            scratch = self._make_scratch_manager()
            scratch.load_photos()
            added = self._merge_fresh(scratch.photos_cache or [])
            if added and scratch.photos_db is not None:
                self.photos_db = scratch.photos_db
        except Exception as e:
            self.logger.error(f"Check for new photos failed: {e}")
            added = 0

        self.last_cache_check = datetime.now(timezone.utc)
        if added:
            self.logger.info(f"Cache updated: +{added} items (now {len(self.photos_cache)} total)")
            return True
        return False

    def _merge_fresh(self, fresh: List[Dict[str, Any]]) -> int:
        """Merge freshly queried photos into the live cache without moving anything.

        - Entries that were unavailable (iCloud-only) are replaced in place when the
          fresh copy is available, so slide-history indices stay valid.
        - Photos not already cached (by UUID) are appended.
        Copy-on-write: a new list is built and swapped in with one assignment, so the
        display thread never sees a half-updated list. Returns the number appended.
        """
        current = self.photos_cache or []
        by_uuid = {p.get('uuid'): p for p in fresh}
        merged = list(current)
        for i, p in enumerate(merged):
            f = by_uuid.get(p.get('uuid'))
            if f is not None and self._is_unavailable(p) and not self._is_unavailable(f):
                merged[i] = f
        known = {p.get('uuid') for p in merged}
        new = [p for p in fresh if p.get('uuid') not in known]
        merged.extend(new)
        if new or merged != current:
            self._newest_cache_key = None  # contents changed; recompute newest date
            self.photos_cache = merged
        return len(new)

    def _make_scratch_manager(self) -> "PhotoManager":
        """Create an isolated PhotoManager used to re-query the library."""
        return PhotoManager(self.config, self.path_config)

    def maybe_start_daily_refresh(self) -> None:
        """Cheap check, safe on the display thread: start a background refresh if one is due."""
        if time.time() < self._next_refresh_at:
            return
        with self._refresh_lock:
            if self._refresh_running or time.time() < self._next_refresh_at:
                return
            self._refresh_running = True
        self._refresh_thread = threading.Thread(
            target=self.refresh_new_photos, name="daily-photo-refresh", daemon=True)
        self._refresh_thread.start()

    @staticmethod
    def _is_unavailable(item) -> bool:
        """True if a cache entry's original file isn't on disk (iCloud-only)."""
        if isinstance(item, dict):
            path = item.get('path')
            return bool(item.get('needs_export')) or not path or not os.path.exists(path)
        path = getattr(item, 'path', None)
        return bool(getattr(item, 'ismissing', False)) or not path or not os.path.exists(path)

    @staticmethod
    def _export_with_download(photo, dest: str, timeout: int = 120) -> bool:
        """Export via PhotoKit, which makes Photos download the original from iCloud."""
        opts = osxphotos.ExportOptions(download_missing=True, use_photokit=True, overwrite=True,
                                       timeout=timeout)
        results = osxphotos.PhotoExporter(photo).export(dest, options=opts)
        return bool(results.exported) and not results.error

    def _download_missing_originals(self, scratch) -> int:
        """Ask Photos (via PhotoKit) to download every matching original not on disk.

        Returns the number successfully downloaded. Never raises.
        """
        try:
            # Only iCloud assets in the personal library can be fetched. Shared-album items
            # and items never uploaded to iCloud can't, and each attempt would just time out.
            candidates = [p for p in scratch._get_filtered_photos_including_missing()
                          if not getattr(p, 'hidden', False) and self._is_unavailable(p)
                          and getattr(p, 'iscloudasset', False) and not getattr(p, 'shared', False)]
        except Exception as e:
            self.logger.error(f"Could not list missing originals: {e}")
            return 0
        if not candidates:
            return 0
        self.logger.info(f"Downloading {len(candidates)} missing originals from iCloud")
        done = 0
        failures_in_a_row = 0
        for n, photo in enumerate(candidates, 1):
            if failures_in_a_row >= 5:
                self.logger.warning("Stopping downloads after 5 consecutive failures (Photos not responding?)")
                break
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    if self._export_with_download(photo, tmp):
                        done += 1
                        failures_in_a_row = 0
                    else:
                        failures_in_a_row += 1
            except Exception as e:
                failures_in_a_row += 1
                self.logger.warning(f"Download failed for {getattr(photo, 'uuid', '?')}: {e}")
            if n % 25 == 0:
                self.logger.info(f"Download progress: {n}/{len(candidates)} ({done} ok)")
        self.logger.info(f"Downloaded {done}/{len(candidates)} missing originals")
        return done

    def refresh_new_photos(self) -> int:
        """Re-query the library and append photos not already cached.

        Append-only so indices held in slide history stay valid. Never raises.
        Returns the number of photos added.
        """
        with self._refresh_lock:
            self._refresh_running = True
        added = 0
        started = time.time()
        try:
            scratch = self._make_scratch_manager()
            scratch.load_photos()
            downloaded = self._download_missing_originals(scratch)
            if downloaded:
                # Re-query so paths/availability reflect the newly downloaded originals
                scratch = self._make_scratch_manager()
                scratch.load_photos()
            fresh = scratch.photos_cache or []
            added = self._merge_fresh(fresh)
            if fresh and scratch.photos_db is not None:
                self.photos_db = scratch.photos_db
            self._last_refresh_check = datetime.now()
            self._next_refresh_at = time.time() + self._refresh_interval
            self.logger.info(f"Daily refresh: {added} new items added "
                             f"({len(self.photos_cache)} total, {time.time() - started:.1f}s)")
        except Exception as e:
            self.logger.error(f"Daily photo refresh failed: {e}")
            self._next_refresh_at = time.time() + 3600
        finally:
            with self._refresh_lock:
                self._refresh_running = False
        return added

    def get_last_refresh_check(self) -> Optional[datetime]:
        """When the library was last queried: at startup, by a filter reload, or by the daily refresh."""
        return self._last_refresh_check

    def get_newest_photo_date(self) -> Optional[datetime]:
        """Capture date of the most recent item in the cache (None if unknown)."""
        cache = self.photos_cache
        if not cache:
            return None
        key = (id(cache), len(cache))
        if key == self._newest_cache_key:
            return self._newest_cache_value
        best, best_ts = None, None
        for p in cache:
            # Only count items whose original is actually on this Mac
            path = p.get('path')
            if p.get('needs_export') or p.get('is_derivative') or (path and not os.path.exists(path)):
                continue
            d = p.get('date_taken')
            if not isinstance(d, datetime):
                continue
            try:
                ts = d.timestamp()
            except (OverflowError, OSError, ValueError):
                continue
            if best_ts is None or ts > best_ts:
                best, best_ts = d, ts
        self._newest_cache_key, self._newest_cache_value = key, best
        return best

    def refresh_photos(self) -> List[Dict[str, Any]]:
        """Refresh photos from the album."""
        self.logger.info("Refreshing photos from album")
        return self.load_photos()
    
    def _get_filtered_photos_including_missing(self) -> List[Any]:
        """
        Get all photos that match slideshow filters, including those with missing local files.
        Returns raw osxphotos photo objects, not metadata dictionaries.
        """
        try:
            if not self._connect_to_photos():
                return []
            
            # Get filter configurations
            filter_people_names = self.config.get('FILTER_PEOPLE', [])
            filter_places = self.config.get('FILTER_PLACES', [])
            filter_keywords = self.config.get('FILTER_KEYWORD', [])
            
            # Use direct osxphotos search for people if specified
            if filter_people_names:
                self.logger.info(f"Getting all photos (including missing) for people: {filter_people_names}")
                
                # Get photos using direct search
                filtered_photos = []
                for person_name in filter_people_names:
                    try:
                        person_photos = self.photos_db.photos(persons=[person_name.strip()])
                        filtered_photos.extend(person_photos)
                        self.logger.info(f"Found {len(person_photos)} photos with person '{person_name}' (including missing)")
                    except Exception as e:
                        self.logger.warning(f"Error searching for person '{person_name}': {e}")
                
                # Remove duplicates while preserving order
                seen_uuids = set()
                unique_photos = []
                for photo in filtered_photos:
                    if photo.uuid not in seen_uuids:
                        unique_photos.append(photo)
                        seen_uuids.add(photo.uuid)
                
                all_photos = unique_photos
            else:
                all_photos = list(self.photos_db.photos())
            
            # Apply places, keywords, and hidden filters using FILTER_AND_OR logic
            filter_logic = self.config.get('FILTER_AND_OR', 'AND')
            filtered_photos = []
            for photo in all_photos:
                try:
                    # Skip hidden photos
                    if photo.hidden:
                        continue

                    results = []
                    if filter_people_names:
                        results.append(True)  # Already filtered by people above
                    if filter_places:
                        results.append(self._check_places_filter(photo, filter_places, 'OR'))
                    if filter_keywords:
                        results.append(self._check_keywords_filter(photo, filter_keywords))

                    passes = all(results) if filter_logic == 'AND' else any(results)
                    if passes:
                        filtered_photos.append(photo)
                        
                except Exception as e:
                    self.logger.debug(f"Error filtering photo: {e}")
                    continue
            
            self.logger.info(f"Found {len(filtered_photos)} photos matching filters (including missing local files)")
            return filtered_photos
            
        except Exception as e:
            self.logger.error(f"Error getting filtered photos including missing: {e}")
            return []
    
    def is_video_supported(self) -> bool:
        """Check if video processing is available."""
        return self.video_support_enabled and self.video_manager is not None
    
    def get_supported_video_formats(self) -> List[str]:
        """Get list of supported video formats."""
        if self.is_video_supported():
            return self.video_manager.get_supported_formats()
        return []
    
    def validate_video_file(self, file_path: str) -> bool:
        """Validate a video file for slideshow compatibility."""
        if not self.is_video_supported():
            return False
        return self.video_manager.validate_video_file(file_path)
    
    def get_video_metadata(self, photo_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Get video metadata for a photo if it's a video."""
        if not self.video_support_enabled:
            return None
            
        if photo_data.get('media_type') != 'video':
            return None
            
        video_path = photo_data.get('path')
        if not video_path and photo_data.get('needs_export'):
            # Export video temporarily to get metadata
            video_path = self._export_video_temporarily(photo_data)
            if not video_path:
                return None
            
        if not video_path:
            return None
            
        return self.video_manager.get_video_metadata(video_path)
    
    def preload_video_exports(self, photos: List[Dict[str, Any]], max_exports: int = 5) -> None:
        """Preload video exports in background to reduce latency."""
        if not self.video_support_enabled:
            return

        import threading

        def export_videos_background():
            """Background thread to export videos."""
            export_count = 0
            for photo in photos:
                if export_count >= max_exports:
                    break

                if (photo.get('media_type') == 'video' and
                    photo.get('needs_export') and
                    not photo.get('path')):

                    try:
                        self.logger.debug(f"Pre-exporting video: {photo.get('filename')}")
                        exported_path = self._export_video_temporarily(photo)
                        if exported_path:
                            export_count += 1
                            self.logger.info(f"Pre-exported video {export_count}/{max_exports}: {photo.get('filename')}")
                    except Exception as e:
                        self.logger.error(f"Error pre-exporting video {photo.get('filename')}: {e}")

        # Start background export thread
        export_thread = threading.Thread(target=export_videos_background, daemon=True)
        export_thread.start()
        self.logger.info(f"Started background video pre-export for up to {max_exports} videos")

    def prefetch_upcoming_content(self, upcoming_photos: List[Dict[str, Any]], count: int = 3) -> None:
        """Prefetch iCloud content for upcoming slides in background.

        Exports photos and videos that need iCloud export so they're ready
        when their slide comes up, reducing visible delay.

        Args:
            upcoming_photos: List of photo/video dicts that may be shown next
            count: Maximum number of items to prefetch
        """
        import threading

        items_to_prefetch = [
            p for p in upcoming_photos[:count * 2]  # Check more than needed since some won't need export
            if p.get('needs_export') and not p.get('path')
        ][:count]

        if not items_to_prefetch:
            return

        def prefetch_background():
            for item in items_to_prefetch:
                try:
                    media_type = item.get('media_type', 'photo')
                    if media_type == 'video':
                        self._export_video_temporarily(item)
                    else:
                        self._export_photo_temporarily(item)
                except Exception as e:
                    self.logger.debug(f"Prefetch failed for {item.get('filename', 'unknown')}: {e}")

        thread = threading.Thread(target=prefetch_background, daemon=True)
        thread.start()
        self.logger.debug(f"Prefetching {len(items_to_prefetch)} upcoming items in background")
    
    # ---- iCloud export cache -------------------------------------------------------------------
    EXPORT_CACHE_MAX_BYTES = 4 * 1024 ** 3          # prune the oldest exports beyond ~4 GB
    _last_prune = 0.0

    @staticmethod
    def _export_cache_root() -> str:
        return os.path.join(os.path.expanduser('~'), '.photo_slideshow_cache')

    def _atomic_export(self, osxphoto, cache_dir: str, filename: str, **kwargs) -> List[str]:
        """Export into a private temp folder, then move the finished file into place.

        A crash or timeout mid-download can therefore never leave a truncated file under the
        final name (which later runs would trust as a valid cached export).
        """
        import shutil
        tmp_dir = tempfile.mkdtemp(prefix='.part-', dir=cache_dir)
        try:
            paths = osxphoto.export(tmp_dir, filename=filename, overwrite=True, **kwargs)
            final = []
            for src in paths or []:
                if not os.path.exists(src) or os.path.getsize(src) == 0:
                    continue
                dest = os.path.join(cache_dir, os.path.basename(src))
                os.replace(src, dest)
                final.append(dest)
            self._maybe_prune_export_cache()
            return final
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _maybe_prune_export_cache(self, min_interval: float = 3600.0) -> None:
        if time.time() - PhotoManager._last_prune >= min_interval:
            PhotoManager._last_prune = time.time()
            self.prune_export_cache()

    def prune_export_cache(self, max_bytes: Optional[int] = None) -> int:
        """Delete the least recently used exported files until the cache fits. Returns bytes freed.
        Also removes leftover .part-* folders from interrupted exports."""
        import shutil
        limit = self.EXPORT_CACHE_MAX_BYTES if max_bytes is None else max_bytes
        root, files, freed = self._export_cache_root(), [], 0
        try:
            for sub in ('photos', 'videos', 'images'):
                folder = os.path.join(root, sub)
                if not os.path.isdir(folder):
                    continue
                for name in os.listdir(folder):
                    path = os.path.join(folder, name)
                    if name.startswith('.part-'):
                        if time.time() - os.path.getmtime(path) > 3600:     # stale, not in progress
                            shutil.rmtree(path, ignore_errors=True)
                        continue
                    if os.path.isfile(path):
                        st = os.stat(path)
                        files.append((max(st.st_atime, st.st_mtime), st.st_size, path))
            total = sum(size for _, size, _ in files)
            for _, size, path in sorted(files):
                if total <= limit:
                    break
                try:
                    os.unlink(path)
                    total -= size
                    freed += size
                except OSError:
                    pass
            if freed:
                self.logger.info(f"Pruned {freed // (1024 * 1024)} MB from the iCloud export cache")
        except Exception as e:
            self.logger.warning(f"Export cache prune failed: {e}")
        return freed

    @staticmethod
    def export_backed(photo_data: Dict[str, Any]) -> bool:
        """True if the photo can be (re-)exported from Photos: it needs export now, or it was
        exported earlier (needs_export cleared) and still holds its osxphotos object."""
        return bool(isinstance(photo_data, dict)
                    and (photo_data.get('needs_export') or photo_data.get('osxphoto_object') is not None))

    @classmethod
    def needs_export_now(cls, photo_data: Dict[str, Any]) -> bool:
        """Export-backed and the file is not on disk (never exported, or pruned from the cache)."""
        if not cls.export_backed(photo_data):
            return False
        path = photo_data.get('path')
        return bool(photo_data.get('needs_export')) or not path or not os.path.exists(path)

    def _export_photo_temporarily(self, photo_data: Dict[str, Any]) -> Optional[str]:
        """Export a photo from Apple Photos (iCloud) to a temporary location with caching."""
        if not self.export_backed(photo_data):
            self.logger.debug(f"[EXPORT-DEBUG] Photo does not need export: needs_export={photo_data.get('needs_export')}")
            return None
        if not photo_data.get('osxphoto_object'):
            self.logger.error(f"[EXPORT-DEBUG] No osxphoto_object found in photo data")
            return None
            
        try:
            import tempfile
            import os
            import hashlib
            
            osxphoto = photo_data['osxphoto_object']
            
            # Create persistent cache directory for photo exports
            cache_dir = os.path.join(os.path.expanduser('~'), '.photo_slideshow_cache', 'photos')
            os.makedirs(cache_dir, exist_ok=True)
            
            # Generate cache filename based on photo UUID
            photo_uuid = photo_data.get('uuid', '')
            if not photo_uuid:
                # Fallback to filename hash if no UUID
                filename = photo_data.get('filename', 'unknown')
                photo_uuid = hashlib.md5(filename.encode()).hexdigest()
            
            # Get original filename extension
            original_filename = photo_data.get('filename', 'photo.jpg')
            file_ext = os.path.splitext(original_filename)[1] or '.jpg'
            
            # Check if already cached
            cached_path = os.path.join(cache_dir, f"{photo_uuid}{file_ext}")
            if os.path.exists(cached_path) and os.path.getsize(cached_path) > 0:
                self.logger.debug(f"Using cached photo: {cached_path}")
                photo_data['path'] = cached_path
                photo_data['needs_export'] = False
                return cached_path
            
            # Export with timing measurement
            import time
            start_time = time.time()
            self.logger.info(f"Exporting photo from iCloud: {photo_data.get('filename', 'unknown')}...")
            
            # Export to cache directory with UUID filename
            self.logger.debug(f"[EXPORT-DEBUG] About to call osxphoto.export() with cache_dir={cache_dir}, filename={photo_uuid}{file_ext}")
            export_paths = self._atomic_export(osxphoto, cache_dir, f"{photo_uuid}{file_ext}", use_photos_export=True)
            self.logger.debug(f"[EXPORT-DEBUG] osxphoto.export() returned: {export_paths}")
            
            export_time = time.time() - start_time
            
            if export_paths:
                exported_path = export_paths[0]
                file_size = os.path.getsize(exported_path) if os.path.exists(exported_path) else 0
                self.logger.info(f"Photo exported from iCloud in {export_time:.2f}s ({file_size} bytes): {exported_path}")
                
                # Update photo_data with exported path for future use
                photo_data['path'] = exported_path
                photo_data['needs_export'] = False
                return exported_path
            else:
                self.logger.warning(f"Failed to export photo from iCloud: {photo_data.get('filename', 'unknown')} - export_paths was empty")
                return None
                
        except Exception as e:
            self.logger.error(f"Error exporting photo from iCloud {photo_data.get('filename', 'unknown')}: {e}")
            import traceback
            self.logger.error(f"Traceback: {traceback.format_exc()}")
            return None
    
    def _export_video_temporarily(self, photo_data: Dict[str, Any]) -> Optional[str]:
        """Export a video from Apple Photos to a temporary location with caching."""
        if not self.export_backed(photo_data):
            self.logger.error(f"[EXPORT-DEBUG] Video does not need export: needs_export={photo_data.get('needs_export')}")
            return None
        if not photo_data.get('osxphoto_object'):
            self.logger.error(f"[EXPORT-DEBUG] No osxphoto_object found in video data")
            return None
            
        try:
            import tempfile
            import os
            import hashlib
            
            osxphoto = photo_data['osxphoto_object']
            
            # Create persistent cache directory for video exports
            cache_dir = os.path.join(os.path.expanduser('~'), '.photo_slideshow_cache', 'videos')
            os.makedirs(cache_dir, exist_ok=True)
            
            # Generate cache filename based on photo UUID
            photo_uuid = photo_data.get('uuid', '')
            if not photo_uuid:
                # Fallback to filename hash if no UUID
                filename = photo_data.get('filename', 'unknown')
                photo_uuid = hashlib.md5(filename.encode()).hexdigest()
            
            # Check if already cached
            cached_path = os.path.join(cache_dir, f"{photo_uuid}.mov")
            if os.path.exists(cached_path) and os.path.getsize(cached_path) > 0:
                self.logger.debug(f"Using cached video: {cached_path}")
                photo_data['path'] = cached_path
                photo_data['needs_export'] = False
                return cached_path
            
            # Export with timing measurement
            import time
            start_time = time.time()
            self.logger.info(f"Exporting video: {photo_data.get('filename', 'unknown')}...")
            
            # Export to cache directory with UUID filename
            self.logger.info(f"[EXPORT-DEBUG] About to call osxphoto.export() with cache_dir={cache_dir}, filename={photo_uuid}.mov")
            export_paths = self._atomic_export(osxphoto, cache_dir, f"{photo_uuid}.mov")
            self.logger.info(f"[EXPORT-DEBUG] osxphoto.export() returned: {export_paths}")
            
            export_time = time.time() - start_time
            
            if export_paths:
                exported_path = export_paths[0]
                file_size = os.path.getsize(exported_path) if os.path.exists(exported_path) else 0
                self.logger.info(f"Video exported in {export_time:.2f}s ({file_size} bytes): {exported_path}")
                
                # Update photo_data with exported path for future use
                photo_data['path'] = exported_path
                photo_data['needs_export'] = False
                return exported_path
            else:
                self.logger.warning(f"Failed to export video: {photo_data.get('filename', 'unknown')} - export_paths was empty")
                return None
                
        except Exception as e:
            self.logger.error(f"Error exporting video {photo_data.get('filename', 'unknown')}: {e}")
            return None

    def export_image_if_needed(self, photo_data: Dict[str, Any]) -> Optional[str]:
        """Export an image from Apple Photos if it needs export (iCloud), or re-export it if the
        exported file was pruned from the cache."""
        if not self.needs_export_now(photo_data):
            return photo_data.get('path')
        if not photo_data.get('osxphoto_object'):
            self.logger.error(f"No osxphoto_object found in photo data")
            return None

        try:
            import os
            import hashlib

            osxphoto = photo_data['osxphoto_object']

            # Create persistent cache directory for image exports
            cache_dir = os.path.join(os.path.expanduser('~'), '.photo_slideshow_cache', 'images')
            os.makedirs(cache_dir, exist_ok=True)

            # Generate cache filename based on photo UUID
            photo_uuid = photo_data.get('uuid', '')
            if not photo_uuid:
                # Fallback to filename hash if no UUID
                filename = photo_data.get('filename', 'unknown')
                photo_uuid = hashlib.md5(filename.encode()).hexdigest()

            # Determine file extension from original filename
            original_filename = photo_data.get('filename', 'photo.jpg')
            file_ext = os.path.splitext(original_filename)[1] or '.jpg'

            # Check if already cached
            cached_path = os.path.join(cache_dir, f"{photo_uuid}{file_ext}")
            if os.path.exists(cached_path) and os.path.getsize(cached_path) > 0:
                self.logger.debug(f"Using cached image: {cached_path}")
                photo_data['path'] = cached_path
                photo_data['needs_export'] = False
                return cached_path

            # Export with timing measurement
            import time
            start_time = time.time()
            self.logger.info(f"Exporting image from iCloud: {photo_data.get('filename', 'unknown')}...")

            # Export to cache directory with UUID filename
            export_paths = self._atomic_export(osxphoto, cache_dir, f"{photo_uuid}{file_ext}")

            export_time = time.time() - start_time

            if export_paths:
                exported_path = export_paths[0]
                file_size = os.path.getsize(exported_path) if os.path.exists(exported_path) else 0
                self.logger.info(f"Image exported in {export_time:.2f}s ({file_size} bytes): {exported_path}")

                # Update photo_data with exported path for future use
                photo_data['path'] = exported_path
                photo_data['needs_export'] = False
                return exported_path
            else:
                self.logger.warning(f"Failed to export image: {photo_data.get('filename', 'unknown')} - export_paths was empty")
                return None

        except Exception as e:
            self.logger.error(f"Error exporting image {photo_data.get('filename', 'unknown')}: {e}")
            return None
