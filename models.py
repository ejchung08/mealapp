"""Data access layer backed by Firestore."""
import re
import uuid
from datetime import date, datetime, timezone

from google.cloud.firestore_v1 import FieldFilter
from werkzeug.security import check_password_hash, generate_password_hash

import geocode
from firebase_setup import get_db

USERS = "users"
MEALS = "meals"

ROLES = {
    "donor": "Meal Donor / Provider",
    "community": "Community Member",
}

# Fields required in addition to name / phone / email / password, per role.
ROLE_FIELDS = {
    "donor": {"location": "Pickup location"},
    "community": {"address": "Address", "pickup_time": "Available pickup time"},
}

# What kind of food a post is about.
CATEGORIES = {
    "cooked": "Cooked meal",
    "produce": "Fresh produce",
    "bakery": "Bread & bakery",
    "packaged": "Packaged / canned",
    "drinks": "Drinks",
    "other": "Other",
}

# How many people the food covers, as (label, minimum, maximum) buckets.
SERVING_BUCKETS = {
    "small": ("Up to 5 people", 1, 5),
    "medium": ("6 to 20 people", 6, 20),
    "large": ("21 people or more", 21, None),
}

# How close counts as "near you", in kilometres.
NEAR_KM = 2
MAX_NEAR_KM = 10

SORTS = {
    "new": "Newest first",
    "old": "Oldest first",
    "pickup": "Pickup date (soonest)",
    "servings": "Most food first",
    "title": "Title (A–Z)",
}


def _users():
    return get_db().collection(USERS)


def find_by_email(email):
    """Return the user document dict (with 'uid') for an email, or None."""
    email = email.strip().lower()
    query = _users().where(filter=FieldFilter("email", "==", email)).limit(1)
    docs = query.stream()
    for doc in docs:
        data = doc.to_dict()
        data["uid"] = doc.id
        return data
    return None


def get_by_uid(uid):
    doc = _users().document(uid).get()
    if not doc.exists:
        return None
    data = doc.to_dict()
    data["uid"] = doc.id
    return data


