"""Data access layer backed by Firestore."""
import re
import uuid
from datetime import date, datetime, timedelta, timezone

from google.cloud.firestore_v1 import FieldFilter
from werkzeug.security import check_password_hash, generate_password_hash

import geocode
from firebase_setup import get_db

USERS = "users"
MEALS = "meals"
REQUESTS = "requests"
IMPRESSIONS = "impressions"

# Where a request stands. A donor answers each one; nothing is auto-accepted.
REQUEST_STATUSES = {
    "pending": "Waiting for a reply",
    "accepted": "Accepted",
    "declined": "Declined",
    "collected": "Picked up",
}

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

# Handling details a donor states about the food they are sharing. Both are
# required when sharing; a community member asking for food states neither.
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

# Optional allergen warnings, ticked off by the donor.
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
                image="", storage="", packaging="", allergens=None):
    """Post a meal offer (donor) or a meal request (community member).

    `author` is a user dict; its role decides which kind of post this is.
    `pickup_date` is 'YYYY-MM-DD' and `pickup_time` 'HH:MM'; `expires_on` is
    the last 'YYYY-MM-DD' the post stays in the feed. `category` is a key of
    CATEGORIES and `servings` a number of people. `storage`, `packaging` and
    the `allergens` list are keys of the matching tables and describe how a
    donor's food is handled. Returns the stored post.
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
        "storage": storage.strip(),
        "packaging": packaging.strip(),
        "allergens": [key for key in (allergens or []) if key in ALLERGENS],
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


def get_meal(meal_id):
    """Return one post by id, or None. Expired posts are still returned so a
    link to them keeps working; callers decide what to do about that."""
    doc = _meals().document(meal_id).get()
    if not doc.exists:
        return None
    data = _normalise_meal(doc.to_dict())
    data["id"] = doc.id
    return data


def is_expired(meal):
    """True if this post's expiry day has already passed."""
    return _is_expired(meal, datetime.now(timezone.utc).date())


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


# --------------------------------------------------------------------------
# Requests
#
# Someone asks the author of a post for the food in it. The author answers,
# and only once they accept does the asker's phone number become visible to
# them — until then a request shows the group's name, how many people it is
# for, and the message, but no contact details.
# --------------------------------------------------------------------------

def _requests():
    return get_db().collection(REQUESTS)


def create_request(meal, sender, message, people="", organisation="",
                   via_recommendation=False):
    """Record a request from `sender` (a user dict) for `meal`.

    `via_recommendation` notes whether this post had been recommended to the
    sender, which is what makes the recommendations measurable later.
    """
    request_id = uuid.uuid4().hex
    record = {
        "meal_id": meal["id"],
        "meal_title": meal.get("title", ""),
        "owner_uid": meal.get("author_uid", ""),
        "sender_uid": sender["uid"],
        "sender_name": sender.get("name", ""),
        "sender_role": sender.get("role", ""),
        # Copied at request time so the owner sees what was true when asked.
        "sender_phone": sender.get("phone", ""),
        "sender_area": sender.get("address") or sender.get("location", ""),
        "organisation": organisation.strip() or sender.get("name", ""),
        "people": people.strip(),
        "message": message.strip(),
        "status": "pending",
        "via_recommendation": bool(via_recommendation),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "responded_at": "",
    }
    _requests().document(request_id).set(record)
    record["id"] = request_id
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
    """Requests other people made for this user's posts."""
    return _request_docs("owner_uid", uid)


def requests_sent(uid):
    """Requests this user made for other people's posts."""
    return _request_docs("sender_uid", uid)


def pending_count(uid):
    """How many requests are still waiting for this user's answer."""
    return sum(1 for r in requests_received(uid) if r.get("status") == "pending")


def request_for(meal_id, sender_uid):
    """This user's existing request for a post, or None."""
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


def answer_request(request_id, status):
    """Accept or decline a request. Returns the updated request, or None."""
    if status not in ("accepted", "declined"):
        return None
    record = get_request(request_id)
    if record is None:
        return None
    update = {
        "status": status,
        "responded_at": datetime.now(timezone.utc).isoformat(),
    }
    if status == "accepted" and not record.get("pickup_token"):
        # The secret behind the collection QR code. Unguessable, and only
        # minted on acceptance so an unanswered request has nothing to scan.
        update["pickup_token"] = uuid.uuid4().hex
    _requests().document(request_id).update(update)
    record.update(update)
    return record


def ensure_pickup_token(record):
    """The request's pickup token, minting one if it has none yet.

    Requests accepted before pickup codes existed carry no token, and neither
    would one accepted by an older copy of the app, so the token is created on
    demand rather than only at acceptance.
    """
    if record.get("status") != "accepted":
        return ""
    token = record.get("pickup_token")
    if not token:
        token = uuid.uuid4().hex
        _requests().document(record["id"]).update({"pickup_token": token})
        record["pickup_token"] = token
    return token


def request_by_token(token):
    """The accepted request a pickup QR code points at, or None."""
    if not token:
        return None
    for record in _request_docs("pickup_token", token):
        return record
    return None


def complete_pickup(request_id):
    """Mark an accepted request as collected. Returns the request, or None."""
    record = get_request(request_id)
    if record is None or record.get("status") != "accepted":
        return None
    update = {
        "status": "collected",
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }
    _requests().document(request_id).update(update)
    record.update(update)
    return record


# --------------------------------------------------------------------------
# Impact
#
# What each person has actually moved: completed handovers, the servings
# behind them, and the food waste that avoided. Weight is an estimate — one
# serving is counted as KG_PER_SERVING, the ~1.2 lb per meal that food banks
# use to convert between meals and kilograms.
# --------------------------------------------------------------------------

KG_PER_SERVING = 0.55


def meals_by_author(uid):
    """Every post this user has written, live or expired."""
    query = _meals().where(filter=FieldFilter("author_uid", "==", uid))
    posts = []
    for doc in query.stream():
        data = _normalise_meal(doc.to_dict())
        data["id"] = doc.id
        posts.append(data)
    return posts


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
    done = [r for r in _request_docs(field, uid) if r.get("status") == "collected"]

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
    now = datetime.now(timezone.utc).isoformat()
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
    """The date part of an ISO timestamp, or None."""
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None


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

    today = datetime.now(timezone.utc).date()
    newest = _bucket_start(today, period)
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
        "shared": 0,      # posts offering food
        "wanted": 0,      # posts asking for food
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

        if status in ("accepted", "collected"):
            totals["matched"] += 1
            if from_us:
                recommended["matched"] += 1
            position = slot(record.get("responded_at") or record.get("created_at"))
            if position is not None:
                buckets[position]["matched"] += 1
        elif status == "declined":
            totals["declined"] += 1

        if status == "collected":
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
