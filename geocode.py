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
# On Vercel only /tmp can be written, and it lasts as long as the instance.
CACHE_DIR = "/tmp" if os.environ.get("VERCEL") else BASE_DIR
CACHE_PATH = os.path.join(CACHE_DIR, ".geocache.json")
ROUTE_CACHE_PATH = os.path.join(CACHE_DIR, ".routecache.json")
ENDPOINT = "https://nominatim.openstreetmap.org/search"
# OSRM's public demo server: road distance and driving time, no key needed.
ROUTE_ENDPOINT = "https://router.project-osrm.org/route/v1"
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


def _search(query):
    """One Nominatim query: (lat, lon) of the best match, or None. Network
    errors are raised, so the caller can leave them uncached."""
    global _last_call
    with _lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            response = requests.get(
                ENDPOINT,
                params={"q": query, "format": "json", "limit": 1},
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            results = response.json()
        finally:
            _last_call = time.monotonic()
    if not results:
        return None
    try:
        return (float(results[0]["lat"]), float(results[0]["lon"]))
    except (KeyError, TypeError, ValueError):
        return None


def locate(address):
    """Return (lat, lon) for a written address, or None if it cannot be found.

    Failures are cached as None too, so a bad address is not retried on every
    page load.
    """
    address = (address or "").strip()
    if not address:
        return None

    cache = _load_cache()
    if address in cache:
        found = cache[address]
        return tuple(found) if found else None

    try:
        found = _search(address)
        # Nominatim misses addresses that name a neighbourhood, such as
        # "245 Mulberry St, Nolita, New York, NY 10012", but finds them
        # without it. So with four or more parts, try again minus the second.
        parts = [part.strip() for part in address.split(",") if part.strip()]
        if found is None and len(parts) >= 4:
            found = _search(", ".join([parts[0]] + parts[2:]))
    except (requests.RequestException, ValueError):
        return None  # Not cached: a network blip should be retried later.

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


# --------------------------------------------------------------------------
# Routing
#
# A straight line between two points is not a journey, so travel times come
# from OSRM's public routing server. Results are cached by rounded coordinates
# (about 100 m) so reloading a page does not re-ask for the same route, and a
# failure returns None rather than blocking the page.
# --------------------------------------------------------------------------

# The public OSRM demo server only hosts the driving profile — asking it for
# /walking returns car times — so the walk is estimated from the road distance
# at a normal walking pace instead of being quietly wrong.
WALKING_KMH = 4.8

_route_cache = None


def _load_route_cache():
    global _route_cache
    if _route_cache is None:
        try:
            with open(ROUTE_CACHE_PATH, encoding="utf-8") as handle:
                _route_cache = json.load(handle)
        except (OSError, ValueError):
            _route_cache = {}
    return _route_cache


def route(origin, destination):
    """Road distance and travel time between two (lat, lon) pairs, or None.

    Returns {'km', 'driving_minutes', 'walking_minutes'}; the driving time is
    OSRM's, the walking time is estimated from the same road distance.
    """
    global _last_call
    if not origin or not destination:
        return None

    key = f"{origin[0]:.3f},{origin[1]:.3f};{destination[0]:.3f},{destination[1]:.3f}"
    cache = _load_route_cache()
    if key in cache:
        return cache[key]

    url = (f"{ROUTE_ENDPOINT}/driving/"
           f"{origin[1]},{origin[0]};{destination[1]},{destination[0]}")
    with _lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            response = requests.get(
                url, params={"overview": "false"}, headers=HEADERS, timeout=TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError):
            return None
        finally:
            _last_call = time.monotonic()

    routes = payload.get("routes") or []
    if payload.get("code") != "Ok" or not routes:
        return None

    km = routes[0]["distance"] / 1000
    found = {
        "km": round(km, 1),
        "driving_minutes": max(1, round(routes[0]["duration"] / 60)),
        "walking_minutes": max(1, round(km / WALKING_KMH * 60)),
    }
    cache[key] = found
    try:
        with open(ROUTE_CACHE_PATH, "w", encoding="utf-8") as handle:
            json.dump(cache, handle)
    except OSError:
        pass
    return found
