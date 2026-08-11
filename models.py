"""Data access layer backed by Firestore."""
import uuid
from datetime import date, datetime, timezone

from google.cloud.firestore_v1 import FieldFilter, Query
from werkzeug.security import check_password_hash, generate_password_hash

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


def create_meal(author, title, location, expires_on, pickup_date="",
                pickup_time="", servings="", description="", image=""):
    """Post a meal offer (donor) or a meal request (community member).

    `author` is a user dict; its role decides which kind of post this is.
    `pickup_date` is 'YYYY-MM-DD' and `pickup_time` 'HH:MM'; `expires_on` is
    the last 'YYYY-MM-DD' the post stays in the feed. Returns the stored post.
    """
    meal_id = uuid.uuid4().hex
    record = {
        "author_uid": author["uid"],
        "author_name": author.get("name", ""),
        "author_role": author.get("role", ""),
        "title": title.strip(),
        "location": location.strip(),
        "servings": servings.strip(),
        "pickup_date": pickup_date.strip(),
        "pickup_time": pickup_time.strip(),
        "expires_on": expires_on.strip(),
        "description": description.strip(),
        "image": image,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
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


def list_meals(author_role=None, limit=60):
    """Return live posts, newest first, optionally limited to one author role.

    Posts past their expiry date are dropped, so they leave the feed on their
    own with no clean-up job. Both filters are applied in Python: a Firestore
    where + order_by on different fields needs a composite index, and posts
    written before these fields existed have nothing to match on at all.
    """
    query = _meals().order_by("created_at", direction=Query.DESCENDING)
    today = datetime.now(timezone.utc).date()
    meals = []
    for doc in query.stream():
        data = _normalise_meal(doc.to_dict())
        if author_role and data["author_role"] != author_role:
            continue
        if _is_expired(data, today):
            continue
        data["id"] = doc.id
        meals.append(data)
        if len(meals) >= limit:
            break
    return meals
