"""Data access layer backed by Firestore."""
import os
import re
import secrets
import statistics
import uuid
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.cloud.firestore_v1 import FieldFilter
from werkzeug.security import check_password_hash, generate_password_hash

import geocode
from firebase_setup import get_db

USERS = "users"
MEALS = "meals"
REQUESTS = "requests"
IMPRESSIONS = "impressions"
REPORTS = "reports"
IMAGES = "images"
NEEDS = "needs"


# --------------------------------------------------------------------------
# Time
#
# Pickup days and times are typed as local wall-clock values, so "today" has
# to be the local day. Using UTC's date instead would make every listing look
# a day old until 9am in Seoul. Timestamps are still stored in UTC.
# --------------------------------------------------------------------------

_local_tz = None


def local_tz():
    """The platform's timezone, from APP_TIMEZONE (default Asia/Seoul).

    Read on first use rather than at import, so a value in .env is seen.
    """
    global _local_tz
    if _local_tz is None:
        try:
            _local_tz = ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Seoul"))
        except (ZoneInfoNotFoundError, ValueError):
            # No tz database on this machine: Korea has no daylight saving,
            # so a fixed offset is exact for the default.
            _local_tz = timezone(timedelta(hours=9))
    return _local_tz


def today():
    return datetime.now(local_tz()).date()


def _now():
    return datetime.now(timezone.utc).isoformat()


def local_now():
    """The local wall-clock time, without a timezone, to compare with the
    days and HH:MM times that posts are written in."""
    return datetime.now(local_tz()).replace(tzinfo=None)


def deadline_of(post):
    """When a post comes down: its last day at its closing time, as a local
    datetime, or None if it has no last day.

    Posts from before closing times existed close when their pickup window
    ends if that is on their last day, and otherwise at the end of it.
    """
    try:
        day = date.fromisoformat(post.get("expires_on") or "")
    except ValueError:
        return None
    clock = post.get("closes_at") or ""
    if not clock and post.get("pickup_date") == post.get("expires_on"):
        clock = post.get("pickup_until") or ""
    try:
        at = time.fromisoformat(clock) if clock else time(23, 59)
    except ValueError:
        at = time(23, 59)
    return datetime.combine(day, at)


# --------------------------------------------------------------------------
# Organizations
# --------------------------------------------------------------------------

ROLES = {
    "donor": "Food provider",
    "community": "Recipient organization",
}

PROVIDER_TYPES = {
    "restaurant": "Restaurant",
    "catering": "Catering",
    "bakery": "Bakery / café",
    "event_venue": "Event venue / hotel",
    "institutional": "Institutional kitchen",
    "food_facility": "Large-scale food production",
    "grocery": "Grocery / market",
    "other": "Other",
}

RECIPIENT_TYPES = {
    "welfare_center": "Welfare center",
    "nursing_care": "Nursing care facility",
    "children_center": "Children's center",
    "shelter": "Shelter",
    "food_bank": "Food bank",
    "community_org": "Community organization",
    "other": "Other",
}

ORG_TYPES = {"donor": PROVIDER_TYPES, "community": RECIPIENT_TYPES}

# Who a recipient organization feeds.
TARGET_GROUPS = {
    "children": "Children & youth",
    "seniors": "Older adults",
    "families": "Low-income families",
    "homeless": "People experiencing homelessness",
    "disability": "People with disabilities",
    "general": "General community",
}

# How often a provider expects to have surplus.
AVAILABILITY = {
    "daily": "Most days",
    "weekly": "A few times a week",
    "occasional": "Occasionally, after events",
}

# Dietary needs. A recipient lists the ones every meal it accepts must meet;
# a provider ticks the ones its food satisfies.
DIETS = {
    "vegetarian": "Vegetarian",
    "vegan": "Vegan",
    "halal": "Halal",
    "soft": "Soft / easy to chew",
}

def with_implied_diets(diets):
    """`diets` plus what they imply: vegan food is vegetarian as well."""
    diets = list(diets)
    if "vegan" in diets and "vegetarian" not in diets:
        diets.insert(diets.index("vegan"), "vegetarian")
    return diets


VERIFICATION = {
    "pending": "Pending review",
    "approved": "Verified",
    "rejected": "Not approved",
}


def _users():
    return get_db().collection(USERS)


def _as_user(doc):
    data = doc.to_dict()
    data["uid"] = doc.id
    return data


def find_by_email(email):
    """Return the user document dict (with 'uid') for an email, or None."""
    email = email.strip().lower()
    query = _users().where(filter=FieldFilter("email", "==", email)).limit(1)
    for doc in query.stream():
        return _as_user(doc)
    return None


def get_by_uid(uid):
    doc = _users().document(uid).get()
    if not doc.exists:
        return None
    return _as_user(doc)


def user_address(user):
    """Where an organization is: a provider's pickup point or a recipient's address."""
    return user.get("location") or user.get("address", "")


def display_name(user):
    """The organization's name, or the person's for accounts that predate it."""
    return user.get("organization") or user.get("name", "")


def _place(address):
    """Coordinates to store for an address. Both are None when it cannot be
    found, so an organization that moves never keeps its old position."""
    point = geocode.locate(address)
    return {"lat": point[0], "lng": point[1]} if point else {"lat": None, "lng": None}


def user_point(user):
    """An organization's (lat, lon), or None.

    Accounts made before coordinates were stored are looked up on demand; the
    geocoder caches on disk, so that costs one lookup per address, ever.
    """
    if "lat" in user and user["lat"] is not None and user.get("lng") is not None:
        return (user["lat"], user["lng"])
    # Never found before, or not stored: look again (the geocoder has since
    # learned to drop a neighbourhood name it couldn't place) and keep it.
    point = geocode.locate(user_address(user))
    if point and user.get("uid") and "lat" in user:
        _users().document(user["uid"]).update({"lat": point[0], "lng": point[1]})
    return point


def create_user(name, email, password, role, phone="", **profile):
    """Create an account. `profile` holds the organization fields for the role
    (see ORG_FIELDS in app.py). New organizations start out unverified."""
    uid = uuid.uuid4().hex
    record = {
        "name": name.strip(),
        "email": email.strip().lower(),
        "password_hash": generate_password_hash(password),
        "role": role,
        "phone": phone.strip(),
        "created_at": _now(),
        "verification": "pending",
    }
    record.update(profile)
    record.update(_place(user_address(record)))
    _users().document(uid).set(record)
    record["uid"] = uid
    return record