def create_user(name, email, password, role, phone="", **role_fields):
    """Create a user document. Extra keyword args are the role-specific fields
    declared in ROLE_FIELDS (location for donors; address and pickup_time for
    community members). Returns the new user dict."""
    uid = uuid.uuid4().hex
    record = {
        "name": name.strip(),
        "email": email.strip().lower(),
        "password_hash": generate_password_hash(password),
        "role": role,
        "phone": phone.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    for field in ROLE_FIELDS.get(role, {}):
        record[field] = role_fields.get(field, "").strip()
    _users().document(uid).set(record)
    record["uid"] = uid
    return record


def verify_password(user, password):
    return check_password_hash(user.get("password_hash", ""), password)


# --------------------------------------------------------------------------
# Meal posts
#
# Donors post meals they are sharing; community members post meals they need.
# Both live in the same collection, told apart by 'author_role'.
# --------------------------------------------------------------------------

def _meals():
    return get_db().collection(MEALS)


def create_meal(author, title, location, expires_on, category="",
                pickup_date="", pickup_time="", servings="", description="",
                image=""):
    """Post a meal offer (donor) or a meal request (community member).

    `author` is a user dict; its role decides which kind of post this is.
    `pickup_date` is 'YYYY-MM-DD' and `pickup_time` 'HH:MM'; `expires_on` is
    the last 'YYYY-MM-DD' the post stays in the feed. `category` is a key of
    CATEGORIES and `servings` a number of people. Returns the stored post.
    """
    meal_id = uuid.uuid4().hex
    record = {
        "author_uid": author["uid"],
        "author_name": author.get("name", ""),
        "author_role": author.get("role", ""),
        "title": title.strip(),
        "location": location.strip(),
        "category": category.strip(),
        "servings": servings.strip(),
        "pickup_date": pickup_date.strip(),
        "pickup_time": pickup_time.strip(),
        "expires_on": expires_on.strip(),
        "description": description.strip(),
        "image": image,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    # Looked up once, here, so the feed never geocodes while rendering. None
    # when the address cannot be found — distance is then simply unknown.
    point = geocode.locate(record["location"])
    if point:
        record["lat"], record["lng"] = point

    _meals().document(meal_id).set(record)
    record["id"] = meal_id
    return record


def _normalise_meal(data):
    """Fill in author fields for posts written before roles were recorded."""
    data.setdefault("author_uid", data.get("donor_uid", ""))
    data.setdefault("author_name", data.get("donor_name", ""))
    if not data.get("author_role"):
        # Older posts could only be created by donors.
        data["author_role"] = "donor"
    return data


def _is_expired(data, today):
    """True once the post's expiry date has passed. It stays up for the whole
    of its expiry day. Posts saved before expiry dates existed never expire."""
    expires_on = data.get("expires_on")
    if not expires_on:
        return False
    try:
        return date.fromisoformat(expires_on) < today
    except ValueError:
        return False


def serving_count(data):
    """The number of people a post covers, or None if it does not say.

    Reads the leading number so free-text servings from older posts
    ("20 people") still count.
    """
    match = re.search(r"\d+", str(data.get("servings", "")))
    return int(match.group()) if match else None


def _matches_query(data, query):
    """True if every search word appears in the post's text."""
    haystack = " ".join(
        str(data.get(field, ""))
        for field in ("title", "description", "author_name")
    ).lower()
    return all(word in haystack for word in query.lower().split())


def _in_bucket(data, bucket):
    label_min_max = SERVING_BUCKETS.get(bucket)
    if label_min_max is None:
        return True
    _, low, high = label_min_max
    count = serving_count(data)
    if count is None:
        return False
    return count >= low and (high is None or count <= high)


def _sort_key(sort):
    """Return (key function, reverse) for one of the SORTS options."""
    if sort == "old":
        return (lambda m: m.get("created_at", ""), False)
    if sort == "pickup":
        # Posts with no pickup date sort last rather than first.
        return (lambda m: (not m.get("pickup_date"), m.get("pickup_date", "")), False)
    if sort == "servings":
        return (lambda m: serving_count(m) or 0, True)
    if sort == "title":
        return (lambda m: m.get("title", "").lower(), False)
    return (lambda m: m.get("created_at", ""), True)  # "new"


def list_meals(author_role=None, query="", category="", bucket="", sort="new",
               limit=60):
    """Return live posts matching the feed's search, filter, and sort options.

    Posts past their expiry date are dropped, so they leave the feed on their
    own with no clean-up job. All of this runs in Python: a Firestore where +
    order_by on different fields needs a composite index, and posts written
    before these fields existed have nothing to match on at all.
    """
    today = datetime.now(timezone.utc).date()
    query = query.strip()
    meals = []
    for doc in _meals().stream():
        data = _normalise_meal(doc.to_dict())
        if author_role and data["author_role"] != author_role:
            continue
        if _is_expired(data, today):
            continue
        if category and data.get("category") != category:
            continue
        if not _in_bucket(data, bucket):
            continue
        if query and not _matches_query(data, query):
            continue
        data["id"] = doc.id
        meals.append(data)

    key, reverse = _sort_key(sort)
    meals.sort(key=key, reverse=reverse)
    return meals[:limit]


# --------------------------------------------------------------------------
# Recommendations
#
# "Near you" is measured from wherever the viewer is right now when the browser
# gives us a position, falling back to their registered address. Posts carry
# coordinates from when they were written; for older posts without them, or
# when nothing can be geocoded, proximity falls back to matching districts.
# The amount that suits a viewer is taken from what they last posted about.
# --------------------------------------------------------------------------

def meal_point(meal):
    """A post's (lat, lon), or None if it was never geocoded."""
    lat, lng = meal.get("lat"), meal.get("lng")
    if lat is None or lng is None:
        return None
    return (lat, lng)

def _area(address):
    """Split an address into (district, city), lowercased for comparison.

    Follows the same shape as the brief_address display filter: with commas,
    the street line is dropped and the next parts are the district and city.
    """
    parts = [part.strip() for part in str(address or "").split(",") if part.strip()]
    if len(parts) >= 3:
        return parts[1].lower(), parts[2].lower()
    if len(parts) == 2:
        return parts[0].lower(), parts[1].lower()
    return "", ""


def reference_servings(uid):
    """How many people the viewer's own latest post was for, or None.

    A donor who last shared 20 servings is shown requests of about that size,
    and a community member who asked for 4 is shown meals of about that size.
    """
    latest_at, latest_count = "", None
    query = _meals().where(filter=FieldFilter("author_uid", "==", uid))
    for doc in query.stream():
        data = doc.to_dict()
        count = serving_count(data)
        created_at = data.get("created_at", "")
        if count is not None and created_at >= latest_at:
            latest_at, latest_count = created_at, count
    return latest_count


def _pickup_in_days(meal, today):
    """Days until the pickup date, or None if the post gives no date."""
    try:
        return (date.fromisoformat(meal.get("pickup_date", "")) - today).days
    except (TypeError, ValueError):
        return None


def _near_score(meal, here, district, city):
    """Score how close a post is, as (points, reason) or None.

    A measured distance is preferred; districts are the fallback for posts or
    viewers we have no coordinates for.
    """
    km = geocode.distance_km(here, meal_point(meal))
    if km is not None:
        if km <= NEAR_KM:
            return (4, f"{km:.1f} km from you")
        if km <= 5:
            return (3, f"{km:.0f} km from you")
        if km <= MAX_NEAR_KM:
            return (2, f"{km:.0f} km from you")
        return None  # Further than the radius we call "near".

    meal_district, meal_city = _area(meal.get("location", ""))
    if district and meal_district == district:
        return (3, f"Near you in {meal_district.title()}")
    if city and meal_city == city:
        return (1, "In your city")
    return None


def _score(meal, here, district, city, reference, today):
    """Score a post for the viewer, as (score, reason shown on the card)."""
    scored = []  # (points, reason)

    near = _near_score(meal, here, district, city)
    if near:
        scored.append(near)

    count = serving_count(meal)
    if reference and count:
        ratio = min(count, reference) / max(count, reference)
        if ratio >= 0.75:
            scored.append((3, f"About the {reference} you need"))
        elif ratio >= 0.5:
            scored.append((2, "Close to the amount you need"))

    days = _pickup_in_days(meal, today)
    if days == 0:
        scored.append((2, "Pickup is today"))
    elif days == 1:
        scored.append((2, "Pickup is tomorrow"))
    elif days is not None and 2 <= days <= 3:
        scored.append((1, "Pickup in a few days"))

    if not scored:
        return 0, ""
    total = sum(points for points, _ in scored)
    best_reason = max(scored)[1]
    return total, best_reason


def pick_recommended(meals, viewer, here=None, count=4):
    """Split meals into (recommended, rest), keeping the original order in both.

    `here` is the viewer's current (lat, lon) if their browser shared one; the
    registered address is only used when it is missing. Recommended posts carry
    a 'reason' explaining why they are up top. Posts that match nothing about
    the viewer are never recommended, so a viewer with no position, no address
    and no posts of their own simply sees the normal feed.
    """
    address = viewer.get("location") or viewer.get("address", "")
    district, city = _area(address)
    reference = reference_servings(viewer["uid"])
    today = datetime.now(timezone.utc).date()

    scored = []
    for index, meal in enumerate(meals):
        score, reason = _score(meal, here, district, city, reference, today)
        if score:
            scored.append((score, -index, meal, reason))

    # Highest score first; ties keep the feed's own order.
    scored.sort(reverse=True)
    chosen = scored[:count]

    picked_ids = set()
    recommended = []
    for _, _, meal, reason in chosen:
        meal = dict(meal, reason=reason)
        recommended.append(meal)
        picked_ids.add(meal["id"])
    return recommended, [m for m in meals if m["id"] not in picked_ids]
