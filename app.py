"""MealBridge — connecting surplus food providers with organizations in need."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from urllib.parse import quote_plus

import qrcode
import qrcode.image.svg
import requests
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.utils import secure_filename

import ai
import geocode
import matching
import models

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Photos uploaded before they were stored in Firestore sat here as files.
LEGACY_UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
# Vercel refuses request bodies over 4.5 MB before they reach the app, so the
# form stays under that. main.js shrinks bigger phone photos before sending.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
# Stored photos are re-encoded to fit this, well inside Firestore's 1 MiB
# limit per document.
MAX_STORED_IMAGE = 900 * 1024
PHOTO_EDGE = 1600
# Optional. With a key the matched pickup point is shown on an embedded
# Google map; without one it falls back to an OpenStreetMap embed, and the
# "open in Google Maps" links work either way since they need no key.
GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
# Who may use the admin pages, as a comma-separated list of emails.
ADMIN_EMAILS = {
    email.strip().lower()
    for email in os.environ.get("ADMIN_EMAILS", "").split(",")
    if email.strip()
}
# Optional. The address phones should open when they scan a pickup QR code,
# e.g. https://mealbridge.example.org. Without it the QR points at whatever
# address the page was opened on, which a phone cannot reach if that was
# 127.0.0.1. The in-app scanner reads the code either way.
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
# The address shown in the landing page's contact section.
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "").strip() or "echung28@missporters.org"

# CSS and JS live in public/static: Vercel serves public/ from its CDN at the
# same /static/... paths Flask uses when run locally.
app = Flask(__name__, static_folder="public/static", static_url_path="/static")
app.secret_key = os.environ.get("SECRET_KEY", "")
if not app.secret_key:
    if os.environ.get("VERCEL"):
        # With the development key anyone could forge a login cookie.
        raise RuntimeError("SECRET_KEY is not set. Add it to the Vercel project's "
                           "environment variables.")
    app.secret_key = "dev-secret-change-me"
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
# Forms carry no CSRF token, so keep the session cookie off cross-site POSTs.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("VERCEL"):
    # Always served over https there, so the session cookie never needs http.
    app.config["SESSION_COOKIE_SECURE"] = True

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@app.template_global()
def arrival_choices(meal, current=""):
    """(HH:MM, "3:15 PM") every 15 minutes across a listing's pickup window,
    for choosing an arrival time from a list instead of the browser's own
    time picker. A time already saved off that grid is kept in the list."""
    def minutes(clock):
        return int(clock[:2]) * 60 + int(clock[3:]) if CLOCK_RE.match(clock or "") else None

    start, end = minutes(meal.get("pickup_time")), minutes(meal.get("pickup_until"))
    if start is None or end is None or end <= start:
        start, end = 0, 23 * 60 + 45
    times = set(range(start, end + 1, 15))
    if minutes(current) is not None:
        times.add(minutes(current))
    return [(f"{t // 60:02d}:{t % 60:02d}",
             f"{(t // 60 - 1) % 12 + 1}:{t % 60:02d} {'AM' if t < 720 else 'PM'}")
            for t in sorted(times)]


PHONE_ERROR = "Please enter a US phone number with its area code, like (212) 555-0123."


@app.template_global()
def us_phone(text):
    """A US phone number written the usual way, "(212) 555-0123", or '' if
    `text` is not one. Any spacing or punctuation is fine, and so is a
    leading +1."""
    digits = re.sub(r"\D", "", text or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    # Area codes never start with 0 or 1.
    if len(digits) != 10 or digits[0] in "01":
        return ""
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


# --------------------------------------------------------------------------
# Accounts and access
# --------------------------------------------------------------------------

@app.before_request
def load_user():
    """Read the logged-in account fresh on every page, so an admin's approval
    shows up without logging out and back in."""
    g.user = None
    if request.endpoint == "static" or "uid" not in session:
        return
    g.user = models.get_by_uid(session["uid"])
    if g.user is None:
        session.clear()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def is_admin():
    """Admin either by a flag on the account or by the ADMIN_EMAILS list.

    The flag travels with the account, so it survives a deploy that does not
    carry the local .env; the email list stays as a way to grant access
    without touching the database.
    """
    user = g.get("user") or {}
    return bool(user.get("is_admin")) or user.get("email", "").lower() in ADMIN_EMAILS


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            # Same answer as a missing page, so the route does not advertise
            # itself to people who cannot use it.
            abort(404)
        return view(*args, **kwargs)

    return login_required(wrapped)


def can_act(user):
    """Verified organizations may list, request, offer, and accept. Admins
    are trusted without going through their own queue."""
    return models.is_verified(user) or is_admin()


def _not_verified_yet():
    flash("Your organization is waiting for verification. You can look around, "
          "and you'll be able to share or request food once an admin approves it.", "error")


def _local_path(target):
    """True for a path on this site. "//host" and "/\\host" are both read by
    browsers as another site, so neither counts."""
    return bool(target) and target.startswith("/") and target[1:2] not in ("/", "\\")


def _back(default_endpoint="requests_page", **values):
    """Where to go after a form post: the page it came from, if it said."""
    target = request.form.get("next", "")
    if _local_path(target):
        return redirect(target)
    return redirect(url_for(default_endpoint, **values))


@app.context_processor
def inject_user():
    user = g.get("user")
    context = {
        "current_user": user,
        "is_admin": is_admin(),
        "attention": models.needs_attention(user["uid"]) if user else 0,
        "pending_orgs": 0,
    }
    if user:
        context["role_label"] = models.ROLES.get(user.get("role"), "")
        context["verification"] = models.verification_of(user)
        context["can_act"] = can_act(user)
        if context["is_admin"]:
            context["pending_orgs"] = models.pending_verification_count()
    return context


@app.context_processor
def inject_tables():
    """The label tables every page may need to print a key as words."""
    return {
        "categories": models.CATEGORIES,
        "storage_options": models.STORAGE,
        "packaging_options": models.PACKAGING,
        "allergen_options": models.ALLERGENS,
        "diet_options": models.DIETS,
        "listing_states": models.LISTING_STATES,
        "statuses": models.REQUEST_STATUSES,
        "target_groups": models.TARGET_GROUPS,
        "provider_types": models.PROVIDER_TYPES,
        "recipient_types": models.RECIPIENT_TYPES,
        "availability_options": models.AVAILABILITY,
        "verification_states": models.VERIFICATION,
        "verified_via": models.VERIFIED_VIA,
        "need_states": models.NEED_STATES,
        "ai_enabled": ai.enabled(),
    }


# --------------------------------------------------------------------------
# Maps, locations and QR codes
# --------------------------------------------------------------------------

# LOCATION_NOTE: the viewer's current position is kept in their signed session
# cookie for this browser session only. It is never written to Firestore, never
# put in a URL, and never sent to the geocoding service — only the written
# addresses of posts are looked up there. Logging out clears it.
SESSION_LOCATION = "here"


_google_key_ok = None  # None until checked, then True or False


def google_maps_key():
    """The configured Google Maps key, but only if Google accepts it.

    A key that is expired or refused would render Google's own error box inside
    the page, which is worse than the OpenStreetMap fallback. So the key is
    tried once per process and dropped if it does not work. A network failure
    is not cached, so a blip does not disable Google for the whole run.
    """
    global _google_key_ok
    if not GOOGLE_MAPS_KEY:
        return ""
    if _google_key_ok is None:
        try:
            probe = requests.get(
                "https://www.google.com/maps/embed/v1/place",
                params={"key": GOOGLE_MAPS_KEY, "q": "Seoul"},
                timeout=5,
            )
        except requests.RequestException:
            return ""
        _google_key_ok = probe.status_code == 200
        if not _google_key_ok:
            app.logger.warning(
                "Google Maps key rejected (%s): %s. Falling back to OpenStreetMap.",
                probe.status_code, probe.text.strip()[:120],
            )
    return GOOGLE_MAPS_KEY if _google_key_ok else ""


def map_embed_url(point, address=""):
    """A map of the pickup point, embeddable in an iframe."""
    lat, lng = point
    key = google_maps_key()
    if key:
        query = quote_plus(address or f"{lat},{lng}")
        return ("https://www.google.com/maps/embed/v1/place"
                f"?key={key}&q={query}&zoom=16")
    # OpenStreetMap needs no key: a small box around the point, with a marker.
    span = 0.006
    bbox = f"{lng - span},{lat - span},{lng + span},{lat + span}"
    return ("https://www.openstreetmap.org/export/embed.html"
            f"?bbox={bbox}&layer=mapnik&marker={lat},{lng}")


def directions_url(destination, origin=None, mode="driving"):
    """A Google Maps directions link. Works without an API key."""
    lat, lng = destination
    parts = [
        "https://www.google.com/maps/dir/?api=1",
        f"destination={lat},{lng}",
        f"travelmode={mode}",
    ]
    if origin:
        parts.append(f"origin={origin[0]},{origin[1]}")
    return "&".join(parts)


def external_url(endpoint, **values):
    """An absolute link for outside the app — a QR code or a shared pass."""
    if PUBLIC_URL:
        return PUBLIC_URL + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def pickup_qr_svg(token):
    """The QR code on a pickup pass: the link a provider's camera opens."""
    return qr_svg(external_url("pickup", token=token))


