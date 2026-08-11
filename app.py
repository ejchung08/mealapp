"""MealBridge — connecting meal donors with communities in need."""
import os
import re
import uuid
from datetime import date, datetime, timezone
from functools import wraps

from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

import models

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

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


# Donors see what community members are asking for, and vice versa.
OPPOSITE_ROLE = {"donor": "community", "community": "donor"}


@app.context_processor
def inject_user():
    return {"current_user": session.get("user")}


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
    recommended = []
    if not search and not category and not bucket and sort == "new":
        recommended, meals = models.pick_recommended(meals, user)

    return render_template(
        "dashboard.html",
        user=user,
        meals=meals,
        recommended=recommended,
        categories=models.CATEGORIES,
        buckets=models.SERVING_BUCKETS,
        sorts=models.SORTS,
        filters={"q": search, "category": category, "servings": bucket, "sort": sort},
        filtered=bool(search or category or bucket),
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
                  "pickup_time", "expires_on", "description"]
        form = {key: request.form.get(key, "").strip() for key in fields}

        errors = []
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
        today=datetime.now(timezone.utc).date().isoformat(),
    )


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
    app.run(debug=True, port=int(os.environ.get("PORT", 5001)))
