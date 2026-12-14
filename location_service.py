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

# ISO 3166-1 alpha-2 → alpha-3 mapping (Nominatim returns alpha-2 in country_code)
_ALPHA2_TO_ALPHA3 = {
    'af':'AFG','ax':'ALA','al':'ALB','dz':'DZA','as':'ASM','ad':'AND','ao':'AGO',
    'ai':'AIA','aq':'ATA','ag':'ATG','ar':'ARG','am':'ARM','aw':'ABW','au':'AUS',
    'at':'AUT','az':'AZE','bs':'BHS','bh':'BHR','bd':'BGD','bb':'BRB','by':'BLR',
    'be':'BEL','bz':'BLZ','bj':'BEN','bm':'BMU','bt':'BTN','bo':'BOL','bq':'BES',
    'ba':'BIH','bw':'BWA','bv':'BVT','br':'BRA','io':'IOT','bn':'BRN','bg':'BGR',
    'bf':'BFA','bi':'BDI','cv':'CPV','kh':'KHM','cm':'CMR','ca':'CAN','ky':'CYM',
    'cf':'CAF','td':'TCD','cl':'CHL','cn':'CHN','cx':'CXR','cc':'CCK','co':'COL',
    'km':'COM','cg':'COG','cd':'COD','ck':'COK','cr':'CRI','ci':'CIV','hr':'HRV',
    'cu':'CUB','cw':'CUW','cy':'CYP','cz':'CZE','dk':'DNK','dj':'DJI','dm':'DMA',
    'do':'DOM','ec':'ECU','eg':'EGY','sv':'SLV','gq':'GNQ','er':'ERI','ee':'EST',
    'sz':'SWZ','et':'ETH','fk':'FLK','fo':'FRO','fj':'FJI','fi':'FIN','fr':'FRA',
    'gf':'GUF','pf':'PYF','tf':'ATF','ga':'GAB','gm':'GMB','ge':'GEO','de':'DEU',
    'gh':'GHA','gi':'GIB','gr':'GRC','gl':'GRL','gd':'GRD','gp':'GLP','gu':'GUM',
    'gt':'GTM','gg':'GGY','gn':'GIN','gw':'GNB','gy':'GUY','ht':'HTI','hm':'HMD',
    'va':'VAT','hn':'HND','hk':'HKG','hu':'HUN','is':'ISL','in':'IND','id':'IDN',
    'ir':'IRN','iq':'IRQ','ie':'IRL','im':'IMN','il':'ISR','it':'ITA','jm':'JAM',
    'jp':'JPN','je':'JEY','jo':'JOR','kz':'KAZ','ke':'KEN','ki':'KIR','kp':'PRK',
    'kr':'KOR','kw':'KWT','kg':'KGZ','la':'LAO','lv':'LVA','lb':'LBN','ls':'LSO',
    'lr':'LBR','ly':'LBY','li':'LIE','lt':'LTU','lu':'LUX','mo':'MAC','mg':'MDG',
    'mw':'MWI','my':'MYS','mv':'MDV','ml':'MLI','mt':'MLT','mh':'MHL','mq':'MTQ',
    'mr':'MRT','mu':'MUS','yt':'MYT','mx':'MEX','fm':'FSM','md':'MDA','mc':'MCO',
    'mn':'MNG','me':'MNE','ms':'MSR','ma':'MAR','mz':'MOZ','mm':'MMR','na':'NAM',
    'nr':'NRU','np':'NPL','nl':'NLD','nc':'NCL','nz':'NZL','ni':'NIC','ne':'NER',
    'ng':'NGA','nu':'NIU','nf':'NFK','mk':'MKD','mp':'MNP','no':'NOR','om':'OMN',
    'pk':'PAK','pw':'PLW','ps':'PSE','pa':'PAN','pg':'PNG','py':'PRY','pe':'PER',
    'ph':'PHL','pn':'PCN','pl':'POL','pt':'PRT','pr':'PRI','qa':'QAT','re':'REU',
    'ro':'ROU','ru':'RUS','rw':'RWA','bl':'BLM','sh':'SHN','kn':'KNA','lc':'LCA',
    'mf':'MAF','pm':'SPM','vc':'VCT','ws':'WSM','sm':'SMR','st':'STP','sa':'SAU',
    'sn':'SEN','rs':'SRB','sc':'SYC','sl':'SLE','sg':'SGP','sx':'SXM','sk':'SVK',
    'si':'SVN','sb':'SLB','so':'SOM','za':'ZAF','gs':'SGS','ss':'SSD','es':'ESP',
    'lk':'LKA','sd':'SDN','sr':'SUR','sj':'SJM','se':'SWE','ch':'CHE','sy':'SYR',
    'tw':'TWN','tj':'TJK','tz':'TZA','th':'THA','tl':'TLS','tg':'TGO','tk':'TKL',
    'to':'TON','tt':'TTO','tn':'TUN','tr':'TUR','tm':'TKM','tc':'TCA','tv':'TUV',
    'ug':'UGA','ua':'UKR','ae':'ARE','gb':'GBR','us':'USA','um':'UMI','uy':'URY',
    'uz':'UZB','vu':'VUT','ve':'VEN','vn':'VNM','vg':'VGB','vi':'VIR','wf':'WLF',
    'eh':'ESH','ye':'YEM','zm':'ZMB','zw':'ZWE',
}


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

        # Network-failure backoff: when the geocoder is unreachable (offline), stop
        # trying for a while instead of stalling every slide on a failing request.
        self.backoff_base = 60       # seconds after the first failure
        self.backoff_max = 900       # cap (15 minutes)
        self._consecutive_failures = 0
        self._backoff_until = 0.0
        # Coordinates the geocoder answered but had no place name for (this session only)
        self._no_result = set()
    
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
        
        # Don't hammer the geocoder while it's unreachable, or re-ask for places it
        # already told us it has no name for.
        if cache_key in self._no_result:
            return None
        if time.time() < self._backoff_until:
            self.logger.debug(f"Geocoder in backoff, skipping lookup for {cache_key}")
            return None

        # Make API request
        location_string = self._reverse_geocode(latitude, longitude)

        # Only successful lookups are persisted. A network failure is never cached (it
        # would hide the place forever); it triggers backoff instead (see _reverse_geocode).
        if location_string is not None:
            self.cache[cache_key] = location_string
            self.save_cache()
            self.logger.debug(f"Cached location for {cache_key}: {location_string}")
        else:
            if self._consecutive_failures == 0:
                self._no_result.add(cache_key)  # answered, but nothing to show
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
            self._consecutive_failures = 0
            self._backoff_until = 0.0
            return self._extract_location_string(data)

        except requests.exceptions.RequestException as e:
            self._consecutive_failures += 1
            delay = min(self.backoff_base * 2 ** (self._consecutive_failures - 1), self.backoff_max)
            self._backoff_until = time.time() + delay
            self.logger.warning(f"Geocoding request failed ({e.__class__.__name__}); "
                                f"pausing lookups for {delay:.0f}s")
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
        
        country_code = address.get('country_code', '').lower()

        # Skip state for US locations — city alone is sufficient
        if country_code != 'us':
            state = (address.get('state') or
                     address.get('province') or
                     address.get('region'))
            if state:
                location_parts.append(state)

        country_alpha3 = _ALPHA2_TO_ALPHA3.get(country_code)
        if country_alpha3:
            location_parts.append(country_alpha3)
        elif address.get('country'):
            location_parts.append(address['country'])  # fallback to full name
        
        return ', '.join(location_parts) if location_parts else None
    
    def clear_cache(self) -> None:
        """Clear all cached location data."""
        self.cache = {}
        if self.cache_file.exists():
            self.cache_file.unlink()
        self.logger.info("Location cache cleared")
