"""Turn written addresses into coordinates, using OpenStreetMap's Nominatim.

Posts only ever store a written address, so a distance needs coordinates from
somewhere. Results are cached on disk because Nominatim asks for at most one
request per second, and every lookup here is best-effort: if the service is
unreachable the caller simply gets None and falls back to comparing districts.

Nothing about the viewer's live position is sent here — see LOCATION_NOTE in
app.py for how the current location is handled.
"""
import json
import math
import os
import threading
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(BASE_DIR, ".geocache.json")
ENDPOINT = "https://nominatim.openstreetmap.org/search"
# Nominatim's usage policy requires an identifying User-Agent.
HEADERS = {"User-Agent": "MealBridge/1.0 (student project)"}
MIN_INTERVAL = 1.0  # seconds between calls, per Nominatim's policy
TIMEOUT = 6

_lock = threading.Lock()
_last_call = 0.0
_cache = None


def _load_cache():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_PATH, encoding="utf-8") as handle:
                _cache = json.load(handle)
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _save_cache():
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as handle:
            json.dump(_cache, handle)
    except OSError:
        pass  # A cache that cannot be written is not worth failing a request.


def locate(address):
    """Return (lat, lon) for a written address, or None if it cannot be found.

    Failures are cached as None too, so a bad address is not retried on every
    page load.
    """
    global _last_call
    address = (address or "").strip()
    if not address:
        return None

    cache = _load_cache()
    if address in cache:
        found = cache[address]
        return tuple(found) if found else None

    with _lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            response = requests.get(
                ENDPOINT,
                params={"q": address, "format": "json", "limit": 1},
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            results = response.json()
        except (requests.RequestException, ValueError):
            return None  # Not cached: a network blip should be retried later.
        finally:
            _last_call = time.monotonic()

    found = None
    if results:
        try:
            found = (float(results[0]["lat"]), float(results[0]["lon"]))
        except (KeyError, TypeError, ValueError):
            found = None

    cache[address] = list(found) if found else None
    _save_cache()
    return found


def distance_km(first, second):
    """Great-circle distance in km between two (lat, lon) pairs."""
    if not first or not second:
        return None
    radius = 6371.0
    lat1, lon1 = math.radians(first[0]), math.radians(first[1])
    lat2, lon2 = math.radians(second[0]), math.radians(second[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))
