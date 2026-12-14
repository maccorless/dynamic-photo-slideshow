"""
Location service for Dynamic Photo Slideshow.
Handles reverse geocoding using Nominatim API with caching.
"""

import json
import logging
import requests
import time
from typing import Optional, Dict, Any
from pathlib import Path
from datetime import datetime, timedelta

from path_config import PathConfig
from slideshow_exceptions import LocationServiceError, GeocodingError


class LocationService:
    """Handles reverse geocoding and location caching."""
    
    def __init__(self, config, path_config: Optional[PathConfig] = None):
        self.config = config
        self.path_config = path_config or PathConfig()
        self.logger = logging.getLogger(__name__)
        self.cache_file = self.path_config.cache_file
        self.cache = {}
        self.load_cache()
        
        # Nominatim API settings
        self.api_url = "https://nominatim.openstreetmap.org/reverse"
        self.headers = {
            'User-Agent': 'PhotoSlideshow/1.0 (Dynamic Photo Slideshow App)'
        }
        
        # Rate limiting settings (Nominatim policy: max 1 request per second)
        self.min_request_interval = 1.0  # seconds between requests
        self.last_request_time = 0
        
        # Retry settings
        self.max_retries = 3
        self.retry_delays = [1, 2, 5]  # seconds to wait between retries
        self.timeout = 10  # request timeout in seconds
    
    def load_cache(self) -> None:
        """Load location cache from file."""
        try:
            if self.cache_file.exists():
                with open(self.cache_file, 'r') as f:
                    self.cache = json.load(f)
                self.logger.debug(f"Loaded {len(self.cache)} cached locations")
            else:
                self.cache = {}
        except (json.JSONDecodeError, IOError) as e:
            self.logger.error(f"Error loading cache: {e}")
            self.cache = {}
    
    def save_cache(self) -> None:
        """Save location cache to file."""
        try:
            with open(self.cache_file, 'w') as f:
                json.dump(self.cache, f, indent=2)
        except IOError as e:
            self.logger.error(f"Error saving cache: {e}")
    
    def get_location_string(self, latitude: float, longitude: float) -> Optional[str]:
        """Get location string for coordinates, using cache when possible."""
        # Check for None coordinates first
        if latitude is None or longitude is None:
            return None
            
        # Create cache key from coordinates (rounded to 4 decimal places for reasonable caching)
        cache_key = f"{round(latitude, 4)},{round(longitude, 4)}"
        
        # Check cache first
        if cache_key in self.cache:
            self.logger.debug(f"Cache hit for coordinates {cache_key}")
            return self.cache[cache_key]
        
        # Make API request
        location_string = self._reverse_geocode(latitude, longitude)
        
        # Cache the result (even if None to avoid repeated failed requests)
        if location_string is not None:
            self.cache[cache_key] = location_string
            self.save_cache()
            self.logger.debug(f"Cached location for {cache_key}: {location_string}")
        else:
            self.logger.debug(f"No location found for {cache_key}")
        
        return location_string
    
    def _reverse_geocode(self, latitude: float, longitude: float) -> Optional[str]:
        """Perform reverse geocoding using Nominatim API with rate limiting."""
        try:
            # Apply rate limiting before making request
            self._apply_rate_limit()
            
            params = {
                'lat': latitude,
                'lon': longitude,
                'format': 'json',
                'accept-language': 'en',  # Force English results
                'zoom': 14,  # More detailed level to get city names
                'addressdetails': 1
            }
            
            response = requests.get(
                self.api_url,
                params=params,
                headers=self.headers,
                timeout=self.timeout
            )
            response.raise_for_status()
            
            # Update last request time for rate limiting
            self.last_request_time = time.time()
            
            data = response.json()
            return self._extract_location_string(data)
                
        except requests.exceptions.RequestException as e:
            self.logger.warning(f"Geocoding request failed: {e}")
            return None
        except (json.JSONDecodeError, KeyError) as e:
            self.logger.error(f"Error parsing geocoding response: {e}")
            return None
        except Exception as e:
            raise GeocodingError(f"Unexpected error during geocoding: {e}")
        
        return None
    
    def _apply_rate_limit(self) -> None:
        """Apply rate limiting to respect API usage policies."""
        current_time = time.time()
        time_since_last_request = current_time - self.last_request_time
        
        if time_since_last_request < self.min_request_interval:
            sleep_time = self.min_request_interval - time_since_last_request
            self.logger.debug(f"Rate limiting: sleeping for {sleep_time:.2f} seconds")
            time.sleep(sleep_time)
        
        self.last_request_time = time.time()
    
    # ISO 3166-1 alpha-2 → alpha-3 mapping for common countries
    _ISO2_TO_ISO3 = {
        'af': 'AFG', 'al': 'ALB', 'dz': 'DZA', 'ad': 'AND', 'ao': 'AGO',
        'ag': 'ATG', 'ar': 'ARG', 'am': 'ARM', 'au': 'AUS', 'at': 'AUT',
        'az': 'AZE', 'bs': 'BHS', 'bh': 'BHR', 'bd': 'BGD', 'bb': 'BRB',
        'by': 'BLR', 'be': 'BEL', 'bz': 'BLZ', 'bj': 'BEN', 'bt': 'BTN',
        'bo': 'BOL', 'ba': 'BIH', 'bw': 'BWA', 'br': 'BRA', 'bn': 'BRN',
        'bg': 'BGR', 'bf': 'BFA', 'bi': 'BDI', 'cv': 'CPV', 'kh': 'KHM',
        'cm': 'CMR', 'ca': 'CAN', 'cf': 'CAF', 'td': 'TCD', 'cl': 'CHL',
        'cn': 'CHN', 'co': 'COL', 'km': 'COM', 'cd': 'COD', 'cg': 'COG',
        'cr': 'CRI', 'ci': 'CIV', 'hr': 'HRV', 'cu': 'CUB', 'cy': 'CYP',
        'cz': 'CZE', 'dk': 'DNK', 'dj': 'DJI', 'dm': 'DMA', 'do': 'DOM',
        'ec': 'ECU', 'eg': 'EGY', 'sv': 'SLV', 'gq': 'GNQ', 'er': 'ERI',
        'ee': 'EST', 'sz': 'SWZ', 'et': 'ETH', 'fj': 'FJI', 'fi': 'FIN',
        'fr': 'FRA', 'ga': 'GAB', 'gm': 'GMB', 'ge': 'GEO', 'de': 'DEU',
        'gh': 'GHA', 'gr': 'GRC', 'gd': 'GRD', 'gt': 'GTM', 'gn': 'GIN',
        'gw': 'GNB', 'gy': 'GUY', 'ht': 'HTI', 'hn': 'HND', 'hu': 'HUN',
        'is': 'ISL', 'in': 'IND', 'id': 'IDN', 'ir': 'IRN', 'iq': 'IRQ',
        'ie': 'IRL', 'il': 'ISR', 'it': 'ITA', 'jm': 'JAM', 'jp': 'JPN',
        'jo': 'JOR', 'kz': 'KAZ', 'ke': 'KEN', 'ki': 'KIR', 'kp': 'PRK',
        'kr': 'KOR', 'kw': 'KWT', 'kg': 'KGZ', 'la': 'LAO', 'lv': 'LVA',
        'lb': 'LBN', 'ls': 'LSO', 'lr': 'LBR', 'ly': 'LBY', 'li': 'LIE',
        'lt': 'LTU', 'lu': 'LUX', 'mg': 'MDG', 'mw': 'MWI', 'my': 'MYS',
        'mv': 'MDV', 'ml': 'MLI', 'mt': 'MLT', 'mh': 'MHL', 'mr': 'MRT',
        'mu': 'MUS', 'mx': 'MEX', 'fm': 'FSM', 'md': 'MDA', 'mc': 'MCO',
        'mn': 'MNG', 'me': 'MNE', 'ma': 'MAR', 'mz': 'MOZ', 'mm': 'MMR',
        'na': 'NAM', 'nr': 'NRU', 'np': 'NPL', 'nl': 'NLD', 'nz': 'NZL',
        'ni': 'NIC', 'ne': 'NER', 'ng': 'NGA', 'mk': 'MKD', 'no': 'NOR',
        'om': 'OMN', 'pk': 'PAK', 'pw': 'PLW', 'pa': 'PAN', 'pg': 'PNG',
        'py': 'PRY', 'pe': 'PER', 'ph': 'PHL', 'pl': 'POL', 'pt': 'PRT',
        'qa': 'QAT', 'ro': 'ROU', 'ru': 'RUS', 'rw': 'RWA', 'kn': 'KNA',
        'lc': 'LCA', 'vc': 'VCT', 'ws': 'WSM', 'sm': 'SMR', 'st': 'STP',
        'sa': 'SAU', 'sn': 'SEN', 'rs': 'SRB', 'sc': 'SYC', 'sl': 'SLE',
        'sg': 'SGP', 'sk': 'SVK', 'si': 'SVN', 'sb': 'SLB', 'so': 'SOM',
        'za': 'ZAF', 'ss': 'SSD', 'es': 'ESP', 'lk': 'LKA', 'sd': 'SDN',
        'sr': 'SUR', 'se': 'SWE', 'ch': 'CHE', 'sy': 'SYR', 'tw': 'TWN',
        'tj': 'TJK', 'tz': 'TZA', 'th': 'THA', 'tl': 'TLS', 'tg': 'TGO',
        'to': 'TON', 'tt': 'TTO', 'tn': 'TUN', 'tr': 'TUR', 'tm': 'TKM',
        'tv': 'TUV', 'ug': 'UGA', 'ua': 'UKR', 'ae': 'ARE', 'gb': 'GBR',
        'us': 'USA', 'uy': 'URY', 'uz': 'UZB', 'vu': 'VUT', 've': 'VEN',
        'vn': 'VNM', 'ye': 'YEM', 'zm': 'ZMB', 'zw': 'ZWE',
        # Territories and non-UN-member states commonly returned by Nominatim
        'xk': 'XKX', 'ps': 'PSE', 'eh': 'ESH', 'hk': 'HKG', 'mo': 'MAC',
        'tw': 'TWN', 'ax': 'ALA', 'gg': 'GGY', 'je': 'JEY', 'im': 'IMN',
        'gl': 'GRL', 'fo': 'FRO', 'sj': 'SJM', 'bv': 'BVT', 'aw': 'ABW',
        'cw': 'CUW', 'sx': 'SXM', 'bq': 'BES', 'bl': 'BLM', 'mf': 'MAF',
        'gp': 'GLP', 'mq': 'MTQ', 're': 'REU', 'yt': 'MYT', 'gf': 'GUF',
        'pm': 'SPM', 'nc': 'NCL', 'pf': 'PYF', 'wf': 'WLF', 'tf': 'ATF',
        'pr': 'PRI', 'vi': 'VIR', 'gu': 'GUM', 'mp': 'MNP', 'as': 'ASM',
        'um': 'UMI', 'vg': 'VGB', 'ky': 'CYM', 'tc': 'TCA', 'ms': 'MSR',
        'ai': 'AIA', 'bm': 'BMU', 'fk': 'FLK', 'sh': 'SHN', 'io': 'IOT',
        'gs': 'SGS', 'cx': 'CXR', 'cc': 'CCK', 'nf': 'NFK', 'ck': 'COK',
        'nu': 'NIU', 'tk': 'TKL', 'pn': 'PCN',
    }

    def _extract_location_string(self, data: Dict[str, Any]) -> Optional[str]:
        """Extract location string from geocoding API response."""
        address = data.get('address', {})
        location_parts = []

        city = (address.get('city') or
                address.get('town') or
                address.get('village') or
                address.get('hamlet'))

        if city:
            location_parts.append(city)

        country_code2 = (address.get('country_code') or '').lower()
        country_iso3 = self._ISO2_TO_ISO3.get(country_code2)
        if not country_iso3 and address.get('country'):
            country_iso3 = address['country']
        if country_iso3:
            location_parts.append(country_iso3)

        return ', '.join(location_parts) if location_parts else None
    
    def clear_cache(self) -> None:
        """Clear all cached location data."""
        self.cache = {}
        if self.cache_file.exists():
            self.cache_file.unlink()
        self.logger.info("Location cache cleared")
