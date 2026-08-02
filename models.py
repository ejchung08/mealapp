"""Data access layer backed by Firestore."""
import uuid
from datetime import datetime, timezone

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
# Shared meals
# --------------------------------------------------------------------------

def _meals():
    return get_db().collection(MEALS)


def create_meal(donor, title, location, servings="", pickup_time="",
                description="", image=""):
    """Post a meal offer from a donor. `donor` is a user dict. Returns the meal."""
    meal_id = uuid.uuid4().hex
    record = {
        "donor_uid": donor["uid"],
        "donor_name": donor.get("name", ""),
        "title": title.strip(),
        "location": location.strip(),
        "servings": servings.strip(),
        "pickup_time": pickup_time.strip(),
        "description": description.strip(),
        "image": image,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _meals().document(meal_id).set(record)
    record["id"] = meal_id
    return record


def list_meals(limit=60):
    """Return shared meals, newest first."""
    query = _meals().order_by("created_at", direction=Query.DESCENDING).limit(limit)
    meals = []
    for doc in query.stream():
        data = doc.to_dict()
        data["id"] = doc.id
        meals.append(data)
    return meals