def qr_svg(link):
    """An inline SVG QR code for a link.

    Drawn here rather than fetched from a QR service so a collection link
    never leaves the app.
    """
    # border=4 is the quiet zone the QR spec requires; anything less makes
    # scanners struggle against a busy background.
    image = qrcode.make(link, image_factory=qrcode.image.svg.SvgPathImage,
                        box_size=10, border=4)
    buffer = io.BytesIO()
    image.save(buffer)
    svg = buffer.getvalue().decode("utf-8")
    # Drop the XML declaration so the SVG can be inlined in the page, and let
    # CSS size it instead of the fixed millimetre width qrcode writes.
    svg = svg.split("?>", 1)[-1].strip()
    return re.sub(r'width="[^"]*" height="[^"]*"', 'class="qr-image"', svg, count=1)


def current_point():
    """The viewer's shared position as (lat, lon), or None."""
    here = session.get(SESSION_LOCATION)
    if not here:
        return None
    return (here["lat"], here["lng"])


@app.route("/location", methods=["POST"])
@login_required
def set_location():
    """Store the position the browser offered, for this session only."""
    data = request.get_json(silent=True) or {}
    try:
        lat, lng = float(data["lat"]), float(data["lng"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({"ok": False}), 400

    session[SESSION_LOCATION] = {"lat": lat, "lng": lng}
    return jsonify({"ok": True})


@app.route("/location/clear")
@login_required
def clear_location():
    """Go back to using the address from the viewer's profile."""
    session.pop(SESSION_LOCATION, None)
    return redirect(url_for("dashboard"))


# --------------------------------------------------------------------------
# Template filters
# --------------------------------------------------------------------------

@app.template_filter("brief_address")
def brief_address(value):
    """Coarsen an address so the feed never exposes an exact street address.

    With commas, the street line is dropped and the next two parts are kept
    ("12 Main St, Mapo, Seoul" becomes "Mapo, Seoul"). Without commas, any
    leading building number is dropped and the first two words are kept
    ("221B Baker Street London" becomes "Baker Street").
    """
    if not value:
        return "Location not given"

    parts = [part.strip() for part in str(value).split(",") if part.strip()]
    if not parts:
        return "Location not given"
    if len(parts) >= 3:
        # Drop the street line, keep the district/city that follow it.
        return ", ".join(parts[1:3])
    if len(parts) == 2:
        return ", ".join(parts)

    # Single-line address: drop tokens that start with a digit (house numbers).
    words = [w for w in parts[0].split() if not w[:1].isdigit()]
    brief = " ".join(words[:2])
    return brief or parts[0]


def _parse_date(value):
    """Parse a 'YYYY-MM-DD' form value into a date, or None if unusable."""
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


@app.template_filter("on_date")
def on_date(value):
    """Render a 'YYYY-MM-DD' post field as 'Wed 12 Aug'."""
    day = _parse_date(value)
    if day is None:
        return value or ""
    return day.strftime("%a %d %b")


@app.template_filter("pickup_window")
def pickup_window(meal):
    """A listing's pickup window: 'Today · 18:00–20:00', 'Wed 12 Aug · 18:00'."""
    days = models.pickup_in_days(meal)
    day = {0: "Today", 1: "Tomorrow"}.get(days) or on_date(meal.get("pickup_date", ""))
    start, end = meal.get("pickup_time", ""), meal.get("pickup_until", "")
    clock = f"{start}–{end}" if start and end else start
    return " · ".join(part for part in (day, clock) if part)


def _time_left(post):
    deadline = models.deadline_of(post)
    return deadline, (deadline - models.local_now() if deadline else None)


@app.template_filter("closes_in")
def closes_in(post):
    """How long a post stays up, short enough for a card: 'Closes in 40 min',
    'Closes in 5 h', 'Closes tomorrow 18:00', 'Closes Fri 10 Oct'."""
    deadline, left = _time_left(post)
    if deadline is None:
        return ""
    minutes = int(left.total_seconds() // 60)
    if minutes < 0:
        return "Closed"
    if minutes < 60:
        return f"Closes in {max(minutes, 1)} min"
    if minutes < 12 * 60:
        return f"Closes in {minutes // 60} h"
    days = (deadline.date() - models.today()).days
    if days == 0:
        return f"Closes today {deadline:%H:%M}"
    if days == 1:
        return f"Closes tomorrow {deadline:%H:%M}"
    return f"Closes {deadline:%a} {deadline.day} {deadline:%b}"


@app.template_filter("closing_soon")
def closing_soon(post):
    """True in the last three hours before a post comes down."""
    deadline, left = _time_left(post)
    return deadline is not None and timedelta(0) <= left < timedelta(hours=3)


@app.template_filter("dday")
def dday(post):
    """A job board's countdown to a post's deadline: 'Today', 'D-1', 'D-3'."""
    deadline = models.deadline_of(post)
    if deadline is None:
        return ""
    if deadline <= models.local_now():
        return "Closed"
    days = (deadline.date() - models.today()).days
    return "Today" if days == 0 else f"D-{days}"


@app.template_filter("due_time")
def due_time(post):
    """The deadline beside the countdown: 'until 21:00', or the day if later."""
    deadline = models.deadline_of(post)
    if deadline is None:
        return ""
    days = (deadline.date() - models.today()).days
    if days <= 1:
        return f"until {deadline:%H:%M}"
    return f"until {deadline:%a} {deadline.day} {deadline:%b}"


@app.template_filter("deadline_label")
def deadline_label(post):
    """A post's deadline in full: 'Today, 18:00', 'Fri 10 Oct, 18:00'."""
    deadline = models.deadline_of(post)
    if deadline is None:
        return ""
    days = (deadline.date() - models.today()).days
    day = {0: "Today", 1: "Tomorrow"}.get(days) or f"{deadline:%a} {deadline.day} {deadline:%b}"
    return f"{day}, {deadline:%H:%M}"


@app.template_filter("local_time")
def local_time(value):
    """Render an ISO timestamp in the platform's timezone: 'Wed 12 Aug, 18:32'."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(models.local_tz()).strftime("%a %d %b, %H:%M")


@app.template_filter("on_month")
def on_month(value):
    """Render an ISO timestamp as 'August 2026', for 'member since'."""
    try:
        return datetime.fromisoformat(value).strftime("%B %Y")
    except (TypeError, ValueError):
        return ""


@app.template_filter("allergen_label")
def allergen_label(key):
    """Name an allergen for use mid-sentence ("Contains milk, eggs")."""
    return models.ALLERGENS.get(key, key).lower()


@app.template_filter("org_name")
def org_name(user):
    return models.display_name(user or {})


@app.template_filter("labels")
def labels(keys, table):
    """Table keys as their labels: ['milk', 'eggs'] → ['Milk', 'Eggs']."""
    return [table.get(key, key) for key in keys or []]


@app.template_filter("time_ago")
def time_ago(value):
    """Render an ISO-8601 timestamp as 'Just now', '3 hours ago', etc."""
    if not value:
        return ""
    try:
        posted = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)

    seconds = (datetime.now(timezone.utc) - posted).total_seconds()
    if seconds < 60:
        return "Just now"

    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days < 7:
        return f"{days} day{'s' if days != 1 else ''} ago"
    weeks = days // 7
    if weeks < 5:
        return f"{weeks} week{'s' if weeks != 1 else ''} ago"
    return posted.strftime("%d %b %Y")


# --------------------------------------------------------------------------
# Landing, registration, login
# --------------------------------------------------------------------------

_landing_cache = {"at": 0.0, "totals": None}


@app.route("/")
def index():
    # The all-time numbers scan every record, so the landing page reuses
    # them for a few minutes instead of recounting on every visit.
    if _landing_cache["totals"] is None or time.monotonic() - _landing_cache["at"] > 300:
        try:
            _landing_cache["totals"] = models.impact_report()["cumulative"]
        except Exception:  # A landing page should render even if Firestore is down.
            app.logger.exception("Could not count impact for the landing page.")
            _landing_cache["totals"] = None
        _landing_cache["at"] = time.monotonic()
    return render_template("index.html", totals=_landing_cache["totals"],
                           contact_email=CONTACT_EMAIL)


def _read_org_form(role):
    """Read and check the organization fields for a role from the posted form.

    Returns (values, errors): the values ready to store, and messages to
    show. Shared by sign-up and the profile editor.
    """
    form = request.form
    values = {
        "organization": form.get("organization", "").strip(),
        "org_type": form.get("org_type", ""),
    }
    errors = []
    if not values["organization"]:
        errors.append("Please enter your organization's name.")
    if values["org_type"] not in models.ORG_TYPES.get(role, {}):
        errors.append("Please choose what kind of organization you are.")

    if role == "donor":
        values.update({
            "location": form.get("location", "").strip(),
            "operating_hours": form.get("operating_hours", "").strip(),
            "availability": form.get("availability", ""),
        })
        if not values["location"]:
            errors.append("Please enter your pickup address.")
        if not values["operating_hours"]:
            errors.append("Please enter your operating hours.")
        if values["availability"] not in models.AVAILABILITY:
            errors.append("Please say how often you expect to have surplus food.")
        return values, errors

    values.update({
        "address": form.get("address", "").strip(),
        "pickup_time": form.get("pickup_time", "").strip(),
        "target_group": form.get("target_group", ""),
        "people_served": form.get("people_served", "").strip(),
        "capacity": form.get("capacity", "").strip(),
        "cold_storage": form.get("cold_storage") == "yes",
        "food_needs": [k for k in form.getlist("food_needs") if k in models.CATEGORIES],
        "avoid_allergens": [k for k in form.getlist("avoid_allergens") if k in models.ALLERGENS],
        "diets": [k for k in form.getlist("diets") if k in models.DIETS],
        "dietary_notes": form.get("dietary_notes", "").strip()[:300],
    })
    # "Other" needs a word on what, and "No restriction" says the empty
    # requirements list is a choice rather than a skipped question.
    values["food_needs_other"] = (form.get("food_needs_other", "").strip()[:100]
                                  if "other" in values["food_needs"] else "")
    values["no_diets"] = form.get("diets_none") == "yes" and not values["diets"]
    if not values["address"]:
        errors.append("Please enter your organization's address.")
    if not values["pickup_time"]:
        errors.append("Please say when you can usually collect food.")
    if values["target_group"] not in models.TARGET_GROUPS:
        errors.append("Please choose who you serve.")
    if "other" in values["food_needs"] and not values["food_needs_other"]:
        errors.append("Please say what other food would help.")
    for field, label in (("people_served", "how many people you serve"),
                         ("capacity", "how many servings you can collect at once")):
        if values[field].isdigit() and int(values[field]) > 0:
            values[field] = int(values[field])
        else:
            errors.append(f"Please enter {label} as a number.")
    return values, errors


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))

    form = {}
    if request.method == "POST":
        form = {key: request.form.get(key, "").strip()
                for key in ("name", "email", "role", "phone")}
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        errors = []
        if form["role"] not in models.ROLES:
            errors.append("Please choose whether you provide food or receive it.")
        else:
            org, org_errors = _read_org_form(form["role"])
            form.update(org)
            errors.extend(org_errors)
        if not form["name"]:
            errors.append("Please enter a contact person's name.")
        if not form["phone"]:
            errors.append("Please enter a contact number.")
        elif not us_phone(form["phone"]):
            errors.append(PHONE_ERROR)
        else:
            form["phone"] = us_phone(form["phone"])
        if not EMAIL_RE.match(form["email"]):
            errors.append("Please enter a valid email address.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters long.")
        if password != confirm:
            errors.append("Passwords do not match.")
        if not errors and models.find_by_email(form["email"]):
            errors.append("An account with that email already exists.")

        if errors:
            for message in errors:
                flash(message, "error")
        else:
            role = form.pop("role")
            models.create_user(
                name=form.pop("name"),
                email=form.pop("email"),
                password=password,
                role=role,
                phone=form.pop("phone"),
                **form,
            )
            flash("Account created. You can log in now; an admin will verify your "
                  "organization shortly.", "success")
            return redirect(url_for("login"))

    if request.method == "GET" and request.args.get("role") in models.ROLES:
        # "Register as a provider" and similar links pick the role up front.
        form["role"] = request.args["role"]
    return render_template("register.html", roles=models.ROLES, form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))

    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        user = models.find_by_email(email) if email else None
        if not user or not models.verify_password(user, password):
            flash("Incorrect email or password.", "error")
        else:
            session.clear()
            session["uid"] = user["uid"]
            flash(f"Welcome back, {models.display_name(user)}!", "success")
            next_page = request.args.get("next", "")
            if _local_path(next_page):
                return redirect(next_page)
            return redirect(url_for("dashboard"))

    return render_template("login.html", email=email)


# --------------------------------------------------------------------------
# Dashboards
# --------------------------------------------------------------------------

@app.route("/dashboard")
@login_required
def dashboard():
    if g.user.get("role") == "donor":
        return _provider_dashboard(g.user)
    return _recipient_dashboard(g.user)


# The order a provider's own listings are shown in: things needing attention
# first, finished ones last.
LISTING_ORDER = ["requested", "confirmed", "available", "picked_up", "expired",
                 "completed", "cancelled"]


def _provider_dashboard(user):
    listings = models.meals_by_author(user["uid"])
    received = models.requests_received(user["uid"])
    waiting = Counter(r["meal_id"] for r in received if r.get("status") == "pending")
    by_id = {meal["id"]: meal for meal in listings}

    for meal in listings:
        meal["state"] = models.listing_state(meal)
        meal["waiting"] = waiting[meal["id"]]
    listings.sort(key=lambda m: m.get("created_at", ""), reverse=True)
    listings.sort(key=lambda m: LISTING_ORDER.index(m["state"]) if m["state"] in LISTING_ORDER else 99)
    live = [m for m in listings if m["state"] in ("available", "requested", "confirmed", "picked_up")]
    past = [m for m in listings if m not in live][:6]

    pickups = [r for r in received if r.get("status") == "accepted"]
    for record in pickups:
        record["meal"] = by_id.get(record["meal_id"]) or {}
    pickups.sort(key=lambda r: (r["meal"].get("pickup_date", "9"), r["meal"].get("pickup_time", "")))

    shared = sum(
        models.serving_count(by_id.get(r["meal_id"], {})) or 0
        for r in received if r.get("status") in models.DONE_REQUEST
    )
    stats = {
        "open": sum(1 for m in listings if m["state"] in models.OPEN_STATUSES),
        "waiting": sum(waiting.values()),
        "today": sum(1 for r in pickups if models.pickup_in_days(r["meal"]) == 0),
        "servings": shared,
    }
    board = matching.needs_board(models.recipient_orgs(), user) if can_act(user) else []
    needs_open = models.list_needs(here=models.user_point(user))
    to_answer = [r for r in received if r.get("status") == "pending"]
    for record in to_answer:
        record["meal"] = by_id.get(record["meal_id"]) or {}
    to_answer.sort(key=lambda r: r.get("created_at", ""))
    return render_template("provider_dashboard.html", user=user, live=live, past=past,
                           pickups=pickups, stats=stats, board=board, to_answer=to_answer,
                           needs=needs_open[:4], needs_total=len(needs_open))


def _recipient_dashboard(user):
    # Feed controls come from the query string so a filtered feed can be
    # bookmarked and shared. Unknown values fall back to "no filter".
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    bucket = request.args.get("servings", "")
    within = request.args.get("within", "")
    when = request.args.get("when", "")
    sort = request.args.get("sort", "new")
    if category not in models.CATEGORIES:
        category = ""
    if bucket not in models.SERVING_BUCKETS:
        bucket = ""
    if within not in models.DISTANCES:
        within = ""
    if when not in models.PICKUP_WHEN:
        when = ""
    if sort not in models.SORTS:
        sort = "new"

    here = current_point()
    origin = here or models.user_point(user)
    meals = models.list_meals(
        author_role="donor",
        query=search,
        category=category,
        bucket=bucket,
        sort=sort,
        here=origin,
        within_km=float(within) if within else None,
        when=when,
    )

    # Recommendations only lead the default feed. Once the viewer searches or
    # picks a sort order, that ordering is theirs and nothing jumps the queue.
    filtered = bool(search or category or bucket or within or when)
    recommended = []
    if not filtered and sort == "new":
        recommended, meals = matching.pick_recommended(meals, user, here=here)
        if recommended:
            models.log_recommendations(user["uid"], recommended)
    else:
        for meal in meals:
            meal["fit"] = matching.fit(meal, user, here=here)

    sent = models.requests_sent(user["uid"])
    for record in sent:
        if record.get("status") in ("offered", "accepted", "collected"):
            # For the photo beside each item that needs an answer.
            record["meal"] = models.get_meal(record["meal_id"]) or {}
    return render_template(
        "dashboard.html",
        user=user,
        meals=meals,
        recommended=recommended,
        buckets=models.SERVING_BUCKETS,
        distances=models.DISTANCES,
        pickup_when=models.PICKUP_WHEN,
        # The orders worth a word above the list; the rest still work by link.
        sorts={key: models.SORTS[key] for key in ("new", "pickup", "near", "servings")},
        filters={"q": search, "category": category, "servings": bucket,
                 "within": within, "when": when, "sort": sort},
        filtered=filtered,
        using_here=here is not None,
        have_origin=origin is not None,
        home_address=models.user_address(user),
        my_needs=[n for n in models.needs_by_author(user["uid"]) if n["state"] == "open"],
        offers=[r for r in sent if r.get("status") == "offered"],
        passes=[r for r in sent if r.get("status") == "accepted"],
        to_confirm=[r for r in sent if r.get("status") == "collected"],
    )


# --------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------

def _save_image(file_storage):
    """Store an uploaded photo and return its id, or '' if none was sent.

    Photos are kept in Firestore rather than on disk, because a Vercel
    deployment has no disk that outlives a request. Each one is shrunk and
    re-encoded first: that keeps it under the size a document may hold, and
    drops the EXIF data phones attach, which often includes where the photo
    was taken.

    Raises ValueError if the file is not a readable image.
    """
    if file_storage is None or not file_storage.filename:
        return ""

    extension = os.path.splitext(secure_filename(file_storage.filename))[1].lower()
    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError(
            "Image must be a PNG, JPG, GIF, or WEBP file."
        )

    try:
        image = ImageOps.exif_transpose(Image.open(file_storage.stream))
        image.thumbnail((PHOTO_EDGE, PHOTO_EDGE))
        if image.mode in ("RGBA", "LA", "P"):
            # Transparent areas would turn black as JPEG; put them on white.
            image = image.convert("RGBA")
            flat = Image.new("RGB", image.size, (255, 255, 255))
            flat.paste(image, mask=image.getchannel("A"))
            image = flat
        elif image.mode != "RGB":
            image = image.convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
        raise ValueError("That file could not be read as an image.")

    for quality in (82, 72, 62, 52):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, optimize=True)
        if buffer.tell() <= MAX_STORED_IMAGE:
            return models.save_image(buffer.getvalue(), "image/jpeg")
    raise ValueError("That photo is too detailed to store. Please try another one.")


@app.template_filter("photo_url")
def photo_url(image):
    """Where a listing's photo is served from: an id for photos stored in
    Firestore, a filename for ones saved as files before that."""
    if re.fullmatch(r"[0-9a-f]{32}", image or ""):
        return url_for("listing_photo", image_id=image)
    return url_for("legacy_upload", filename=image)


@app.template_filter("food_photo")
def food_photo(post):
    """The picture to show for a listing or need post: its own photo if it
    has one, otherwise one shared "no photo" picture, the way a profile
    without a picture gets a default one (public/static/img/no-photo.webp)."""
    post = post or {}
    if post.get("image"):
        return photo_url(post["image"])
    return url_for("static", filename="img/no-photo.webp")


@app.template_global()
def filter_url(**changes):
    """This page's address with some query values changed. A value of None
    or "" drops that key, which is how a filter chip removes itself."""
    args = {key: value for key, value in request.args.items() if value}
    for key, value in changes.items():
        if value:
            args[key] = value
        else:
            args.pop(key, None)
    return url_for(request.endpoint, **(request.view_args or {}), **args)


@app.route("/photos/<image_id>")
def listing_photo(image_id):
    """A listing photo. An id's photo never changes, so browsers and Vercel's
    CDN may keep it for good instead of asking Firestore again."""
    if not re.fullmatch(r"[0-9a-f]{32}", image_id):
        abort(404)
    image = models.get_image(image_id)
    if image is None:
        abort(404)
    response = Response(bytes(image["data"]), mimetype=image.get("content_type", "image/jpeg"))
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@app.route("/uploads/<path:filename>")
def legacy_upload(filename):
    return send_from_directory(LEGACY_UPLOAD_DIR, filename)


LISTING_TEXT_FIELDS = ["title", "location", "category", "servings", "quantity_note",
                       "pickup_date", "pickup_time", "pickup_until", "expires_on",
                       "closes_at", "description", "storage", "packaging"]


@app.route("/meals/new", methods=["GET", "POST"])
@login_required
def new_meal():
    user = g.user
    if user.get("role") != "donor":
        # Recipients state what they need once, in their profile, and
        # matching brings suitable food to them.
        flash("Organizations receiving food describe their needs in their profile, "
              "and matching suggests them to providers.", "success")
        return redirect(url_for("edit_profile"))
    if not can_act(user):
        _not_verified_yet()
        return redirect(url_for("dashboard"))

    # Answering an organization's need post: the listing is offered to it
    # as soon as it is published.
    need = models.get_need(request.values.get("need", "")) if request.values.get("need") else None
    if need is not None and models.need_state(need) != "open":
        flash("That need post is no longer open, so this listing won't be offered to it.", "error")
        need = None

    form, errors, kept_image = {}, {}, ""
    if request.method == "POST":
        form = {key: request.form.get(key, "").strip() for key in LISTING_TEXT_FIELDS}
        # Ticked boxes arrive as repeated values; ignore anything unrecognised.
        form["allergens"] = [k for k in request.form.getlist("allergens") if k in models.ALLERGENS]
        form["diets"] = models.with_implied_diets(
            [k for k in request.form.getlist("diets") if k in models.DIETS])
        # Which assistant drafted the fields, if one did: "ai" or "rules".
        assisted = request.form.get("assisted", "")
        if assisted not in ("ai", "rules"):
            assisted = ""

        # Keyed by field, so the form can mark just the fields to fix.
        errors = {}
        if not form["title"]:
            errors.setdefault("title", "Please give the food a title.")
        if form["category"] not in models.CATEGORIES:
            errors.setdefault("category", "Please choose what kind of food this is.")
        if not (form["servings"].isdigit() and int(form["servings"]) > 0):
            errors.setdefault("servings", "Please enter how many servings there are, as a number.")
        if not form["location"]:
            errors.setdefault("location", "Please enter a pickup location.")
        if form["storage"] not in models.STORAGE:
            errors.setdefault("storage", "Please say how the food is stored.")
        if form["packaging"] not in models.PACKAGING:
            errors.setdefault("packaging", "Please say how the food is packaged.")

        today = models.today()
        pickup_day = _parse_date(form["pickup_date"])
        if pickup_day is None:
            errors.setdefault("pickup_date", "Please choose the pickup day.")
        elif pickup_day < today:
            errors.setdefault("pickup_date", "The pickup day cannot be in the past.")
        if not CLOCK_RE.match(form["pickup_time"]):
            errors.setdefault("pickup_time", "Please enter when the pickup window opens.")
        if not CLOCK_RE.match(form["pickup_until"]):
            errors.setdefault("pickup_until", "Please enter when the pickup window closes.")
        elif CLOCK_RE.match(form["pickup_time"]) and form["pickup_until"] <= form["pickup_time"]:
            errors.setdefault("pickup_until", "The pickup window must close after it opens.")

        # The deadline: when the listing comes down by itself. By default the
        # end of the pickup window; it can be earlier, never later.
        expiry_day = _parse_date(form["expires_on"]) or pickup_day
        if not form["closes_at"]:
            form["closes_at"] = form["pickup_until"] if expiry_day == pickup_day else "23:59"
        if not CLOCK_RE.match(form["closes_at"]):
            errors.setdefault("closes_at", "Please enter the closing time as HH:MM.")
        elif expiry_day is not None:
            form["expires_on"] = expiry_day.isoformat()
            deadline = models.deadline_of(form)
            if deadline <= models.local_now():
                errors.setdefault("closes_at", "The deadline has already passed. Choose a later time.")
            elif pickup_day and CLOCK_RE.match(form["pickup_until"]) and deadline > datetime.combine(
                    pickup_day, datetime.strptime(form["pickup_until"], "%H:%M").time()):
                errors.setdefault("closes_at", "The listing has to come down by the end of the pickup window.")
        if assisted and request.form.get("reviewed") != "yes":
            errors.setdefault("reviewed", "Please confirm you have checked the details the assistant filled in.")

        # A photo is stored as soon as it arrives, so a form sent back to fix
        # some other field keeps it rather than asking for it again.
        image = request.form.get("kept_image", "")
        if not re.fullmatch(r"[0-9a-f]{32}", image):
            image = ""
        try:
            image = _save_image(request.files.get("image")) or image
        except ValueError as exc:
            errors.setdefault("image", str(exc))
        kept_image = image

        if errors:
            flash("Please fix the highlighted field below." if len(errors) == 1
                  else f"Please fix the {len(errors)} highlighted fields below.", "error")
        else:
            meal = models.create_meal(author=user, image=image, assisted_by=assisted, **form)
            if need is not None:
                _offer_for_need(meal, need)
            else:
                flash("Listed. Offer it to one of the organizations suggested below, or "
                      "wait for requests.", "success")
            return redirect(url_for("meal_detail", meal_id=meal["id"]))

    form.setdefault("location", models.user_address(user))
    if need is not None and request.method == "GET":
        form.update(category=need.get("category", ""), servings=need.get("people", ""))
    return render_template(
        "meal_form.html",
        form=form,
        errors=errors,
        kept_image=kept_image,
        need=need,
        today=models.today().isoformat(),
    )


def _offer_for_need(meal, need):
    """Offer a just-published listing to the organization whose need post it
    answers, unless it contains something they can't take."""
    org = models.get_by_uid(need["author_uid"])
    if org is None or not models.is_verified(org):
        flash("Listed, but that organization can no longer receive offers.", "error")
        return
    result = matching.fit(meal, org)
    if result["blocked"]:
        flash(f"Listed, but not offered to {models.display_name(org)}: {result['blocked']}", "error")
        return
    reason = "; ".join(result["reasons"][:3])
    models.create_offer(meal, org, message=f"For your post: {need['title']}", reason=reason,
                        need_id=need["id"])
    flash(f"Listed and offered to {models.display_name(org)}. It's theirs once they accept.", "success")


@app.route("/ai/listing-draft", methods=["POST"])
@login_required
def listing_draft():
    """Draft listing fields from a provider's note, for the form to fill in."""
    user = g.user
    if user.get("role") != "donor" or not can_act(user):
        return jsonify({"error": "Only verified food providers can use the assistant."}), 403
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    if len(text) < 8:
        return jsonify({"error": "Write a sentence or two about the food first."}), 400
    if not ai.allow(user["uid"]):
        return jsonify({"error": "Too many drafts in a row. Please wait a few minutes."}), 429
    return jsonify(ai.draft_listing(text, provider=user))


def _match_key(meal, suggested):
    """Changes whenever anything the match review looked at changes."""
    payload = json.dumps(ai.match_candidates(meal, suggested), sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _match_panel(meal, fetch_ai=True):
    """Suggested organizations for a listing, with explanations.

    Uses a stored AI review when the facts behind it are unchanged; otherwise
    shows the engine's own explanations and, if AI is on, `needs_ai` tells
    the page to fetch a fresh review in the background.
    """
    suggested, ruled_out = matching.rank_orgs(meal, models.recipient_orgs(), models.last_received())
    key = _match_key(meal, suggested)
    stored = meal.get("ai_matches") or {}
    if stored.get("key") == key:
        review = stored
    elif fetch_ai and ai.enabled() and ai.allow(g.user["uid"]):
        review = ai.review_matches(meal, suggested)
        if review["source"] == "ai":
            models.remember_match_review(meal, key, review)
    else:
        review = {"items": ai.rule_explanations(suggested), "source": "rules"}

    by_uid = {item["org"]["uid"]: item for item in suggested}
    existing = {r["sender_uid"]: r for r in models.requests_for_meal(meal["id"])}
    cards = []
    for choice in review["items"]:
        item = by_uid.get(choice["uid"])
        if item is None:
            continue
        cards.append(dict(item, fit_label=choice["fit"], explanation=choice["explanation"],
                          existing=existing.get(choice["uid"])))
    return {
        "cards": cards,
        "ruled_out": ruled_out,
        "source": review["source"],
        "needs_ai": ai.enabled() and review["source"] != "ai" and bool(suggested),
    }


@app.route("/meals/<meal_id>")
@login_required
def meal_detail(meal_id):
    user = g.user
    meal = models.get_meal(meal_id)
    if meal is None:
        flash("That listing could not be found.", "error")
        return redirect(url_for("dashboard"))

    is_mine = meal["author_uid"] == user["uid"]
    if not is_mine and user.get("role") == "donor" and not is_admin():
        # Providers have no use for each other's listings.
        abort(404)
    state = models.listing_state(meal)
    context = {"meal": meal, "state": state, "is_mine": is_mine, "user": user,
               "flow": models.LISTING_FLOW}

    if is_mine:
        records = models.requests_for_meal(meal_id)
        context["waiting"] = [r for r in records if r.get("status") == "pending"]
        context["offered"] = [r for r in records if r.get("status") == "offered"]
        context["confirmed"] = next(
            (r for r in records if r.get("status") in ("accepted",) + models.DONE_REQUEST), None)
        if state in models.OPEN_STATUSES and can_act(user):
            # The AI review is fetched by the page afterwards, so the listing
            # never waits on it.
            context["matches"] = _match_panel(meal, fetch_ai=False)
    else:
        my_request = models.request_for(meal_id, user["uid"])
        # A withdrawn request, or one turned down only because the food went
        # to someone else and has since come back, can be made again.
        closed = my_request is None or my_request.get("status") == "cancelled" or (
            my_request.get("status") == "declined"
            and my_request.get("decline_reason") == "matched_elsewhere")
        context.update(
            my_request=my_request,
            can_ask=(user.get("role") == "community" and meal["author_role"] == "donor"
                     and state in models.OPEN_STATUSES and closed),
            fit=matching.fit(meal, user, here=current_point()) if user.get("role") == "community" else None,
            distance_km=geocode.distance_km(current_point() or models.user_point(user),
                                            models.meal_point(meal)),
        )
        # Once a request is accepted the two sides are matched, so the asker
        # gets the exact address, contact details, directions, and the pass.
        if my_request and my_request.get("status") in ("accepted",) + models.DONE_REQUEST:
            context["match"] = _match_details(meal, current_point())
    return render_template("meal_detail.html", **context)


@app.route("/meals/<meal_id>/matches")
@login_required
def meal_matches(meal_id):
    """The suggested-organizations panel, with a fresh AI review. Fetched by
    the listing page after it loads."""
    meal = models.get_meal(meal_id)
    if meal is None or meal["author_uid"] != g.user["uid"]:
        abort(404)
    if models.listing_state(meal) not in models.OPEN_STATUSES or not can_act(g.user):
        return ""
    return render_template("_matches.html", meal=meal, matches=_match_panel(meal))


def _match_details(meal, here):
    """Everything the asker needs to go and collect: who, where, how far.

    `here` is the asker's current position if they shared one, which is what
    the travel time is measured from.
    """
    poster = models.get_by_uid(meal.get("author_uid", "")) or {}
    point = models.meal_point(meal)
    if point is None:
        # The address was never geocoded; try once now so the map still works.
        point = geocode.locate(meal.get("location", ""))

    details = {
        "name": meal.get("author_name", ""),
        "phone": poster.get("phone", ""),
        "email": poster.get("email", ""),
        "hours": poster.get("operating_hours", ""),
        "address": meal.get("location", ""),
        "point": point,
        "map_url": map_embed_url(point, meal.get("location", "")) if point else "",
        "using_google": bool(google_maps_key()),
        "trip": geocode.route(here, point) if here and point else None,
        "have_origin": here is not None,
        "directions": {
            mode: directions_url(point, origin=here, mode=mode)
            for mode in ("driving", "transit", "walking")
        } if point else {},
    }
    return details


@app.route("/meals/<meal_id>/request", methods=["POST"])
@login_required
def request_meal(meal_id):
    user = g.user
    meal = models.get_meal(meal_id)
    if meal is None:
        flash("That listing could not be found.", "error")
        return redirect(url_for("dashboard"))

    message = request.form.get("message", "").strip()
    people = request.form.get("people", "").strip()
    organisation = request.form.get("organisation", "").strip()
    pickup_eta = request.form.get("pickup_eta", "").strip()

    errors = []
    previous = models.request_for(meal_id, user["uid"])
    if meal["author_uid"] == user["uid"]:
        errors.append("You cannot request your own listing.")
    elif user.get("role") != "community" or meal["author_role"] != "donor":
        errors.append("Only recipient organizations can request listed food.")
    elif not can_act(user):
        _not_verified_yet()
        return redirect(url_for("meal_detail", meal_id=meal_id))
    if not models.is_open(meal):
        errors.append("This listing is no longer taking requests.")
    if previous and previous.get("status") in models.ACTIVE_REQUEST:
        errors.append("You have already asked about this listing.")
    if not message:
        errors.append("Please write a short message.")
    if people and not people.isdigit():
        errors.append("Please enter the number of people as a number.")
    if pickup_eta and not CLOCK_RE.match(pickup_eta):
        errors.append("Please enter the pickup time as HH:MM.")

    if errors:
        for error in errors:
            flash(error, "error")
    else:
        models.create_request(
            meal, user, message, people=people, organisation=organisation,
            via_recommendation=models.was_recommended(user["uid"], meal_id),
            pickup_eta=pickup_eta,
        )
        flash("Your request has been sent. You'll get a pickup pass here once "
              f"{meal['author_name']} confirms.", "success")
    return redirect(url_for("meal_detail", meal_id=meal_id))


@app.route("/meals/<meal_id>/offer/<org_uid>", methods=["POST"])
@login_required
def offer_meal(meal_id, org_uid):
    """A provider offers its listing to an organization matching suggested."""
    user = g.user
    meal = models.get_meal(meal_id)
    org = models.get_by_uid(org_uid)
    if meal is None or meal["author_uid"] != user["uid"]:
        flash("That listing could not be found.", "error")
        return redirect(url_for("dashboard"))
    if not can_act(user):
        _not_verified_yet()
        return redirect(url_for("meal_detail", meal_id=meal_id))
    if org is None or org.get("role") != "community" or not models.is_verified(org):
        flash("That organization cannot receive offers.", "error")
        return redirect(url_for("meal_detail", meal_id=meal_id))
    if not models.is_open(meal):
        flash("This listing is no longer open.", "error")
        return redirect(url_for("meal_detail", meal_id=meal_id))
    previous = models.request_for(meal_id, org_uid)
    if previous and previous.get("status") in models.ACTIVE_REQUEST:
        flash(f"{models.display_name(org)} already has a request or offer for this listing.", "error")
        return redirect(url_for("meal_detail", meal_id=meal_id))

    # The explanation the provider saw travels with the offer, so the
    # organization is told why it was chosen.
    stored = {item["uid"]: item for item in (meal.get("ai_matches") or {}).get("items", [])}
    reason = (stored.get(org_uid) or {}).get("explanation", "")
    if not reason:
        result = matching.fit(meal, org)
        reason = "; ".join(result["reasons"][:3])
    models.create_offer(meal, org, message=request.form.get("message", ""), reason=reason)
    flash(f"Offered to {models.display_name(org)}. It's theirs once they accept.", "success")
    return redirect(url_for("meal_detail", meal_id=meal_id))


@app.route("/meals/<meal_id>/cancel", methods=["POST"])
@login_required
def cancel_meal(meal_id):
    meal = models.get_meal(meal_id)
    if meal is None or meal["author_uid"] != g.user["uid"]:
        flash("That listing could not be found.", "error")
        return redirect(url_for("dashboard"))
    if models.cancel_meal(meal, g.user["uid"], request.form.get("reason", "")):
        flash("Listing withdrawn. Anyone who had asked for it has been told.", "success")
    else:
        flash("This food has already been handed over, so the listing can't be withdrawn.", "error")
    return redirect(url_for("meal_detail", meal_id=meal_id))


# --------------------------------------------------------------------------
# Requests, offers and pickups
# --------------------------------------------------------------------------

def _pickup_place(meal):
    """Address, map and directions for the listing a request was made against."""
    if meal is None:
        return None
    point = models.meal_point(meal) or geocode.locate(meal.get("location", ""))
    return {
        "address": meal.get("location", ""),
        "map_url": map_embed_url(point, meal.get("location", "")) if point else "",
        "directions": directions_url(point, origin=current_point(), mode="transit") if point else "",
        "window": pickup_window(meal),
        # The whole listing, so the request card can unfold its full details
        # without sending the reader to another page.
        "meal": meal,
    }


# --------------------------------------------------------------------------
# Need posts
# --------------------------------------------------------------------------

NEED_TEXT_FIELDS = ["title", "category", "people", "expires_on", "closes_at", "description"]


@app.route("/needs")
@login_required
def needs():
    """Providers browse what organizations need; an organization sees its own posts."""
    user = g.user
    if user.get("role") == "community":
        posts = models.needs_by_author(user["uid"])
        for post in posts:
            post["offers"] = models.offers_for_need(post["id"])
        return render_template("needs_mine.html", posts=posts)

    search = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    within = request.args.get("within", "")
    size = request.args.get("size", "")
    due = request.args.get("due", "")
    sort = request.args.get("sort", "soon")
    if category not in models.CATEGORIES:
        category = ""
    if within not in models.DISTANCES:
        within = ""
    if size not in models.NEED_SIZES:
        size = ""
    if due not in models.NEED_DUE:
        due = ""
    if sort not in models.NEED_SORTS:
        sort = "soon"
    here = current_point()
    origin = here or models.user_point(user)
    posts = models.list_needs(query=search, category=category, here=origin, sort=sort,
                              within_km=float(within) if within else None, size=size, due=due)
    return render_template(
        "needs.html",
        posts=posts,
        sorts=models.NEED_SORTS,
        distances=models.DISTANCES,
        sizes=models.NEED_SIZES,
        dues=models.NEED_DUE,
        filters={"q": search, "category": category, "within": within, "size": size,
                 "due": due, "sort": sort},
        filtered=bool(search or category or within or size or due),
        using_here=here is not None,
        have_origin=origin is not None,
        home_address=models.user_address(user),
    )


@app.route("/needs/new", methods=["GET", "POST"])
@login_required
def new_need():
    user = g.user
    if user.get("role") != "community":
        flash("Need posts are written by the organizations that receive food.", "error")
        return redirect(url_for("needs"))
    if not can_act(user):
        _not_verified_yet()
        return redirect(url_for("needs"))

    if request.method == "POST":
        form = {key: request.form.get(key, "").strip() for key in NEED_TEXT_FIELDS}
        errors = []
        if not form["title"]:
            errors.append("Please say what you need, in a few words.")
        if form["category"] not in models.CATEGORIES:
            errors.append("Please choose what kind of food you need.")
        if not (form["people"].isdigit() and 0 < int(form["people"]) <= 5000):
            errors.append("Please enter how many people it is for, as a number.")
        if _parse_date(form["expires_on"]) is None or not CLOCK_RE.match(form["closes_at"]):
            errors.append("Please choose a deadline: the day and the time.")
        else:
            deadline = models.deadline_of(form)
            if deadline <= models.local_now():
                errors.append("The deadline has already passed. Choose a later time.")
            elif deadline > models.local_now() + timedelta(days=30):
                errors.append("Please keep the deadline within 30 days.")

        if errors:
            for message in errors:
                flash(message, "error")
        else:
            need = models.create_need(user, form["title"], form["category"], form["people"],
                                      form["expires_on"], form["closes_at"],
                                      description=form["description"])
            flash("Posted. Providers nearby can offer food until the deadline.", "success")
            return redirect(url_for("need_detail", need_id=need["id"]))
    else:
        form = {"people": str(user.get("people_served") or ""),
                "expires_on": (models.today() + timedelta(days=1)).isoformat(),
                "closes_at": "17:00"}
    return render_template("need_form.html", form=form, today=models.today().isoformat())


@app.route("/needs/<need_id>")
@login_required
def need_detail(need_id):
    need = models.get_need(need_id)
    if need is None:
        abort(404)
    user = g.user
    is_mine = need["author_uid"] == user["uid"]
    if not is_mine and user.get("role") == "community" and not is_admin():
        # Organizations have no use for each other's need posts.
        abort(404)
    offers = models.offers_for_need(need_id)
    point = models.need_point(need)
    return render_template(
        "need_detail.html",
        need=need,
        state=models.need_state(need),
        org=models.get_by_uid(need["author_uid"]) or {},
        is_mine=is_mine,
        offers=offers if (is_mine or is_admin()) else [],
        my_offers=[o for o in offers if o.get("owner_uid") == user["uid"]],
        km=geocode.distance_km(current_point() or models.user_point(user), point),
    )


@app.route("/needs/<need_id>/close", methods=["POST"])
@login_required
def close_need(need_id):
    need = models.get_need(need_id)
    if need is None or (need["author_uid"] != g.user["uid"] and not is_admin()):
        abort(404)
    if models.need_state(need) == "open":
        models.close_need(need, g.user["uid"], request.form.get("reason", ""))
        flash("Post closed. Providers no longer see it.", "success")
    target = request.form.get("next", "")
    return redirect(target if _local_path(target) else url_for("need_detail", need_id=need_id))


@app.route("/requests")
@login_required
def requests_page():
    user = g.user
    received = models.requests_received(user["uid"])
    sent = models.requests_sent(user["uid"])

    meals = {}

    def meal_of(record):
        if record["meal_id"] not in meals:
            meals[record["meal_id"]] = models.get_meal(record["meal_id"])
        return meals[record["meal_id"]] or {}

    # A matched request shows where to go and the QR the provider scans, so
    # each one carries the pickup point of the listing it belongs to.
    for record in sent:
        record["meal"] = meal_of(record)
        if record.get("status") in ("accepted",) + models.DONE_REQUEST:
            record["pickup"] = _pickup_place(record["meal"] or None)
        if models.ensure_pickup_token(record):
            record["qr"] = pickup_qr_svg(record["pickup_token"])
            record["pass_url"] = external_url("pickup_pass", token=record["pickup_token"])
    for record in received:
        record["meal"] = meal_of(record)
        models.ensure_pickup_token(record)

    def pick(records, *wanted):
        return [r for r in records if r.get("status") in wanted]

    closed = ("declined", "cancelled", "problem") + models.DONE_REQUEST
    return render_template(
        "requests.html",
        user=user,
        waiting=pick(received, "pending"),
        offers_sent=pick(received, "offered"),
        to_hand_over=pick(received, "accepted"),
        handed_over=pick(received, "collected"),
        offers=pick(sent, "offered"),
        passes=pick(sent, "accepted"),
        to_confirm=pick(sent, "collected"),
        asked=pick(sent, "pending"),
        recent=sorted(pick(received, *closed) + pick(sent, *closed),
                      key=lambda r: r.get("responded_at") or r.get("created_at", ""),
                      reverse=True)[:8],
    )


@app.route("/donations/<request_id>")
@login_required
def donation(request_id):
    """One agreed pickup, the same page for both sides: where the other party
    is and how far, what was agreed, who is collecting, and what happens next.
    """
    record = models.get_request(request_id)
    uid = g.user["uid"]
    if record is None or (uid not in (record.get("owner_uid"), record.get("sender_uid")) and not is_admin()):
        abort(404)
    if record.get("status") in ("pending", "offered"):
        # Nothing is agreed yet; that happens on the listing.
        return redirect(url_for("meal_detail", meal_id=record["meal_id"]))

    meal = models.get_meal(record["meal_id"]) or {}
    provider = models.get_by_uid(record.get("owner_uid", "")) or {}
    org = models.get_by_uid(record.get("sender_uid", "")) or {}
    pickup_point = models.meal_point(meal) or geocode.locate(meal.get("location", ""))
    org_point = models.user_point(org) if org else None
    trip = geocode.route(org_point, pickup_point) if org_point and pickup_point else None

    pass_info = None
    if models.ensure_pickup_token(record):
        pass_info = {"qr": pickup_qr_svg(record["pickup_token"]),
                     "url": external_url("pickup_pass", token=record["pickup_token"])}

    places = {}
    if pickup_point:
        places["pickup"] = {"lat": pickup_point[0], "lng": pickup_point[1],
                            "label": f"Pickup: {meal.get('author_name') or record.get('owner_name', '')}"}
    if org_point:
        places["org"] = {"lat": org_point[0], "lng": org_point[1], "label": record.get("organisation", "")}

    return render_template(
        "donation.html",
        record=record,
        meal=meal,
        provider=provider,
        org=org,
        is_provider=uid == record.get("owner_uid"),
        places=places,
        trip=trip,
        km=trip["km"] if trip else geocode.distance_km(org_point, pickup_point),
        pass_info=pass_info,
        directions=directions_url(pickup_point, origin=org_point, mode="transit") if pickup_point else "",
    )


def _own_request(request_id, side):
    """The request if the current user is on the given side of it
    ('owner', 'sender', or 'either'), else None."""
    record = models.get_request(request_id)
    if record is None:
        return None
    uid = g.user["uid"]
    allowed = {
        "owner": record.get("owner_uid") == uid,
        "sender": record.get("sender_uid") == uid,
        "either": uid in (record.get("owner_uid"), record.get("sender_uid")),
    }[side]
    return record if allowed else None


@app.route("/requests/<request_id>/<any(accepted, declined):status>", methods=["POST"])
@login_required
def answer_request(request_id, status):
    """Answer a request (the provider) or an offer (the organization)."""
    record = _own_request(request_id, "either")
    uid = g.user["uid"]
    answerable = record is not None and (
        (record.get("status") == "pending" and record.get("owner_uid") == uid)
        or (record.get("status") == "offered" and record.get("sender_uid") == uid))
    if not answerable:
        # Same answer either way, so this cannot be used to probe for ids.
        flash("That request could not be found.", "error")
        return _back()
    if status == "accepted" and not can_act(g.user):
        _not_verified_yet()
        return _back()

    if models.answer_request(request_id, status) is None:
        flash("This listing has already gone to another organization or been withdrawn.", "error")
    elif status == "accepted" and record.get("status") == "offered":
        flash("Accepted. Your pickup pass is ready.", "success")
        return redirect(url_for("donation", request_id=request_id))
    elif status == "accepted":
        flash(f"Confirmed with {record['organisation']}. When they arrive, scan their "
              "pickup pass or enter its code.", "success")
        return redirect(url_for("donation", request_id=request_id))
    else:
        flash("Declined.", "success")
    return _back()


@app.route("/requests/<request_id>/cancel", methods=["POST"])
@login_required
def cancel_request(request_id):
    """Withdraw a request or offer, or call off a confirmed pickup."""
    record = _own_request(request_id, "either")
    if record is None:
        flash("That request could not be found.", "error")
        return _back()
    was = record.get("status")
    if models.cancel_request(record, g.user["uid"], request.form.get("reason", "")) is None:
        flash("That can no longer be cancelled.", "error")
    elif was == "accepted":
        flash("Pickup called off. The listing is open to other organizations again.", "success")
    else:
        flash("Withdrawn.", "success")
    return _back()


@app.route("/requests/<request_id>/pickup-details", methods=["POST"])
@login_required
def pickup_details(request_id):
    """The organization says who is collecting and when."""
    record = _own_request(request_id, "sender")
    eta = request.form.get("pickup_eta", "").strip()
    phone = request.form.get("collector_phone", "").strip()
    if record is None:
        flash("That request could not be found.", "error")
    elif eta and not CLOCK_RE.match(eta):
        flash("Please enter the arrival time as HH:MM.", "error")
    elif phone and not us_phone(phone):
        flash(PHONE_ERROR, "error")
    elif models.set_pickup_details(
            record,
            collector_name=request.form.get("collector_name", ""),
            collector_phone=us_phone(phone),
            pickup_eta=eta,
            pickup_note=request.form.get("pickup_note", "")) is None:
        flash("Pickup details can only be changed before the food is collected.", "error")
    else:
        flash("Saved. The provider can see who's coming.", "success")
    return _back()


@app.route("/requests/<request_id>/handover-note", methods=["POST"])
@login_required
def handover_note(request_id):
    """The provider leaves instructions for whoever collects."""
    record = _own_request(request_id, "owner")
    if record is None or models.set_handover_note(record, request.form.get("note", "")) is None:
        flash("That pickup could not be found.", "error")
    else:
        flash("Note saved. It shows on their pickup pass.", "success")
    return _back()


@app.route("/requests/<request_id>/received", methods=["POST"])
@login_required
def confirm_received(request_id):
    """The receiving organization confirms what arrived."""
    record = models.get_request(request_id)
    if record is None or models.recipient_side(record)[0] != g.user["uid"]:
        flash("That donation could not be found.", "error")
        return _back()
    ok = request.form.get("condition", "good") == "good"
    note = request.form.get("note", "").strip()
    if not ok and not note:
        flash("Please say what went wrong, so the provider and the admins know.", "error")
    elif models.confirm_receipt(record, ok=ok, note=note) is None:
        flash("That donation is not waiting for confirmation.", "error")
    elif ok:
        flash("Thanks. The donation is complete.", "success")
    else:
        flash("Problem reported. This pickup is closed, the admins can see your note, and the "
              "listing is open to other organizations again.", "success")
    return _back()


@app.route("/pickup/<token>", methods=["GET", "POST"])
@login_required
def pickup(token):
    """Where a scanned pass leads: the provider checks it and confirms the
    handover. The QR itself is only proof of the pass — nothing changes until
    the provider, logged in, presses confirm."""
    record = models.request_by_token(token)
    if record is None:
        flash("That pickup code is not valid.", "error")
        return redirect(url_for("scan"))

    # Only the person sharing the food can confirm the handover, so a scanned
    # code is useless to anyone else.
    if record.get("owner_uid") != g.user["uid"]:
        flash("This pass is for another provider's pickup.", "error")
        return redirect(url_for("scan"))

    via = request.values.get("via", "qr")
    if request.method == "POST":
        if models.complete_pickup(record["id"], via=via, by_uid=g.user["uid"]) is None:
            flash("That pickup is not waiting to be collected.", "error")
            return redirect(url_for("scan"))
        # Stay on the pass: it now shows the handover as pending until the
        # organization confirms receipt.
        return redirect(url_for("pickup", token=token))

    return render_template("pickup.html", req=record, via=via,
                           meal=models.get_meal(record["meal_id"]) or {})


@app.route("/requests/<request_id>/collected", methods=["POST"])
@login_required
def mark_collected(request_id):
    """Last resort for when neither the QR nor the code can be checked.
    Recorded as unverified, so it stands out in the history."""
    record = _own_request(request_id, "owner")
    if record is None:
        flash("That request could not be found.", "error")
    elif models.complete_pickup(request_id, via="manual", by_uid=g.user["uid"]) is None:
        flash("That request is not waiting for a pickup.", "error")
    else:
        flash("Handover recorded without a code.", "success")
    return _back()


@app.route("/scan")
@login_required
def scan():
    """The provider's handover desk: scan a pass, or type its code."""
    expected = [r for r in models.requests_received(g.user["uid"]) if r.get("status") == "accepted"]
    for record in expected:
        record["meal"] = models.get_meal(record["meal_id"]) or {}
    expected.sort(key=lambda r: (r["meal"].get("pickup_date", "9"), r["meal"].get("pickup_time", "")))
    # Handed over, but the organization has not confirmed receipt yet.
    unconfirmed = sorted(
        (r for r in models.requests_received(g.user["uid"]) if r.get("status") == "collected"),
        key=lambda r: r.get("collected_at", ""), reverse=True)
    return render_template("scan.html", expected=expected, unconfirmed=unconfirmed)


@app.route("/scan/code", methods=["POST"])
@login_required
def scan_code():
    record = models.request_by_code(g.user["uid"], request.form.get("code", ""))
    if record is None:
        flash("None of your waiting pickups has that code. Check the digits "
              "on their pass.", "error")
        return redirect(url_for("scan"))
    return redirect(url_for("pickup", token=record["pickup_token"], via="code"))


@app.route("/pass/<token>")
def pickup_pass(token):
    """The pickup pass on its own page, openable without an account.

    An organization shares this link with whoever collects — a volunteer or a
    driver — the way a delivery app hands a pickup code to the courier.
    Holding it is what lets them collect, so it is only ever shown to the
    organization and whoever they send it to.
    """
    record = models.request_by_token(token)
    if record is None:
        abort(404)
    meal = models.get_meal(record["meal_id"]) or {}
    provider = models.get_by_uid(record.get("owner_uid", "")) or {}
    place = _pickup_place(meal) if meal else None
    return render_template(
        "pass.html",
        req=record,
        meal=meal,
        provider=provider,
        place=place,
        qr=pickup_qr_svg(token) if record.get("status") == "accepted" else "",
    )


@app.route("/pass/<token>/status")
def pickup_pass_status(token):
    """Polled by an open pass so it turns green the moment it is scanned."""
    record = models.request_by_token(token)
    if record is None:
        abort(404)
    return jsonify({"status": record.get("status")})


@app.route("/history")
@login_required
def history():
    rows = models.donation_history(g.user)
    totals = {
        "donations": len(rows),
        "servings": sum(row["servings"] for row in rows),
        "kg": round(sum(row["kg"] for row in rows), 1),
        "partners": len({row["other_uid"] for row in rows}),
    }
    return render_template("history.html", rows=rows, totals=totals)


@app.route("/history.csv")
@login_required
def history_csv():
    """The same history as a spreadsheet, for an organization's own records."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Date", "Food", "Direction", "Organization", "Servings",
                     "Estimated kg", "Status", "Verified by", "Receipt note"])
    for row in models.donation_history(g.user):
        writer.writerow([
            local_time(row["when"]), row["title"], "Given" if row["gave"] else "Received",
            row["other_name"], row["servings"], row["kg"],
            models.REQUEST_STATUSES.get(row["status"], row["status"]),
            models.VERIFIED_VIA.get(row["verified_via"], ""), row["receipt_note"],
        ])
    return Response(
        # A byte-order mark so Excel opens Korean text as UTF-8.
        "﻿" + buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=mealbridge-history.csv"},
    )


# --------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------

@app.route("/profile")
@login_required
def my_profile():
    return redirect(url_for("profile", uid=g.user["uid"]))


@app.route("/profile/edit", methods=["GET", "POST"])
@login_required
def edit_profile():
    user = g.user
    form = dict(user)
    if request.method == "POST":
        values, errors = _read_org_form(user["role"])
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        form.update(values, name=name, phone=phone)
        if not name:
            errors.append("Please enter a contact person's name.")
        if not phone:
            errors.append("Please enter a contact number.")
        elif not us_phone(phone):
            errors.append(PHONE_ERROR)
        else:
            phone = us_phone(phone)
        if errors:
            for message in errors:
                flash(message, "error")
        else:
            was_rejected = models.verification_of(user) == "rejected"
            models.update_profile(user, name=name, phone=phone, **values)
            flash("Profile saved." + (" It's back in the queue for verification."
                                      if was_rejected else ""), "success")
            return redirect(url_for("profile", uid=user["uid"]))
    return render_template("profile_edit.html", form=form, role=user["role"])


@app.route("/users/<uid>")
@login_required
def profile(uid):
    """A member's public page: who they are, what they need, what they have moved.

    Anyone logged in can read it — the point is that the other side of an
    exchange can see a track record before agreeing to one. Contact details
    are deliberately not here; those appear only on an accepted request.
    """
    person = models.get_by_uid(uid)
    if person is None:
        flash("That member could not be found.", "error")
        return redirect(url_for("dashboard"))
    if uid != g.user["uid"] and person.get("role") == g.user.get("role") and not is_admin():
        # Each side looks at the other side's track record, not at its own.
        abort(404)

    stats = models.impact_stats(person)
    live_posts = [
        post for post in models.meals_by_author(uid)
        if models.is_open(post)
    ]
    live_posts.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    open_needs = []
    if person.get("role") == "community":
        open_needs = [n for n in models.needs_by_author(uid) if n["state"] == "open"]

    return render_template(
        "profile.html",
        person=person,
        stats=stats,
        posts=live_posts[:6],
        open_needs=open_needs,
        is_me=uid == g.user["uid"],
        person_role=models.ROLES.get(person.get("role"), ""),
        person_verification=models.verification_of(person),
        kg_per_serving=models.KG_PER_SERVING,
    )


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------

ADMIN_TABS = {
    "approvals": "Organizations",
    "listings": "Listings",
    "needs": "Need posts",
    "donations": "Requests & donations",
}

DONATION_FILTERS = {
    "active": ("In progress", ("pending", "offered", "accepted")),
    "done": ("Completed", models.DONE_REQUEST),
    "cancelled": ("Cancelled & declined", ("cancelled", "declined")),
    "issues": ("Issues reported", ()),
}


@app.route("/admin")
@admin_required
def admin():
    tab = request.args.get("tab", "approvals")
    if tab not in ADMIN_TABS:
        tab = "approvals"

    users = models.all_users()
    for person in users:
        person["state"] = models.verification_of(person)
    meals = models.all_meals()
    for meal in meals:
        meal["state"] = models.listing_state(meal)
    records = models.all_requests()

    counts = {
        "pending_orgs": sum(1 for u in users if u["state"] == "pending"),
        "orgs": len(users),
        "open_listings": sum(1 for m in meals if m["state"] in models.OPEN_STATUSES),
        "confirmed": sum(1 for m in meals if m["state"] == "confirmed"),
        "active_requests": sum(1 for r in records if r.get("status") in models.ACTIVE_REQUEST),
        "done": sum(1 for r in records if r.get("status") in models.DONE_REQUEST),
        # A withdrawn listing counts once, not once more per request it took down.
        "cancelled": sum(1 for r in records if r.get("status") == "cancelled"
                         and not r.get("cancelled_with_listing"))
                     + sum(1 for m in meals if m["state"] == "cancelled"),
        "issues": sum(1 for r in records if r.get("receipt_ok") is False),
    }

    context = {"tab": tab, "tabs": ADMIN_TABS, "counts": counts}
    if tab == "approvals":
        show = request.args.get("show", "pending")
        if show not in models.VERIFICATION and show != "all":
            show = "pending"
        context.update(show=show, people=[u for u in users if show == "all" or u["state"] == show])
    elif tab == "listings":
        state = request.args.get("state", "open")
        chosen = {
            "open": models.OPEN_STATUSES,
            "confirmed": ("confirmed",),
            "done": ("picked_up", "completed"),
            "closed": ("cancelled", "expired"),
        }.get(state, models.OPEN_STATUSES)
        context.update(state=state, listings=[m for m in meals if m["state"] in chosen])
    elif tab == "needs":
        state = request.args.get("state", "open")
        if state not in models.NEED_STATES and state != "all":
            state = "open"
        context.update(state=state, needs=[n for n in models.all_needs()
                                           if state == "all" or n["state"] == state])
    else:
        show = request.args.get("show", "active")
        if show not in DONATION_FILTERS:
            show = "active"
        if show == "issues":
            chosen = [r for r in records if r.get("receipt_ok") is False]
        else:
            chosen = [r for r in records if r.get("status") in DONATION_FILTERS[show][1]]
        context.update(show=show, filters=DONATION_FILTERS, records=chosen)
    return render_template("admin.html", **context)


@app.route("/admin/users/<uid>/verification", methods=["POST"])
@admin_required
def set_verification(uid):
    person = models.get_by_uid(uid)
    state = request.form.get("state", "")
    reason = request.form.get("reason", "").strip()
    if person is None:
        flash("That organization could not be found.", "error")
    elif state == "rejected" and not reason:
        flash("Please give a reason, so the organization knows what to fix.", "error")
    elif not models.set_verification(uid, state, g.user["uid"], reason):
        flash("That is not a verification state.", "error")
    else:
        flash(f"{models.display_name(person)}: {models.VERIFICATION[state].lower()}.", "success")
    return _back("admin", tab="approvals")


@app.route("/admin/meals/<meal_id>/cancel", methods=["POST"])
@admin_required
def admin_cancel_meal(meal_id):
    meal = models.get_meal(meal_id)
    reason = request.form.get("reason", "").strip() or "Removed by an admin."
    if meal is None or not models.cancel_meal(meal, g.user["uid"], reason):
        flash("That listing can't be withdrawn.", "error")
    else:
        flash(f"Withdrew “{meal['title']}”.", "success")
    return _back("admin", tab="listings")


def _report_fingerprint(report):
    numbers = {key: report[key] for key in ("month", "is_current", "monthly", "previous", "cumulative")}
    return hashlib.sha1(json.dumps(numbers, sort_keys=True).encode("utf-8")).hexdigest()


@app.route("/admin/analytics")
@admin_required
def analytics():
    period = request.args.get("period", "week")
    data = models.analytics(period)
    report = models.impact_report(request.args.get("month", ""))
    saved = models.saved_summary(report["month"], _report_fingerprint(report))
    summary = saved or dict(ai.template_summary(report), source="rules")
    return render_template(
        "analytics.html",
        periods=models.PERIODS,
        report=report,
        summary=summary,
        needs_ai=ai.enabled() and summary.get("source") != "ai",
        **data,
    )


@app.route("/admin/impact-summary")
@admin_required
def impact_summary():
    """The AI impact summary for a month, written once per set of numbers.
    Fetched by the analytics page after it loads."""
    report = models.impact_report(request.args.get("month", ""))
    fingerprint = _report_fingerprint(report)
    summary = models.saved_summary(report["month"], fingerprint)
    if summary is None or summary.get("source") != "ai":
        if ai.allow(g.user["uid"]):
            summary = ai.impact_summary(report)
            if summary["source"] == "ai":
                models.save_summary(report["month"], fingerprint, summary)
        else:
            summary = dict(ai.template_summary(report), source="rules")
    return render_template("_impact_summary.html", summary=summary, report=report)


# --------------------------------------------------------------------------

@app.errorhandler(413)
def upload_too_large(error):
    flash("That photo is too large. Please use one under 4 MB.", "error")
    return redirect(url_for("new_meal")), 302


@app.errorhandler(404)
def not_found(error):
    return render_template("not_found.html"), 404


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# QA logins. TEMPORARY, for testing only: /testing lists the demo accounts
# (admin, provider, organization first) and one click logs you in, no
# password. It is a separate page; the normal login page doesn't link to it.
# Anyone who knows the address can use it, admin included.
# On while QA_LOGIN_KEY is set on the server (its value doesn't matter);
# remove that variable and redeploy to turn it off. Only @mealbridge.demo
# accounts can be entered this way.
# To remove for good: delete this section, templates/qa_login.html, the
# .qa-* CSS block, and the variable.
# --------------------------------------------------------------------------

QA_ON = bool(os.environ.get("QA_LOGIN_KEY"))
QA_DOMAIN = "@mealbridge.demo"
QA_FIRST = ["admin@mealbridge.demo", "provider@mealbridge.demo", "recipient@mealbridge.demo"]


def _qa_allowed():
    return QA_ON


def _qa_accounts():
    """The demo accounts, the three main ones first, as (main, others)."""
    accounts = [u for u in models.all_users() if u.get("email", "").lower().endswith(QA_DOMAIN)]
    for user in accounts:
        user["admin"] = bool(user.get("is_admin")) or user["email"].lower() in ADMIN_EMAILS
        user["qa_label"] = ("Admin" if user["email"].startswith("admin@")
                            else "Food provider" if user.get("role") == "donor" else "Organization")
    accounts.sort(key=lambda u: (QA_FIRST.index(u["email"]) if u["email"] in QA_FIRST else 9,
                                 u.get("role") != "donor", models.display_name(u)))
    return ([u for u in accounts if u["email"] in QA_FIRST],
            [u for u in accounts if u["email"] not in QA_FIRST])


@app.route("/testing")
def qa_logins():
    if not _qa_allowed():
        abort(404)
    main, others = _qa_accounts()
    return render_template("qa_login.html", main=main, others=others)


@app.route("/testing/login", methods=["POST"])
def qa_login():
    if not _qa_allowed():
        abort(404)
    user = models.find_by_email(request.form.get("email", ""))
    if user is None or not user["email"].lower().endswith(QA_DOMAIN):
        abort(404)
    session.clear()
    session["uid"] = user["uid"]
    flash(f"Logged in as {models.display_name(user)} for testing.", "success")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    # macOS uses port 5000 for AirPlay Receiver, so default to another port.
    app.run(debug=True, port=int(os.environ.get("PORT", 8080)))