def update_profile(user, **profile):
    """Save edits to an organization's profile and return the updated user.

    A rejected organization that fixes its details goes back into the queue,
    so editing is also how it asks for another look.
    """
    update = dict(profile, updated_at=_now())
    if verification_of(user) == "rejected":
        update["verification"] = "pending"
        update["rejection_reason"] = ""
    merged = dict(user, **update)
    if user_address(merged) != user_address(user) or "lat" not in user:
        update.update(_place(user_address(merged)))
    _users().document(user["uid"]).update(update)
    user.update(update)
    return user


def verify_password(user, password):
    return check_password_hash(user.get("password_hash", ""), password)


def set_password(uid, password):
    _users().document(uid).update({"password_hash": generate_password_hash(password)})


def verification_of(user):
    """Where an account stands with the admins. Accounts created before
    verification existed are grandfathered in rather than locked out."""
    return user.get("verification") or "approved"


def is_verified(user):
    return verification_of(user) == "approved"


def all_users():
    users = [_as_user(doc) for doc in _users().stream()]
    users.sort(key=lambda u: u.get("created_at", ""), reverse=True)
    return users


def pending_verification_count():
    query = _users().where(filter=FieldFilter("verification", "==", "pending"))
    return sum(1 for _ in query.stream())


def set_verification(uid, state, admin_uid, reason=""):
    """Approve or reject an organization. Returns False for an unknown state."""
    if state not in VERIFICATION:
        return False
    _users().document(uid).update({
        "verification": state,
        "verified_at": _now(),
        "verified_by": admin_uid,
        "rejection_reason": reason.strip() if state == "rejected" else "",
    })
    return True


def recipient_orgs():
    """Verified recipient organizations — the only ones matching considers."""
    query = _users().where(filter=FieldFilter("role", "==", "community"))
    return [user for user in map(_as_user, query.stream()) if is_verified(user)]


# --------------------------------------------------------------------------
# Food listings
#
# Providers list surplus food. Each listing moves along one path:
#   available -> requested -> confirmed -> picked_up -> completed
# and can be cancelled at any point before the food is handed over. Posts that
# community members wrote before listings were provider-only are still read.
# --------------------------------------------------------------------------

CATEGORIES = {
    "cooked": "Cooked meal",
    "produce": "Fresh produce",
    "bakery": "Bread & bakery",
    "packaged": "Packaged / canned",
    "drinks": "Drinks",
    "other": "Other",
}

# Handling details a provider states about the food it is sharing.
STORAGE = {
    "refrigerated": "Refrigerated",
    "frozen": "Frozen",
    "room": "Room temperature",
    "hot": "Kept hot",
}

PACKAGING = {
    "sealed": "Sealed",
    "individual": "Individually packed",
    "bulk": "Bulk container",
    "unpackaged": "Unpackaged",
}

