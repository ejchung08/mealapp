"""MealBridge — connecting meal donors with communities in need."""
import io
import os
import re
import uuid
from datetime import date, datetime, timezone
from functools import wraps

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from urllib.parse import quote_plus

import qrcode
import qrcode.image.svg
import requests
from werkzeug.utils import secure_filename

import geocode
import models

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# Optional. With a key the matched pickup point is shown on an embedded
# Google map; without one it falls back to an OpenStreetMap embed, and the
# "open in Google Maps" links work either way since they need no key.
GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
# Who may read the analytics page, as a comma-separated list of emails.
ADMIN_EMAILS = {
    email.strip().lower()
    for email in os.environ.get("ADMIN_EMAILS", "").split(",")
    if email.strip()
}

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

os.makedirs(UPLOAD_DIR, exist_ok=True)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "uid" not in session:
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
    user = session.get("user") or {}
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


@app.context_processor
def inject_admin():
    return {"is_admin": is_admin()}


# Donors see what community members are asking for, and vice versa.
OPPOSITE_ROLE = {"donor": "community", "community": "donor"}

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


def pickup_qr_svg(token):
    """An inline SVG QR code holding the pickup confirmation link.

    Drawn here rather than fetched from a QR service so the collection link
    never leaves the app.
    """
    link = url_for("pickup", token=token, _external=True)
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


