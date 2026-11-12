"""
Photo and Video management for Dynamic Photo Slideshow v3.0.
Handles Apple Photos integration, album verification, photo loading, and video detection.
"""

import logging
import random
import threading
import time
from typing import List, Dict, Any, Optional
from pathlib import Path
from datetime import datetime, timezone

try:
    import osxphotos
except ImportError:
    osxphotos = None

from cache_manager import CacheManager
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
        self.last_cache_check = None

        # Daily new-photo refresh state (startup already did a full load)
        self._refresh_interval = self.config.get('new_photo_check_interval', 86400) or 86400
        self._next_refresh_at = time.time() + self._refresh_interval
        self._refresh_lock = threading.Lock()
        self._refresh_running = False
        self._refresh_thread = None
        self._last_refresh_check = None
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
            albums = self.photos_db.albums
            album_names = []
            smart_albums = []
            
            for album in albums:
                try:
                    if hasattr(album, 'title'):
                        title = album.title
                        if callable(title):
                            title = title()
                        title_str = str(title)
                        album_names.append(title_str)
                        
                        # Track if it's a smart album
                        if hasattr(album, 'smart') and album.smart:
                            smart_albums.append(title_str)
                            
                    elif isinstance(album, str):
                        album_names.append(album)
                except (AttributeError, TypeError) as e:
                    self.logger.debug(f"Error processing album: {e}")
                    continue
            
            self.logger.info(f"Found {len(album_names)} albums ({len(smart_albums)} smart albums) in Photos library")
            
            # Check for exact match (case insensitive)
            album_found = None
            for name in album_names:
                if name.lower() == self.album_name.lower():
                    album_found = name
                    break
            
            if album_found:
                album_type = "Smart Album" if album_found in smart_albums else "Album"
                self.logger.info(f"{album_type} '{album_found}' found in Photos library")
                return True
            else:
                self.logger.warning(f"Album '{self.album_name}' not found.")
                self.logger.info(f"Available albums: {', '.join(album_names[:10])}")
                if len(album_names) > 10:
                    self.logger.info(f"... and {len(album_names) - 10} more")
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
    
    def load_photos(self) -> List[Dict[str, Any]]:
        """Load photos with filtering by people, places, or album."""
        if not self.photos_db:
            if not self._connect_to_photos():
                return []
        
        try:
            photos = []
            
            # Check if we should use filters instead of album
            use_filters = (
                self.config.get('filter_by_people', False) or 
                self.config.get('FILTER_PEOPLE', []) or
                self.config.get('FILTER_PLACES', []) or 
                self.config.get('FILTER_KEYWORD', [])
            )
            
            if use_filters:
                return self._load_photos_with_filters()
            
            # Original album-based loading
            target_album = None
            for album in self.photos_db.albums:
                try:
                    album_title = album.title
                    if callable(album_title):
                        album_title = album_title()
                    if str(album_title).lower() == self.album_name.lower():
                        target_album = album
                        break
                except (AttributeError, TypeError):
                    continue
            
            if not target_album:
                self.logger.warning(f"Album '{self.album_name}' not found, falling back to all photos")
                # Clear any existing cache and force fresh load
                self.photos_cache = None
                # Use the filtering system instead of fallback
                return self._load_photos_with_filters()
            else:
                # Process photos from the album
                try:
                    # Handle Smart Albums that may not have accessible photos attribute
                    if hasattr(target_album, 'photos'):
                        album_photos = target_album.photos
                        if callable(album_photos):
                            album_photos = album_photos()
                        
                        if album_photos:
                            self.logger.info(f"Found {len(album_photos)} photos in album '{self.album_name}'")
                            for photo in album_photos:
                                photo_data = self._extract_photo_metadata(photo)
                                if photo_data:
                                    photos.append(photo_data)
                        else:
                            self.logger.warning(f"Album '{self.album_name}' exists but has no photos or photos not accessible")
                            self.logger.info("This may be a Smart Album with no matching photos or macOS compatibility issue")
                            # Fallback to shuffled photos from entire library
                            all_photos = list(self.photos_db.photos())
                            if self.config.get('shuffle_photos', True):
                                random.shuffle(all_photos)
                                self.logger.info("Fallback photos shuffled for random selection")
                            photos_to_process = all_photos[:self.config.get('fallback_photo_limit')]
                            for photo in photos_to_process:
                                photo_data = self._extract_photo_metadata(photo)
                                if photo_data:
                                    photos.append(photo_data)
                                    if len(photos) >= self.config.get('min_fallback_photos'):
                                        break
                    else:
                        self.logger.warning(f"Album '{self.album_name}' found but photos not accessible due to macOS compatibility")
                        # Fallback to shuffled photos from entire library
                        all_photos = list(self.photos_db.photos())
                        if self.config.get('shuffle_photos', True):
                            random.shuffle(all_photos)
                            self.logger.info("Fallback photos shuffled for random selection")
                        photos_to_process = all_photos[:self.config.get('min_fallback_photos')]
                        for photo in photos_to_process:
                            photo_data = self._extract_photo_metadata(photo)
                            if photo_data:
                                photos.append(photo_data)
                                if len(photos) >= self.config.get('min_fallback_photos'):
                                    break
                except (OSError, AttributeError, MemoryError) as e:
                    self.logger.error(f"Error accessing album photos: {e}")
                    # Final fallback with shuffle
                    all_photos = list(self.photos_db.photos())
                    if self.config.get('shuffle_photos', True):
                        random.shuffle(all_photos)
                        self.logger.info("Final fallback photos shuffled for random selection")
                    photos_to_process = all_photos[:self.config.get('min_fallback_photos')]
                    for photo in photos_to_process:
                        photo_data = self._extract_photo_metadata(photo)
                        if photo_data:
                            photos.append(photo_data)
                            if len(photos) >= self.config.get('min_fallback_photos'):
                                break
            
            self.logger.info(f"Successfully processed {len(photos)} photos from album '{self.album_name}'")
            self.logger.info(f"Rejected {0} photos during metadata extraction")
            return photos
        
        except (OSError, MemoryError) as e:
            self.logger.error(f"Error loading photos: {e}")
            return []
        except Exception as e:
            raise PhotoLoadError(f"Unexpected error loading photos: {e}")
    
    def _load_photos_with_filters(self, log_search: bool = True) -> List[Dict[str, Any]]:
        """Load photos using direct osxphotos search for people filtering."""
        try:
            # Get filter configurations
            filter_people_names = self.config.get('FILTER_PEOPLE', [])
            filter_places = self.config.get('FILTER_PLACES', [])
            filter_keywords = self.config.get('FILTER_KEYWORD', [])
            max_photos = self.config.get('max_photos_limit')
            
            # Get total library count first
            total_library_count = len(list(self.photos_db.photos()))
            if log_search:
                self.logger.info(f"Photo library: {total_library_count} total items (photos + videos)")
            
            # Use direct osxphotos search for people if specified
            if filter_people_names:
                if log_search:
                    # Build filter description
                    filters = []
                    if filter_people_names:
                        filters.append(f"FILTER_PEOPLE={filter_people_names}")
                    if filter_places:
                        filters.append(f"FILTER_PLACES={filter_places}")
                    if filter_keywords:
                        filters.append(f"FILTER_KEYWORDS={filter_keywords}")
                    filter_str = ", ".join(filters) if filters else "None"
                    self.logger.info(f"Filters applied: {filter_str}")
                
                # Get photos using direct search
                filtered_photos = []
                for person_name in filter_people_names:
                    try:
                        person_photos = self.photos_db.photos(persons=[person_name.strip()])
                        filtered_photos.extend(person_photos)

                        # DIAGNOSTIC: Count videos vs photos with person tag
                        videos_with_tag = [p for p in person_photos if p.ismovie]
                        photos_with_tag = [p for p in person_photos if not p.ismovie]
                        self.logger.info(f"Person '{person_name}': {len(person_photos)} total items ({len(photos_with_tag)} photos, {len(videos_with_tag)} videos)")
                        self.logger.debug(f"Found {len(person_photos)} photos with person '{person_name}'")
                    except (OSError, AttributeError, ValueError) as e:
                        self.logger.warning(f"Error searching for person '{person_name}': {e}")
                
                # Remove duplicates while preserving order
                seen_uuids = set()
                unique_photos = []
                for photo in filtered_photos:
                    if photo.uuid not in seen_uuids:
                        unique_photos.append(photo)
                        seen_uuids.add(photo.uuid)
                
                all_photos = unique_photos
                self.logger.debug(f"After people filtering: {len(all_photos)} unique photos")
            else:
                all_photos = list(self.photos_db.photos())
                if log_search:
                    self.logger.info(f"Filters applied: None")
            
            # Apply other filters and extract metadata first, then implement proper temporal distribution
            photos = []
            processed_count = 0
            rejected_count = 0
            for photo in all_photos:
                try:
                    # Check places and keywords filters if needed
                    places_match = self._check_places_filter(photo, filter_places, 'OR') if filter_places else True
                    keywords_match = self._check_keywords_filter(photo, filter_keywords) if filter_keywords else True
                    
                    if places_match and keywords_match:
                        photo_data = self._extract_photo_metadata(photo)  # Hidden filtering happens here
                        if photo_data:
                            photos.append(photo_data)
                        else:
                            rejected_count += 1
                            
                except (AttributeError, OSError, ValueError) as e:
                    self.logger.debug(f"Error filtering photo: {e}")
                    rejected_count += 1
                    continue
                
                processed_count += 1
                # Log progress for large libraries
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
            self.photos_cache = None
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
    
    def _check_people_filter(self, photo, filter_by_people, filter_people_names, min_people, logic):
        """Check if photo matches people filter criteria."""
        if not hasattr(photo, 'persons') or not photo.persons:
            return False
        
        person_count = len(photo.persons)
        
        # Check minimum people count
        if filter_by_people and person_count < min_people:
            return False
        
        # Check specific people names
        if filter_people_names:
            photo_people = []
            for person in photo.persons:
                try:
                    if hasattr(person, 'name'):
                        name = person.name
                    elif hasattr(person, 'display_name'):
                        name = person.display_name
                    else:
                        name = str(person)
                    
                    if name and name != 'None':
                        photo_people.append(name.lower().strip())
                except (AttributeError, TypeError):
                    continue
            
            if logic == 'AND':
                # All specified people must be in the photo
                return all(any(filter_name.lower() in person_name for person_name in photo_people) 
                          for filter_name in filter_people_names)
            else:  # OR
                # Normal OR logic: any person matches
                return any(any(filter_name.lower() in person_name for person_name in photo_people) 
                          for filter_name in filter_people_names)
        
        return True
    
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
                except:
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

            # Handle media that needs to be exported from Apple Photos (iCloud)
            if not photo_data['path'] or photo_data['path'] == '':
                if hasattr(photo, 'export'):
                    # For media without direct paths, we'll handle export during display
                    photo_data['needs_export'] = True
                    photo_data['osxphoto_object'] = photo  # Store reference for export
                    self.logger.debug(f"{media_type} needs export from iCloud: {photo_data.get('filename', 'unknown')}")
                else:
                    self.logger.debug(f"Rejecting {media_type} due to missing path and no export capability: {photo_data.get('filename', 'unknown')}")
                    return None

            return photo_data

        except (OSError, AttributeError, ValueError) as e:
            self.logger.warning(f"Error extracting metadata for photo: {e}")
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
        return self.photos_cache.copy()
    
    def get_photo_count(self) -> int:
        """Get total number of photos in cache."""
        return len(self.photos_cache)
    
    def get_photo_by_index(self, index: int) -> Optional[Dict[str, Any]]:
        """Get photo by index (0-based)."""
        if 0 <= index < len(self.photos_cache):
            return self.photos_cache[index]
        return None
    
    def get_random_photo_index(self) -> int:
        """Get a random photo index."""
        if not self.photos_cache:
            return 0
        return random.randint(0, len(self.photos_cache) - 1)
    
    def _get_random_portrait_index_by_type(self, media_types: List[str]) -> Optional[int]:
        """Get a random portrait index for a specific media type."""
        portrait_indices = [i for i, photo in enumerate(self.photos_cache)
                          if photo.get('orientation') == 'portrait' and photo.get('media_type') in media_types]
        if not portrait_indices:
            return None
        return random.choice(portrait_indices)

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
        """Check for new photos and load them incrementally. Returns True if new photos were loaded."""
        if not self.cache_manager.should_check_cache(self.last_cache_check):
            return False
            
        signal_data = self.cache_manager.check_for_new_photos()
        if signal_data is None:
            self.last_cache_check = datetime.now(timezone.utc)
            return False
        
        # Load new photos incrementally
        old_count = len(self.photos_cache)
        self.logger.debug(f"Checking for new photos (had {old_count} photos)")
        
        # Get fresh photos from the library (suppress logging for incremental check)
        new_photos = self._load_photos_with_filters(log_search=False)
        
        if len(new_photos) > old_count:
            # Add only the new photos to the existing cache
            new_photo_count = len(new_photos) - old_count
            self.photos_cache = new_photos  # Replace with full updated list
            self.logger.info(f"Cache updated: {new_photo_count} new items added (now {len(self.photos_cache)} total)")
            self.last_cache_check = datetime.now(timezone.utc)
            return True
        
        self.last_cache_check = datetime.now(timezone.utc)
        return False
    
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
            fresh = scratch.photos_cache or []
            known = {p.get('uuid') for p in (self.photos_cache or [])}
            new = [p for p in fresh if p.get('uuid') not in known]
            if new:
                self.photos_cache = (self.photos_cache or []) + new
                added = len(new)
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
        """When the library was last re-queried by the daily refresh (None if not yet)."""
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
            
            # Apply places, keywords, and hidden filters
            filtered_photos = []
            for photo in all_photos:
                try:
                    # Skip hidden photos
                    if photo.hidden:
                        continue
                        
                    places_match = self._check_places_filter(photo, filter_places, 'OR') if filter_places else True
                    keywords_match = self._check_keywords_filter(photo, filter_keywords) if filter_keywords else True
                    
                    if places_match and keywords_match:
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
    
    def _export_video_temporarily(self, photo_data: Dict[str, Any]) -> Optional[str]:
        """Export a video from Apple Photos to a temporary location with caching."""
        if not photo_data.get('needs_export'):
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
            export_paths = osxphoto.export(cache_dir, filename=f"{photo_uuid}.mov", overwrite=True)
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
        """Export an image from Apple Photos if it needs export (iCloud)."""
        if not photo_data.get('needs_export'):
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
            export_paths = osxphoto.export(cache_dir, filename=f"{photo_uuid}{file_ext}", overwrite=True)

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