# Allergen warnings, ticked off by the provider.
ALLERGENS = {
    "milk": "Milk",
    "eggs": "Eggs",
    "peanuts": "Peanuts",
    "tree_nuts": "Tree nuts",
    "soy": "Soy",
    "wheat": "Wheat / gluten",
    "fish": "Fish",
    "shellfish": "Shellfish",
    "sesame": "Sesame",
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

DISTANCES = {
    "2": "Within 2 km",
    "5": "Within 5 km",
    "10": "Within 10 km",
}

PICKUP_WHEN = {
    "today": "Today",
    "tomorrow": "Tomorrow",
    "week": "Next 7 days",
}

SORTS = {
    "new": "Newest",
    "old": "Oldest",
    "pickup": "Pickup soonest",
    "near": "Nearest",
    "servings": "Most food",
    "title": "Title (A–Z)",
}

LISTING_STATUSES = {
    "available": "Available",
    "requested": "Requested",
    "confirmed": "Confirmed",
    "picked_up": "Picked up",
    "completed": "Completed",
    "cancelled": "Cancelled",
}

# The normal path, in order, for the progress bar. Cancelled sits outside it.
LISTING_FLOW = ["available", "requested", "confirmed", "picked_up", "completed"]

# Still taking requests.
OPEN_STATUSES = ("available", "requested")

# What a listing shows as: its status, or "expired" once an open listing's
# last day has passed without a match.
LISTING_STATES = dict(LISTING_STATUSES, expired="Expired")


def _meals():
    return get_db().collection(MEALS)


def create_meal(author, title, location, expires_on, category="",
                pickup_date="", pickup_time="", pickup_until="", servings="",
                quantity_note="", description="", image="", storage="",
                packaging="", allergens=None, diets=None, assisted_by="",
                closes_at=""):
    """List surplus food. Returns the stored listing.

    `pickup_date` is 'YYYY-MM-DD'; `pickup_time` and `pickup_until` bound the
    pickup window as 'HH:MM'. The listing comes down by itself at `closes_at`
    ('HH:MM') on `expires_on`, its deadline. `assisted_by` records whether the listing assistant drafted the
    details the provider then reviewed: 'ai', 'rules', or ''.
    """
    meal_id = uuid.uuid4().hex
    record = {
        "author_uid": author["uid"],
        "author_name": display_name(author),
        "author_role": author.get("role", ""),
        "title": title.strip(),
        "location": location.strip(),
        "category": category.strip(),
        "servings": servings.strip(),
        "quantity_note": quantity_note.strip(),
        "pickup_date": pickup_date.strip(),
        "pickup_time": pickup_time.strip(),
        "pickup_until": pickup_until.strip(),
        "expires_on": expires_on.strip(),
        "closes_at": closes_at.strip(),
        "description": description.strip(),
        "image": image,
        "storage": storage.strip(),
        "packaging": packaging.strip(),
        "allergens": [key for key in (allergens or []) if key in ALLERGENS],
        "diets": [key for key in (diets or []) if key in DIETS],
        "assisted_by": assisted_by,
        "ai_assisted": assisted_by == "ai",
        "status": "available",
        "created_at": _now(),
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


def _derive_status(records):
    """A status for a listing written before listings had one, read off the
    requests made against it."""
    statuses = {record.get("status") for record in records}
    if "completed" in statuses:
        return "completed"
    if "collected" in statuses:
        return "picked_up"
    if "accepted" in statuses:
        return "confirmed"
    if statuses & {"pending", "offered"}:
        return "requested"
    return "available"


def _backfill_status(meals, records=None):
    """Give older listings a status, once, and store it.

    `records` is every request that could belong to these listings; it is
    fetched only when some listing actually needs it.
    """
    missing = [meal for meal in meals if not meal.get("status")]
    if not missing:
        return
    if records is None:
        records = [dict(doc.to_dict(), id=doc.id) for doc in _requests().stream()]
    by_meal = {}
    for record in records:
        by_meal.setdefault(record.get("meal_id"), []).append(record)
    for meal in missing:
        meal["status"] = _derive_status(by_meal.get(meal["id"], []))
        _meals().document(meal["id"]).update({"status": meal["status"]})


def get_meal(meal_id):
    """Return one listing by id, or None. Expired listings are still returned
    so a link to them keeps working; callers decide what to do about that."""
    doc = _meals().document(meal_id).get()
    if not doc.exists:
        return None
    data = _normalise_meal(doc.to_dict())
    data["id"] = doc.id
    if not data.get("status"):
        _backfill_status([data], _request_docs("meal_id", doc.id))
    return data


def _set_meal(meal, **fields):
    _meals().document(meal["id"]).update(fields)
    meal.update(fields)


def is_expired(meal):
    """True if this post's deadline has passed."""
    return _is_expired(meal, local_now())


def _is_expired(data, at):
    """True once the post's deadline has passed: from then on it is left out
    of every feed, with no clean-up job. Posts saved before expiry dates
    existed never expire."""
    deadline = deadline_of(data)
    return deadline is not None and at >= deadline


def listing_state(meal):
    """The status to show: an open listing past its last day reads 'expired'."""
    status = meal.get("status") or "available"
    if status in OPEN_STATUSES and is_expired(meal):
        return "expired"
    return status


def is_open(meal):
    """True while a listing can still be requested or offered."""
    return listing_state(meal) in OPEN_STATUSES


def serving_count(data):
    """The number of people a post covers, or None if it does not say.

    Reads the leading number so free-text servings from older posts
    ("20 people") still count.
    """
    match = re.search(r"\d+", str(data.get("servings", "")))
    return int(match.group()) if match else None


def need_point(need):
    """A need post's (lat, lon), found again and kept if it was never placed."""
    if need.get("lat") is not None and need.get("lng") is not None:
        return (need["lat"], need["lng"])
    point = geocode.locate(need.get("location", ""))
    if point and need.get("id"):
        _needs().document(need["id"]).update({"lat": point[0], "lng": point[1]})
        need["lat"], need["lng"] = point
    return point


def meal_point(meal):
    """A listing's (lat, lon), or None if its address can't be found. One
    that was never placed is looked up again once and kept if found."""
    lat, lng = meal.get("lat"), meal.get("lng")
    if lat is not None and lng is not None:
        return (lat, lng)
    point = geocode.locate(meal.get("location", ""))
    if point and meal.get("id"):
        _meals().document(meal["id"]).update({"lat": point[0], "lng": point[1]})
        meal["lat"], meal["lng"] = point
    return point


def pickup_in_days(meal, on_day=None):
    """Days until the pickup date, or None if the listing gives no date."""
    try:
        return (date.fromisoformat(meal.get("pickup_date", "")) - (on_day or today())).days
    except (TypeError, ValueError):
        return None


def _matches_query(data, query):
    """True if every search word appears in the post's text."""
    haystack = " ".join(
        str(data.get(field, ""))
        for field in ("title", "description", "author_name", "quantity_note")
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


def _in_window(data, when, on_day):
    """True if the pickup day falls in one of the PICKUP_WHEN windows."""
    if when not in PICKUP_WHEN:
        return True
    days = pickup_in_days(data, on_day)
    if days is None:
        return False
    if when == "today":
        return days == 0
    if when == "tomorrow":
        return days == 1
    return 0 <= days <= 7


def _sort_key(sort):
    """Return (key function, reverse) for one of the SORTS options."""
    if sort == "old":
        return (lambda m: m.get("created_at", ""), False)
    if sort == "pickup":
        # Posts with no pickup date sort last rather than first.
        return (lambda m: (not m.get("pickup_date"), m.get("pickup_date", ""),
                           m.get("pickup_time", "")), False)
    if sort == "near":
        return (lambda m: (m.get("km") is None, m.get("km") or 0), False)
    if sort == "servings":
        return (lambda m: serving_count(m) or 0, True)
    if sort == "title":
        return (lambda m: m.get("title", "").lower(), False)
    return (lambda m: m.get("created_at", ""), True)  # "new"


def list_meals(author_role=None, query="", category="", bucket="", sort="new",
               limit=60, here=None, within_km=None, when=""):
    """Return open listings matching the feed's search, filter, and sort options.

    Only listings still taking requests are returned, and those past their
    expiry date drop out on their own with no clean-up job. `here` is the
    viewer's (lat, lon); each listing gets its distance from it as 'km', and
    `within_km` keeps only those that close. All of this runs in Python: a
    Firestore where + order_by on different fields needs a composite index,
    and posts written before these fields existed have nothing to match on.
    """
    on_day = today()
    now = local_now()
    query = query.strip()
    candidates = []
    for doc in _meals().stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        candidates.append(data)
    _backfill_status(candidates)

    meals = []
    for data in candidates:
        if author_role and data["author_role"] != author_role:
            continue
        if data.get("status") not in OPEN_STATUSES or _is_expired(data, now):
            continue
        if category and data.get("category") != category:
            continue
        if not _in_bucket(data, bucket):
            continue
        if not _in_window(data, when, on_day):
            continue
        if query and not _matches_query(data, query):
            continue
        data["km"] = geocode.distance_km(here, meal_point(data))
        if within_km and (data["km"] is None or data["km"] > within_km):
            continue
        meals.append(data)

    key, reverse = _sort_key(sort)
    meals.sort(key=key, reverse=reverse)
    return meals[:limit]


def meals_by_author(uid):
    """Every listing this user has written, whatever its status."""
    query = _meals().where(filter=FieldFilter("author_uid", "==", uid))
    posts = []
    for doc in query.stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        posts.append(data)
    if any(not post.get("status") for post in posts):
        _backfill_status(posts, _request_docs("owner_uid", uid))
    return posts


def all_meals():
    meals = []
    for doc in _meals().stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        meals.append(data)
    _backfill_status(meals)
    meals.sort(key=lambda m: m.get("created_at", ""), reverse=True)
    return meals


def save_image(data, content_type):
    """Store an already shrunk listing photo and return its id."""
    image_id = uuid.uuid4().hex
    get_db().collection(IMAGES).document(image_id).set({
        "data": data,
        "content_type": content_type,
        "size": len(data),
        "created_at": _now(),
    })
    return image_id


def get_image(image_id):
    """A stored photo as {'data', 'content_type', ...}, or None."""
    doc = get_db().collection(IMAGES).document(image_id).get()
    return doc.to_dict() if doc.exists else None


def remember_match_review(meal, key, review):
    """Keep an AI match review on its listing. `key` fingerprints the facts it
    was written from, so it is reused until one of them changes."""
    _set_meal(meal, ai_matches={
        "key": key,
        "items": review["items"],
        "source": review["source"],
        "at": _now(),
    })


def cancel_meal(meal, by_uid, reason=""):
    """Withdraw a listing, and every request still in play for it.

    Returns False once the food has already been handed over.
    """
    if meal.get("status") in ("picked_up", "completed", "cancelled"):
        return False
    now = _now()
    _set_meal(meal, status="cancelled", cancelled_at=now, cancelled_by=by_uid,
              cancel_reason=reason.strip())
    for record in _request_docs("meal_id", meal["id"]):
        if record.get("status") in ACTIVE_REQUEST:
            _requests().document(record["id"]).update({
                "status": "cancelled",
                "cancelled_at": now,
                "cancelled_by": by_uid,
                "cancel_reason": "The listing was withdrawn.",
                "cancelled_with_listing": True,
            })
    return True


# --------------------------------------------------------------------------
# Need posts
#
# The other direction: an organization writes what it needs and by when,
# and providers answer with food. An answer is an ordinary listing offered
# to that organization, so it goes through the same accept, pass and pickup
# steps; accepting it fulfils the post.
# --------------------------------------------------------------------------

NEED_STATES = {
    "open": "Open",
    "fulfilled": "Fulfilled",
    "closed": "Closed",
    "expired": "Expired",
}

NEED_SORTS = {
    "soon": "Closing soonest",
    "near": "Nearest",
    "new": "Newest",
}

# How many people a need post is for, as (label, minimum, maximum).
NEED_SIZES = {
    "small": ("Up to 20 people", 1, 20),
    "medium": ("21 to 50 people", 21, 50),
    "large": ("51 people or more", 51, None),
}

# How soon a need post comes down, counted in days from today.
NEED_DUE = {
    "today": ("Closes today", 0),
    "tomorrow": ("By tomorrow", 1),
    "week": ("Within a week", 7),
}


def _needs():
    return get_db().collection(NEEDS)


def _as_need(doc):
    data = doc.to_dict()
    data["id"] = doc.id
    return data


def create_need(author, title, category, people, expires_on, closes_at, description=""):
    """Post what an organization needs. Its restrictions are copied from the
    profile, so providers see them on the post itself."""
    need_id = uuid.uuid4().hex
    record = {
        "author_uid": author["uid"],
        "author_name": display_name(author),
        "title": title.strip(),
        "category": category,
        "people": str(people).strip(),
        "description": description.strip(),
        "expires_on": expires_on,
        "closes_at": closes_at,
        "location": user_address(author),
        "target_group": author.get("target_group", ""),
        "avoid_allergens": list(author.get("avoid_allergens") or []),
        "diets": list(author.get("diets") or []),
        "status": "open",
        "created_at": _now(),
    }
    point = user_point(author)
    if point:
        record["lat"], record["lng"] = point
    _needs().document(need_id).set(record)
    record["id"] = need_id
    return record


def get_need(need_id):
    doc = _needs().document(need_id).get()
    return _as_need(doc) if doc.exists else None


def need_state(need):
    """Open, fulfilled or closed; an open post past its deadline reads 'expired'."""
    status = need.get("status") or "open"
    if status == "open" and _is_expired(need, local_now()):
        return "expired"
    return status


def _need_matches(data, query):
    haystack = " ".join([
        data.get("title", ""), data.get("description", ""), data.get("author_name", ""),
        data.get("location", ""), CATEGORIES.get(data.get("category"), ""),
    ]).lower()
    return all(word in haystack for word in query.lower().split())


def _need_size_ok(data, size):
    if size not in NEED_SIZES:
        return True
    _, low, high = NEED_SIZES[size]
    count = _int_or_none(data.get("people"))
    return count is not None and count >= low and (high is None or count <= high)


def _need_due_ok(data, due, now):
    if due not in NEED_DUE:
        return True
    deadline = deadline_of(data)
    return deadline is not None and (deadline.date() - now.date()).days <= NEED_DUE[due][1]


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def list_needs(query="", category="", here=None, sort="soon", within_km=None, size="", due=""):
    """Open need posts, each with its distance from `here` as 'km'. Posts
    past their deadline drop out on their own."""
    now = local_now()
    found = []
    for doc in _needs().stream():
        data = _as_need(doc)
        if data.get("status", "open") != "open" or _is_expired(data, now):
            continue
        if category and data.get("category") != category:
            continue
        if query and not _need_matches(data, query.strip()):
            continue
        if not _need_size_ok(data, size) or not _need_due_ok(data, due, now):
            continue
        data["km"] = geocode.distance_km(here, need_point(data))
        if within_km is not None and (data["km"] is None or data["km"] > within_km):
            continue
        found.append(data)
    if sort == "near":
        found.sort(key=lambda d: (d["km"] is None, d["km"] or 0))
    elif sort == "new":
        found.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    else:
        found.sort(key=lambda d: deadline_of(d) or datetime.max)
    return found


def needs_by_author(uid):
    query = _needs().where(filter=FieldFilter("author_uid", "==", uid))
    needs = [_as_need(doc) for doc in query.stream()]
    for need in needs:
        need["state"] = need_state(need)
    needs.sort(key=lambda n: n.get("created_at", ""), reverse=True)
    return needs


def all_needs():
    needs = [_as_need(doc) for doc in _needs().stream()]
    for need in needs:
        need["state"] = need_state(need)
    needs.sort(key=lambda n: n.get("created_at", ""), reverse=True)
    return needs


def close_need(need, by_uid, reason=""):
    _needs().document(need["id"]).update({
        "status": "closed",
        "closed_at": _now(),
        "closed_by": by_uid,
        "close_reason": reason.strip(),
    })


def offers_for_need(need_id):
    """The offers providers sent in answer to a need post, newest first."""
    offers = _request_docs("need_id", need_id)
    offers.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return offers


def _fulfil_need(need_id, record, when):
    need = get_need(need_id)
    if need is not None and need.get("status", "open") == "open":
        _needs().document(need_id).update({
            "status": "fulfilled",
            "fulfilled_at": when,
            "fulfilled_by": record.get("owner_name", ""),
            "fulfilled_request": record["id"],
        })


# --------------------------------------------------------------------------
# Requests and offers
#
# A request is one organization's claim on one listing. The listing's author
# is the 'owner'; the 'sender' is the recipient organization — whether it
# asked (initiated_by 'recipient') or the provider offered the food to it
# after matching suggested it (initiated_by 'provider'). Either way the other
# side answers, so no match happens without both agreeing.
#
# Contact details stay hidden until a request is accepted. Acceptance issues
# a pickup pass: a QR code plus a six-digit code, which the provider checks at
# handover. The recipient then confirms what arrived, closing the donation.
# --------------------------------------------------------------------------

# Worded to read the same to both sides; the page around a badge says who is
# waiting on whom.
REQUEST_STATUSES = {
    "pending": "Requested",
    "offered": "Offered",
    "accepted": "Confirmed",
    "declined": "Declined",
    "collected": "Picked up",
    "completed": "Completed",
    "problem": "Problem reported",
    "cancelled": "Cancelled",
}

# Still in play: nothing has changed hands yet.
ACTIVE_REQUEST = ("pending", "offered", "accepted")

# The food changed hands.
DONE_REQUEST = ("collected", "completed")

VERIFIED_VIA = {
    "qr": "QR code scanned",
    "code": "Pickup code entered",
    "manual": "Confirmed without a code",
}


def _requests():
    return get_db().collection(REQUESTS)


def _mark_requested(meal):
    if meal.get("status", "available") == "available":
        _set_meal(meal, status="requested")


def create_request(meal, sender, message, people="", organisation="",
                   via_recommendation=False, pickup_eta=""):
    """Record a request from `sender` (a user dict) for `meal`.

    `via_recommendation` notes whether this post had been recommended to the
    sender, which is what makes the recommendations measurable later.
    """
    request_id = uuid.uuid4().hex
    record = {
        "meal_id": meal["id"],
        "meal_title": meal.get("title", ""),
        "owner_uid": meal.get("author_uid", ""),
        "owner_name": meal.get("author_name", ""),
        "sender_uid": sender["uid"],
        "sender_name": sender.get("name", ""),
        "sender_role": sender.get("role", ""),
        # Copied at request time so the owner sees what was true when asked.
        "sender_phone": sender.get("phone", ""),
        "sender_area": user_address(sender),
        "organisation": organisation.strip() or display_name(sender),
        "people": people.strip(),
        "message": message.strip(),
        "pickup_eta": pickup_eta.strip(),
        "initiated_by": "recipient",
        "status": "pending",
        "via_recommendation": bool(via_recommendation),
        "created_at": _now(),
        "responded_at": "",
    }
    _requests().document(request_id).set(record)
    record["id"] = request_id
    _mark_requested(meal)
    return record


def create_offer(meal, org, message="", reason="", need_id=""):
    """A provider offering its listing to an organization. `reason` is the
    match explanation, carried along so the organization sees why. `need_id`
    is the organization's need post this offer answers, if any."""
    request_id = uuid.uuid4().hex
    record = {
        "meal_id": meal["id"],
        "meal_title": meal.get("title", ""),
        "owner_uid": meal.get("author_uid", ""),
        "owner_name": meal.get("author_name", ""),
        "sender_uid": org["uid"],
        "sender_name": org.get("name", ""),
        "sender_role": org.get("role", ""),
        "sender_phone": org.get("phone", ""),
        "sender_area": user_address(org),
        "organisation": display_name(org),
        "people": str(org.get("people_served") or ""),
        "message": message.strip(),
        "match_reason": reason.strip(),
        "initiated_by": "provider",
        "need_id": need_id,
        "status": "offered",
        "via_recommendation": True,
        "created_at": _now(),
        "responded_at": "",
    }
    _requests().document(request_id).set(record)
    record["id"] = request_id
    _mark_requested(meal)
    return record


def _request_docs(field, value):
    query = _requests().where(filter=FieldFilter(field, "==", value))
    found = []
    for doc in query.stream():
        data = doc.to_dict()
        data["id"] = doc.id
        found.append(data)
    # Newest first, sorted here so no composite index is needed.
    found.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return found


def requests_received(uid):
    """Requests and offers on this user's listings."""
    return _request_docs("owner_uid", uid)


def requests_sent(uid):
    """Requests this organization made, and offers made to it."""
    return _request_docs("sender_uid", uid)


def requests_for_meal(meal_id):
    return _request_docs("meal_id", meal_id)


def all_requests():
    found = [dict(doc.to_dict(), id=doc.id) for doc in _requests().stream()]
    found.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return found


def needs_attention(uid):
    """How many things are waiting on this user: requests to answer, offers
    to answer, and pickups whose arrival they have not confirmed yet."""
    waiting = sum(1 for r in requests_received(uid) if r.get("status") == "pending")
    waiting += sum(
        1 for r in requests_sent(uid) if r.get("status") in ("offered", "collected")
    )
    return waiting


def request_for(meal_id, sender_uid):
    """This organization's latest request or offer for a listing, or None."""
    for record in _request_docs("meal_id", meal_id):
        if record.get("sender_uid") == sender_uid:
            return record
    return None


def get_request(request_id):
    doc = _requests().document(request_id).get()
    if not doc.exists:
        return None
    data = doc.to_dict()
    data["id"] = doc.id
    return data


def _new_code(owner_uid):
    """A six-digit code for when a QR code will not scan. Unique among the
    provider's pickups still waiting, so one code names one handover."""
    taken = {
        record.get("pickup_code")
        for record in _request_docs("owner_uid", owner_uid)
        if record.get("status") == "accepted"
    }
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if code not in taken:
            return code


def _reopen_if_idle(meal):
    """Put a 'requested' listing back to 'available' once nobody is waiting."""
    if meal.get("status") != "requested":
        return
    waiting = any(
        record.get("status") in ("pending", "offered")
        for record in _request_docs("meal_id", meal["id"])
    )
    if not waiting:
        _set_meal(meal, status="available")


def answer_request(request_id, status):
    """Accept or decline a request (by the provider) or an offer (by the
    organization). Returns the updated record, or None if that is not a move
    the record can make — including accepting a listing already matched.

    Accepting confirms the match: the listing is taken, every other open
    request for it is declined, and the pickup pass is issued.
    """
    if status not in ("accepted", "declined"):
        return None
    record = get_request(request_id)
    if record is None or record.get("status") not in ("pending", "offered"):
        return None
    meal = get_meal(record["meal_id"])
    if status == "accepted" and (meal is None or meal.get("status") not in OPEN_STATUSES):
        return None

    now = _now()
    update = {"status": status, "responded_at": now}
    if status == "accepted":
        # The secret behind the collection QR code. Unguessable, and only
        # minted on acceptance so an unanswered request has nothing to scan.
        update["pickup_token"] = record.get("pickup_token") or uuid.uuid4().hex
        update["pickup_code"] = record.get("pickup_code") or _new_code(record["owner_uid"])
    _requests().document(request_id).update(update)
    record.update(update)

    if meal is not None:
        if status == "accepted":
            _set_meal(meal, status="confirmed", confirmed_at=now,
                      matched_request=request_id,
                      matched_uid=record.get("sender_uid", ""),
                      matched_name=record.get("organisation", ""))
            for other in _request_docs("meal_id", meal["id"]):
                if other["id"] != request_id and other.get("status") in ("pending", "offered"):
                    _requests().document(other["id"]).update({
                        "status": "declined",
                        "responded_at": now,
                        "decline_reason": "matched_elsewhere",
                    })
            if record.get("need_id"):
                _fulfil_need(record["need_id"], record, now)
        else:
            _reopen_if_idle(meal)
    return record


def cancel_request(record, by_uid, reason=""):
    """Withdraw a request or offer, or call off a confirmed pickup.

    A confirmed listing whose pickup is called off goes back on offer.
    Returns the updated record, or None once the food has changed hands.
    """
    if record.get("status") not in ACTIVE_REQUEST:
        return None
    was_confirmed = record["status"] == "accepted"
    update = {
        "status": "cancelled",
        "cancelled_at": _now(),
        "cancelled_by": by_uid,
        "cancel_reason": reason.strip(),
    }
    _requests().document(record["id"]).update(update)
    record.update(update)

    meal = get_meal(record["meal_id"])
    if meal is None:
        return record
    if was_confirmed:
        if meal.get("status") == "confirmed" and meal.get("matched_request", record["id"]) == record["id"]:
            _set_meal(meal, status="requested", matched_request="", matched_uid="",
                      matched_name="")
            _reopen_if_idle(meal)
    else:
        _reopen_if_idle(meal)
    return record


def ensure_pickup_token(record):
    """The request's pickup token, minting it and the code if missing.

    Requests accepted before pickup passes existed carry neither, so they are
    created on demand rather than only at acceptance.
    """
    if record.get("status") != "accepted":
        return ""
    update = {}
    if not record.get("pickup_token"):
        update["pickup_token"] = uuid.uuid4().hex
    if not record.get("pickup_code"):
        update["pickup_code"] = _new_code(record.get("owner_uid", ""))
    if update:
        _requests().document(record["id"]).update(update)
        record.update(update)
    return record["pickup_token"]


def request_by_token(token):
    """The request a pickup QR code points at, or None."""
    if not token:
        return None
    for record in _request_docs("pickup_token", token):
        return record
    return None


def request_by_code(owner_uid, code):
    """The provider's waiting pickup that a six-digit code belongs to, or None."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return None
    for record in requests_received(owner_uid):
        if record.get("status") == "accepted" and record.get("pickup_code") == code:
            return record
    return None


def set_pickup_details(record, collector_name="", collector_phone="",
                       pickup_eta="", pickup_note=""):
    """Who is coming and when, as set by the organization after acceptance."""
    if record.get("status") != "accepted":
        return None
    update = {
        "collector_name": collector_name.strip(),
        "collector_phone": collector_phone.strip(),
        "pickup_eta": pickup_eta.strip(),
        "pickup_note": pickup_note.strip(),
        "pickup_details_at": _now(),
    }
    _requests().document(record["id"]).update(update)
    record.update(update)
    return record


def set_handover_note(record, note):
    """Instructions from the provider for whoever collects ("use the back door")."""
    if record.get("status") != "accepted":
        return None
    update = {"handover_note": note.strip()}
    _requests().document(record["id"]).update(update)
    record.update(update)
    return record


def complete_pickup(request_id, via="qr", by_uid=""):
    """Mark a confirmed request as handed over. `via` is how the pass was
    checked (a VERIFIED_VIA key). Returns the request, or None."""
    record = get_request(request_id)
    if record is None or record.get("status") != "accepted":
        return None
    now = _now()
    update = {
        "status": "collected",
        "collected_at": now,
        "verified_via": via if via in VERIFIED_VIA else "manual",
        "verified_by": by_uid,
    }
    _requests().document(request_id).update(update)
    record.update(update)
    meal = get_meal(record["meal_id"])
    if meal is not None and meal.get("status") != "completed":
        _set_meal(meal, status="picked_up", picked_up_at=now)
    return record


def confirm_receipt(record, ok=True, note=""):
    """The organization confirms what arrived, completing the donation.

    With `ok` False the handover failed instead: it closes as "problem"
    (kept out of the impact figures, shown to the admins), and the listing
    goes back on offer so another organization can ask for it, unless its
    deadline has already passed.
    """
    if record.get("status") != "collected":
        return None
    now = _now()
    update = {
        "status": "completed" if ok else "problem",
        "completed_at": now,
        "receipt_ok": bool(ok),
        "receipt_note": note.strip(),
    }
    _requests().document(record["id"]).update(update)
    record.update(update)
    meal = get_meal(record["meal_id"])
    if meal is not None:
        if ok:
            _set_meal(meal, status="completed", completed_at=now)
        else:
            _set_meal(meal, status="available", matched_request="", matched_uid="",
                      matched_name="", picked_up_at="")
    return record


def provider_side(record):
    """(uid, name) of whoever gave the food in a handover.

    Posts written by community members before listings were provider-only
    flipped the roles: there the donor was the one who sent the request.
    """
    if record.get("sender_role") == "donor":
        return record.get("sender_uid", ""), record.get("organisation") or record.get("sender_name", "")
    return record.get("owner_uid", ""), record.get("owner_name", "")


def recipient_side(record):
    """(uid, name) of whoever received the food in a handover."""
    if record.get("sender_role") == "donor":
        return record.get("owner_uid", ""), record.get("owner_name", "")
    return record.get("sender_uid", ""), record.get("organisation") or record.get("sender_name", "")


# --------------------------------------------------------------------------
# Impact
#
# What each person has actually moved: completed handovers, the servings
# behind them, and the food waste that avoided. Weight is an estimate — one
# serving is counted as KG_PER_SERVING, the ~1.2 lb per meal that food banks
# use to convert between meals and kilograms. The climate figure uses the
# FAO's global average of about 2.5 kg CO2e per kg of food wasted.
# --------------------------------------------------------------------------

KG_PER_SERVING = 0.55
CO2E_PER_KG = 2.5


def _exchange_servings(record, meals):
    """How much food one completed handover moved.

    The post's own serving count is the truth about what changed hands; the
    number of people the asker mentioned is the fallback when a post never
    said.
    """
    meal_id = record.get("meal_id")
    if meal_id and meal_id not in meals:
        meals[meal_id] = get_meal(meal_id)
    meal = meals.get(meal_id)
    if meal:
        count = serving_count(meal)
        if count:
            return count
    return serving_count({"servings": record.get("people", "")}) or 0


def impact_stats(user):
    """Public tally for a profile page.

    Counted from completed pickups only, so nothing is claimed until food has
    actually changed hands.
    """
    uid = user["uid"]
    is_donor = user.get("role") == "donor"

    field = "owner_uid" if is_donor else "sender_uid"
    done = [r for r in _request_docs(field, uid) if r.get("status") in DONE_REQUEST]

    meals = {}
    servings = sum(_exchange_servings(record, meals) for record in done)
    posts = meals_by_author(uid)

    return {
        "is_donor": is_donor,
        "exchanges": len(done),
        "servings": servings,
        "kg": round(servings * KG_PER_SERVING, 1),
        "posts": len(posts),
        "people_helped": len({r.get("sender_uid") for r in done}) if is_donor
                         else len({r.get("owner_uid") for r in done}),
        "since": user.get("created_at", ""),
    }


def donation_history(user):
    """Every handover this member took part in, newest first, as rows ready
    for the history page and its CSV export."""
    uid = user["uid"]
    records = {r["id"]: r for r in _request_docs("owner_uid", uid)}
    records.update({r["id"]: r for r in _request_docs("sender_uid", uid)})

    meals = {}
    rows = []
    for record in records.values():
        if record.get("status") not in DONE_REQUEST:
            continue
        servings = _exchange_servings(record, meals)
        meal = meals.get(record.get("meal_id")) or {}
        giver_uid, giver_name = provider_side(record)
        taker_uid, taker_name = recipient_side(record)
        gave = giver_uid == uid
        other_uid, other_name = (taker_uid, taker_name) if gave else (giver_uid, giver_name)
        if not other_name and not gave:
            other_name = meal.get("author_name", "")
        rows.append({
            "id": record["id"],
            "meal_id": record.get("meal_id", ""),
            "title": record.get("meal_title") or meal.get("title", ""),
            "category": meal.get("category", ""),
            "when": record.get("collected_at") or record.get("completed_at") or record.get("responded_at", ""),
            "servings": servings,
            "kg": round(servings * KG_PER_SERVING, 1),
            "gave": gave,
            "other_uid": other_uid,
            "other_name": other_name,
            "status": record.get("status"),
            "verified_via": record.get("verified_via", ""),
            "receipt_ok": record.get("receipt_ok"),
            "receipt_note": record.get("receipt_note", ""),
        })
    rows.sort(key=lambda row: row["when"], reverse=True)
    return rows


# --------------------------------------------------------------------------
# Recommendation tracking
#
# Whether a recommendation worked can only be answered if what was recommended
# is written down, so each post shown in "Picked for you" is recorded against
# the viewer. One document per viewer-and-post pair, rewritten on later views,
# which keeps the collection the size of the pairs rather than the page views.
# --------------------------------------------------------------------------

def _impressions():
    return get_db().collection(IMPRESSIONS)


def _impression_id(viewer_uid, meal_id):
    return f"{viewer_uid}__{meal_id}"


def log_recommendations(viewer_uid, meals):
    """Record that these posts were recommended to this viewer."""
    now = _now()
    for meal in meals:
        doc = _impressions().document(_impression_id(viewer_uid, meal["id"]))
        doc.set({
            "viewer_uid": viewer_uid,
            "meal_id": meal["id"],
            "reason": meal.get("reason", ""),
            "shown_at": now,
        }, merge=True)


def was_recommended(viewer_uid, meal_id):
    """True if this post was ever recommended to this viewer."""
    return _impressions().document(_impression_id(viewer_uid, meal_id)).get().exists


def reference_servings(uid):
    """How many people the viewer's own latest post was for, or None.

    The fallback amount for organizations whose profile predates needs
    profiles and so does not say how many people they serve.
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


def last_received():
    """When each recipient organization last received food, as {uid: date},
    so matching can favour organizations that have gone without."""
    latest = {}
    for doc in _requests().stream():
        record = doc.to_dict()
        if record.get("status") not in DONE_REQUEST:
            continue
        uid, _ = recipient_side(record)
        day = _as_date(record.get("collected_at") or record.get("responded_at"))
        if uid and day and (uid not in latest or day > latest[uid]):
            latest[uid] = day
    return latest


# --------------------------------------------------------------------------
# Analytics
#
# Everything here is counted from the documents themselves rather than kept in
# a running tally, so the numbers cannot drift out of step with reality.
# --------------------------------------------------------------------------

PERIODS = {
    "day": ("Daily", 30),
    "week": ("Weekly", 12),
    "month": ("Monthly", 12),
}


def _as_date(value):
    """The local date of an ISO timestamp, or None."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(local_tz())
    return moment.date()


def _bucket_start(day, period):
    """The first day of the bucket a date belongs to."""
    if period == "day":
        return day
    if period == "week":
        return day - timedelta(days=day.weekday())   # Monday
    return day.replace(day=1)


def _bucket_label(start, period):
    if period == "day":
        return start.strftime("%d %b")
    if period == "week":
        return start.strftime("%d %b")
    return start.strftime("%b %Y")


def _step_back(start, period, steps):
    """Walk `steps` buckets backwards from a bucket start."""
    if period == "day":
        return start - timedelta(days=steps)
    if period == "week":
        return start - timedelta(weeks=steps)
    month = start.month - steps
    year = start.year + (month - 1) // 12
    return start.replace(year=year, month=(month - 1) % 12 + 1)


def analytics(period="week"):
    """Activity over time, food saved, and how recommendations performed."""
    if period not in PERIODS:
        period = "week"
    _, count = PERIODS[period]

    newest = _bucket_start(today(), period)
    starts = [_step_back(newest, period, i) for i in range(count - 1, -1, -1)]
    index = {start: position for position, start in enumerate(starts)}

    def slot(value):
        """Which bucket an ISO timestamp falls in, or None if out of range."""
        day = _as_date(value)
        if day is None:
            return None
        return index.get(_bucket_start(day, period))

    buckets = [{
        "label": _bucket_label(start, period),
        "start": start.isoformat(),
        "shared": 0,      # listings offering food
        "wanted": 0,      # posts asking for food (older community posts)
        "matched": 0,     # requests accepted
        "collected": 0,   # pickups completed
        "servings": 0,
        "kg": 0.0,
    } for start in starts]

    meals = {}
    for doc in _meals().stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        meals[doc.id] = data
        position = slot(data.get("created_at"))
        if position is not None:
            key = "shared" if data["author_role"] == "donor" else "wanted"
            buckets[position][key] += 1

    totals = {
        "posts": len(meals),
        "requests": 0,
        "matched": 0,
        "collected": 0,
        "declined": 0,
        "cancelled": 0,
        "servings": 0,
        "kg": 0.0,
    }
    recommended = {"requests": 0, "matched": 0, "collected": 0, "servings": 0}

    for doc in _requests().stream():
        record = doc.to_dict()
        status = record.get("status", "")
        from_us = bool(record.get("via_recommendation"))
        totals["requests"] += 1
        if from_us:
            recommended["requests"] += 1

        if status in ("accepted",) + DONE_REQUEST:
            totals["matched"] += 1
            if from_us:
                recommended["matched"] += 1
            position = slot(record.get("responded_at") or record.get("created_at"))
            if position is not None:
                buckets[position]["matched"] += 1
        elif status == "declined":
            totals["declined"] += 1
        elif status == "cancelled":
            totals["cancelled"] += 1

        if status in DONE_REQUEST:
            servings = _exchange_servings(record, meals)
            totals["collected"] += 1
            totals["servings"] += servings
            if from_us:
                recommended["collected"] += 1
                recommended["servings"] += servings
            position = slot(record.get("collected_at") or record.get("responded_at"))
            if position is not None:
                buckets[position]["collected"] += 1
                buckets[position]["servings"] += servings

    for bucket in buckets:
        bucket["kg"] = round(bucket["servings"] * KG_PER_SERVING, 1)
    totals["kg"] = round(totals["servings"] * KG_PER_SERVING, 1)
    recommended["kg"] = round(recommended["servings"] * KG_PER_SERVING, 1)

    impressions = sum(1 for _ in _impressions().stream())
    recommended["impressions"] = impressions
    recommended["click_rate"] = (
        round(recommended["requests"] / impressions * 100, 1) if impressions else 0.0
    )
    recommended["share_of_requests"] = (
        round(recommended["requests"] / totals["requests"] * 100, 1)
        if totals["requests"] else 0.0
    )
    recommended["completion_rate"] = (
        round(recommended["collected"] / recommended["requests"] * 100, 1)
        if recommended["requests"] else 0.0
    )
    totals["match_rate"] = (
        round(totals["matched"] / totals["requests"] * 100, 1)
        if totals["requests"] else 0.0
    )

    return {
        "period": period,
        "period_label": PERIODS[period][0],
        "buckets": buckets,
        "totals": totals,
        "recommended": recommended,
    }


# --------------------------------------------------------------------------
# Impact reports
#
# The monthly and all-time numbers behind the AI impact summary. They are
# computed here, exactly; the summary only puts them into words.
# --------------------------------------------------------------------------

def month_start(value=""):
    """The first day of a 'YYYY-MM' month, or of the current month."""
    try:
        return datetime.strptime(value, "%Y-%m").date()
    except (TypeError, ValueError):
        return today().replace(day=1)


def _next_month(start):
    return (start + timedelta(days=32)).replace(day=1)


def _summarise(records, meals, users):
    """The headline numbers for a set of completed handovers."""
    servings = sum(_exchange_servings(record, meals) for record in records)
    kg = servings * KG_PER_SERVING
    recipients = {recipient_side(record)[0] for record in records} - {""}
    providers = {provider_side(record)[0] for record in records} - {""}

    hours = []
    categories = Counter()
    for record in records:
        meal = meals.get(record.get("meal_id")) or {}
        if meal.get("category") in CATEGORIES:
            categories[CATEGORIES[meal["category"]]] += 1
        try:
            listed = datetime.fromisoformat(meal["created_at"])
            handed = datetime.fromisoformat(record["collected_at"])
            hours.append((handed - listed).total_seconds() / 3600)
        except (KeyError, TypeError, ValueError):
            pass

    groups = Counter()
    for uid in recipients:
        group = (users.get(uid) or {}).get("target_group")
        if group in TARGET_GROUPS:
            groups[TARGET_GROUPS[group]] += 1

    verified = sum(1 for record in records if record.get("verified_via") in ("qr", "code"))
    return {
        "donations": len(records),
        "servings": servings,
        "kg": round(kg, 1),
        "co2e_kg": round(kg * CO2E_PER_KG, 1),
        "organizations": len(recipients),
        "providers": len(providers),
        "top_categories": [name for name, _ in categories.most_common(3)],
        "groups_served": [name for name, _ in groups.most_common(3)],
        "median_hours_to_pickup": round(statistics.median(hours), 1) if hours else None,
        "verified_share": round(verified / len(records) * 100) if records else 0,
    }


def impact_report(month=""):
    """Numbers for one month, the month before it, and all time."""
    start = month_start(month)
    end = _next_month(start)
    previous = _step_back(start, "month", 1)

    meals = {}
    for doc in _meals().stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        meals[doc.id] = data
    users = {doc.id: doc.to_dict() for doc in _users().stream()}

    done, called_off = [], []
    for doc in _requests().stream():
        record = dict(doc.to_dict(), id=doc.id)
        if record.get("status") in DONE_REQUEST:
            done.append(record)
        elif record.get("status") == "cancelled" and not record.get("cancelled_with_listing"):
            called_off.append(record)

    def handed_over(record):
        return _as_date(record.get("collected_at") or record.get("responded_at"))

    def within(day, first, last):
        return day is not None and first <= day < last

    this_month = [r for r in done if within(handed_over(r), start, end)]
    last_month = [r for r in done if within(handed_over(r), previous, start)]

    listed = sum(
        1 for meal in meals.values()
        if meal["author_role"] == "donor" and within(_as_date(meal.get("created_at")), start, end)
    )
    # Withdrawn listings, plus requests and pickups called off on their own.
    cancellations = sum(
        1 for meal in meals.values()
        if meal.get("status") == "cancelled" and within(_as_date(meal.get("cancelled_at")), start, end)
    ) + sum(
        1 for record in called_off
        if within(_as_date(record.get("cancelled_at")), start, end)
    )

    report = {
        "month": start.strftime("%Y-%m"),
        "month_label": start.strftime("%B %Y"),
        "previous_label": previous.strftime("%B %Y"),
        "is_current": start == today().replace(day=1),
        "prev_month": previous.strftime("%Y-%m"),
        "next_month": end.strftime("%Y-%m") if end <= today() else "",
        "monthly": dict(_summarise(this_month, meals, users),
                        listings=listed, cancelled=cancellations),
        "previous": _summarise(last_month, meals, users),
        "cumulative": _summarise(done, meals, users),
        "kg_per_serving": KG_PER_SERVING,
        "co2e_per_kg": CO2E_PER_KG,
    }
    return report


def _reports():
    return get_db().collection(REPORTS)


def saved_summary(month, fingerprint):
    """A stored impact summary for this month, if the numbers still match."""
    doc = _reports().document(month).get()
    if not doc.exists:
        return None
    data = doc.to_dict()
    return data if data.get("fingerprint") == fingerprint else None


def save_summary(month, fingerprint, summary):
    _reports().document(month).set(dict(summary, fingerprint=fingerprint,
                                        generated_at=_now()))