@app.context_processor
def inject_user():
    user = session.get("user")
    waiting = models.pending_count(user["uid"]) if user else 0
    return {"current_user": user, "pending_requests": waiting}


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


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if "uid" in session:
        return redirect(url_for("dashboard"))

    form = {}
    if request.method == "POST":
        fields = ["name", "email", "role", "phone", "location", "address", "pickup_time"]
        form = {key: request.form.get(key, "").strip() for key in fields}
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        errors = []
        if not form["name"]:
            errors.append("Please enter your name.")
        if not form["phone"]:
            errors.append("Please enter a contact number.")
        if not EMAIL_RE.match(form["email"]):
            errors.append("Please enter a valid email address.")
        if form["role"] not in models.ROLES:
            errors.append("Please choose whether you are a donor or a community member.")
        else:
            # Only the selected role's extra fields are required.
            for field, label in models.ROLE_FIELDS[form["role"]].items():
                if not form[field]:
                    errors.append(f"Please enter your {label.lower()}.")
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
            role_fields = {
                field: form[field] for field in models.ROLE_FIELDS[form["role"]]
            }
            models.create_user(
                name=form["name"],
                email=form["email"],
                password=password,
                role=form["role"],
                phone=form["phone"],
                **role_fields,
            )
            flash("Account created. Please log in.", "success")
            return redirect(url_for("login"))

    return render_template("register.html", roles=models.ROLES, form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    if "uid" in session:
        return redirect(url_for("dashboard"))

    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        user = models.find_by_email(email) if email else None
        if not user or not models.verify_password(user, password):
            flash("Incorrect email or password.", "error")
        else:
            session["uid"] = user["uid"]
            session["user"] = {
                "uid": user["uid"],
                "name": user["name"],
                "email": user["email"],
                "role": user["role"],
                "role_label": models.ROLES.get(user["role"], user["role"]),
                "is_admin": bool(user.get("is_admin")),
            }
            flash(f"Welcome back, {user['name']}!", "success")
            next_page = request.args.get("next")
            if next_page and next_page.startswith("/"):
                return redirect(next_page)
            return redirect(url_for("dashboard"))

    return render_template("login.html", email=email)


@app.route("/dashboard")
@login_required
def dashboard():
    user = models.get_by_uid(session["uid"])
    if user is None:
        session.clear()
        flash("Your account could not be found. Please log in again.", "error")
        return redirect(url_for("login"))

    # Feed controls come from the query string so a filtered feed can be
    # bookmarked and shared. Unknown values fall back to "no filter".
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    bucket = request.args.get("servings", "")
    sort = request.args.get("sort", "new")
    if category not in models.CATEGORIES:
        category = ""
    if bucket not in models.SERVING_BUCKETS:
        bucket = ""
    if sort not in models.SORTS:
        sort = "new"

    meals = models.list_meals(
        author_role=OPPOSITE_ROLE.get(user["role"]),
        query=search,
        category=category,
        bucket=bucket,
        sort=sort,
    )

    # Recommendations only lead the default feed. Once the viewer searches or
    # picks a sort order, that ordering is theirs and nothing jumps the queue.
    here = current_point()
    recommended = []
    if not search and not category and not bucket and sort == "new":
        recommended, meals = models.pick_recommended(meals, user, here=here)
        if recommended:
            models.log_recommendations(user["uid"], recommended)

    return render_template(
        "dashboard.html",
        user=user,
        meals=meals,
        recommended=recommended,
        categories=models.CATEGORIES,
        buckets=models.SERVING_BUCKETS,
        sorts=models.SORTS,
        storage_options=models.STORAGE,
        packaging_options=models.PACKAGING,
        filters={"q": search, "category": category, "servings": bucket, "sort": sort},
        filtered=bool(search or category or bucket),
        using_here=here is not None,
        home_address=user.get("location") or user.get("address", ""),
    )


def _save_image(file_storage):
    """Save an uploaded image and return its stored filename, or '' if none.

    Raises ValueError if the file is not an allowed image type.
    """
    if file_storage is None or not file_storage.filename:
        return ""

    extension = os.path.splitext(secure_filename(file_storage.filename))[1].lower()
    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError(
            "Image must be a PNG, JPG, GIF, or WEBP file."
        )

    stored_name = f"{uuid.uuid4().hex}{extension}"
    file_storage.save(os.path.join(UPLOAD_DIR, stored_name))
    return stored_name


@app.route("/meals/new", methods=["GET", "POST"])
@login_required
def new_meal():
    user = models.get_by_uid(session["uid"])
    if user is None:
        session.clear()
        flash("Your account could not be found. Please log in again.", "error")
        return redirect(url_for("login"))

    is_request = user["role"] == "community"
    form = {}
    if request.method == "POST":
        fields = ["title", "location", "category", "servings", "pickup_date",
                  "pickup_time", "expires_on", "description", "storage",
                  "packaging"]
        form = {key: request.form.get(key, "").strip() for key in fields}
        # Ticked boxes arrive as repeated values; ignore anything unrecognised.
        form["allergens"] = [
            key for key in request.form.getlist("allergens")
            if key in models.ALLERGENS
        ]

        errors = []
        if is_request:
            # Only a donor describes how the food is stored and packed.
            form["storage"], form["packaging"], form["allergens"] = "", "", []
        else:
            if form["storage"] not in models.STORAGE:
                errors.append("Please say how the food is stored.")
            if form["packaging"] not in models.PACKAGING:
                errors.append("Please say how the food is packaged.")

        if not form["title"]:
            errors.append("Please give the meal a title.")
        if form["category"] not in models.CATEGORIES:
            errors.append("Please choose what kind of food this is.")
        if form["servings"] and not form["servings"].isdigit():
            errors.append("Please enter the number of people as a number.")
        if not form["location"]:
            errors.append(
                "Please enter your area."
                if is_request
                else "Please enter a pickup location."
            )

        today = datetime.now(timezone.utc).date()
        pickup_day = _parse_date(form["pickup_date"])
        if form["pickup_date"] and pickup_day is None:
            errors.append("Please enter a valid pickup date.")

        expiry_day = _parse_date(form["expires_on"])
        if expiry_day is None:
            errors.append("Please choose the date this post should come down.")
        elif expiry_day < today:
            errors.append("The expiry date cannot be in the past.")
        elif pickup_day and pickup_day > expiry_day:
            errors.append("The pickup date is after the post expires.")

        image = ""
        if not errors:
            try:
                image = _save_image(request.files.get("image"))
            except ValueError as exc:
                errors.append(str(exc))

        if errors:
            for message in errors:
                flash(message, "error")
        else:
            models.create_meal(author=user, image=image, **form)
            flash(
                "Your request has been posted."
                if is_request
                else "Your meal has been shared.",
                "success",
            )
            return redirect(url_for("dashboard"))

    # Pre-fill with the location the user registered: a donor's pickup point,
    # or a community member's own address.
    form.setdefault("location", user.get("location") or user.get("address", ""))
    return render_template(
        "meal_form.html",
        form=form,
        is_request=is_request,
        categories=models.CATEGORIES,
        storage_options=models.STORAGE,
        packaging_options=models.PACKAGING,
        allergen_options=models.ALLERGENS,
        today=datetime.now(timezone.utc).date().isoformat(),
    )


@app.route("/meals/<meal_id>")
@login_required
def meal_detail(meal_id):
    user = models.get_by_uid(session["uid"])
    meal = models.get_meal(meal_id)
    if user is None or meal is None:
        flash("That post could not be found.", "error")
        return redirect(url_for("dashboard"))

    # Only the other side of the exchange can ask: a community member asks a
    # donor for food, and a donor offers food to a community member.
    can_ask = (
        meal["author_uid"] != user["uid"]
        and meal["author_role"] == OPPOSITE_ROLE.get(user["role"])
        and not models.is_expired(meal)
    )
    my_request = models.request_for(meal_id, user["uid"])

    # Once a request is accepted the two sides are matched, so the asker gets
    # the poster's exact address, their contact details, and directions.
    match = None
    if my_request and my_request.get("status") == "accepted":
        match = _match_details(meal, current_point())

    return render_template(
        "meal_detail.html",
        meal=meal,
        is_mine=meal["author_uid"] == user["uid"],
        expired=models.is_expired(meal),
        can_ask=can_ask,
        my_request=my_request,
        match=match,
        distance_km=geocode.distance_km(current_point(), models.meal_point(meal)),
        categories=models.CATEGORIES,
        storage_options=models.STORAGE,
        packaging_options=models.PACKAGING,
        allergen_options=models.ALLERGENS,
        user=user,
    )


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
    user = models.get_by_uid(session["uid"])
    meal = models.get_meal(meal_id)
    if user is None or meal is None:
        flash("That post could not be found.", "error")
        return redirect(url_for("dashboard"))

    message = request.form.get("message", "").strip()
    people = request.form.get("people", "").strip()
    organisation = request.form.get("organisation", "").strip()

    errors = []
    if meal["author_uid"] == user["uid"]:
        errors.append("You cannot request your own post.")
    elif meal["author_role"] != OPPOSITE_ROLE.get(user["role"]):
        errors.append("Only the other side of the exchange can ask for this.")
    if models.is_expired(meal):
        errors.append("That post has expired.")
    if models.request_for(meal_id, user["uid"]):
        errors.append("You have already asked about this post.")
    if not message:
        errors.append("Please write a short message.")
    if people and not people.isdigit():
        errors.append("Please enter the number of people as a number.")

    if errors:
        for error in errors:
            flash(error, "error")
    else:
        models.create_request(
            meal, user, message, people=people, organisation=organisation,
            via_recommendation=models.was_recommended(user["uid"], meal_id),
        )
        flash("Your request has been sent.", "success")
    return redirect(url_for("meal_detail", meal_id=meal_id))


@app.route("/requests")
@login_required
def requests_page():
    user = models.get_by_uid(session["uid"])
    if user is None:
        session.clear()
        return redirect(url_for("login"))

    sent = models.requests_sent(user["uid"])
    # A matched request shows where to go and the QR the donor scans, so each
    # one carries the pickup point of the post it belongs to.
    for record in sent:
        if record.get("status") in ("accepted", "collected"):
            record["pickup"] = _pickup_place(record["meal_id"])
        token = models.ensure_pickup_token(record)
        if token:
            record["qr"] = pickup_qr_svg(token)

    return render_template(
        "requests.html",
        user=user,
        received=models.requests_received(user["uid"]),
        sent=sent,
        statuses=models.REQUEST_STATUSES,
        categories=models.CATEGORIES,
        storage_options=models.STORAGE,
        packaging_options=models.PACKAGING,
        allergen_options=models.ALLERGENS,
    )


def _pickup_place(meal_id):
    """Address, map and directions for the post a request was made against."""
    meal = models.get_meal(meal_id)
    if meal is None:
        return None
    point = models.meal_point(meal) or geocode.locate(meal.get("location", ""))
    return {
        "address": meal.get("location", ""),
        "map_url": map_embed_url(point, meal.get("location", "")) if point else "",
        "directions": directions_url(point, origin=current_point(), mode="transit") if point else "",
        "when": meal.get("pickup_date", ""),
        "at": meal.get("pickup_time", ""),
        # The whole post, so the request card can unfold its full details
        # without sending the reader to another page.
        "meal": meal,
    }


@app.route("/profile")
@login_required
def my_profile():
    return redirect(url_for("profile", uid=session["uid"]))


@app.route("/users/<uid>")
@login_required
def profile(uid):
    """A member's public page: who they are and what they have moved.

    Anyone logged in can read it — the point is that the other side of an
    exchange can see a track record before agreeing to one. Contact details
    are deliberately not here; those appear only on an accepted request.
    """
    person = models.get_by_uid(uid)
    if person is None:
        flash("That member could not be found.", "error")
        return redirect(url_for("dashboard"))

    stats = models.impact_stats(person)
    live_posts = [
        post for post in models.meals_by_author(uid)
        if not models.is_expired(post)
    ]
    live_posts.sort(key=lambda p: p.get("created_at", ""), reverse=True)

    return render_template(
        "profile.html",
        person=person,
        stats=stats,
        posts=live_posts[:6],
        is_me=uid == session["uid"],
        role_label=models.ROLES.get(person.get("role"), ""),
        kg_per_serving=models.KG_PER_SERVING,
        categories=models.CATEGORIES,
    )


@app.route("/admin/analytics")
@admin_required
def analytics():
    period = request.args.get("period", "week")
    data = models.analytics(period)
    return render_template("analytics.html", periods=models.PERIODS, **data)


@app.route("/pickup/<token>", methods=["GET", "POST"])
@login_required
def pickup(token):
    """Where the QR code leads: the donor confirms the food was handed over."""
    record = models.request_by_token(token)
    user = models.get_by_uid(session["uid"])
    if record is None or user is None:
        flash("That pickup code is not valid.", "error")
        return redirect(url_for("requests_page"))

    # Only the person who posted the food can confirm the handover, so a
    # scanned code is useless to anyone else.
    if record.get("owner_uid") != user["uid"]:
        flash("Only the person sharing this food can confirm the pickup.", "error")
        return redirect(url_for("requests_page"))

    if request.method == "POST":
        if models.complete_pickup(record["id"]) is None:
            flash("That request is not waiting for a pickup.", "error")
        else:
            flash(f"Pickup confirmed — {record['organisation']} has collected "
                  f"{record['meal_title']}.", "success")
        return redirect(url_for("requests_page"))

    return render_template("pickup.html", req=record,
                           already_done=record.get("status") == "collected")


@app.route("/requests/<request_id>/collected", methods=["POST"])
@login_required
def mark_collected(request_id):
    """Manual fallback for when scanning is not possible."""
    record = models.get_request(request_id)
    if record is None or record.get("owner_uid") != session["uid"]:
        flash("That request could not be found.", "error")
    elif models.complete_pickup(request_id) is None:
        flash("That request is not waiting for a pickup.", "error")
    else:
        flash("Pickup confirmed.", "success")
    return redirect(url_for("requests_page"))


@app.route("/requests/<request_id>/<status>", methods=["POST"])
@login_required
def answer_request(request_id, status):
    record = models.get_request(request_id)
    if record is None or record.get("owner_uid") != session["uid"]:
        # Same answer either way, so this cannot be used to probe for ids.
        flash("That request could not be found.", "error")
        return redirect(url_for("requests_page"))
    if models.answer_request(request_id, status) is None:
        flash("That is not something you can do to a request.", "error")
    else:
        flash(
            f"Request {'accepted' if status == 'accepted' else 'declined'}.",
            "success",
        )
    return redirect(url_for("requests_page"))


@app.errorhandler(413)
def upload_too_large(error):
    flash("That image is too large. Please upload a file under 5 MB.", "error")
    return redirect(url_for("new_meal")), 302


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


if __name__ == "__main__":
    # macOS uses port 5000 for AirPlay Receiver, so default to 5001.
    app.run(debug=True, port=int(os.environ.get("PORT", 8080)))
