"""Fill the real database with demo accounts and demo activity.

Three accounts to log in with, all verified and with full profiles, in Lower
Manhattan: admin@mealbridge.demo, provider@mealbridge.demo (Mulberry Street
Kitchen) and recipient@mealbridge.demo (Chinatown Children's Center). Around
them: two more providers and four more organizations, five donation listings
(two with photos), five need posts (one from each organization), five
requests in different stages, and one offer to the demo recipient.

Run it from the project folder with the Firebase key in reach, either through
FIREBASE_CREDENTIALS_PATH or as serviceAccount.json in the project root:

    FIREBASE_CREDENTIALS_PATH=~/path/to/key.json .venv/bin/python scripts/create_demo_data.py

New login accounts get a random password, printed once at the end. Anything
that already exists is left as it is. Lost the passwords? Add --new-passwords
to give the three login accounts fresh ones, printed the same way:

    FIREBASE_CREDENTIALS_PATH=~/path/to/key.json .venv/bin/python scripts/create_demo_data.py --new-passwords

Listings are for pickup tomorrow and
the day after, and leave the feed once those days pass; running the script
again then posts fresh ones.
"""
import io
import os
import secrets
import sys
from datetime import timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from dotenv import load_dotenv  # noqa: E402
from PIL import Image  # noqa: E402

load_dotenv()

import matching  # noqa: E402
import models  # noqa: E402

PHOTOS = os.path.join(HERE, "demo_photos")

# The accounts people log in with. Admin rights come from ADMIN_EMAILS on
# Vercel, which names the first address. Everything is in Lower Manhattan, a
# few minutes apart, so distances and matching look like the real thing;
# phone numbers use 555-01xx, which is set aside for fiction.
LOGINS = [
    ("MealBridge Admin", "admin@mealbridge.demo", "donor", "(212) 555-0100", {
        "organization": "MealBridge Team", "org_type": "other",
        "location": "1 Centre St, New York, NY 10007", "operating_hours": "Weekdays 09:00-18:00",
        "availability": "occasional"}),
    ("Demo Provider", "provider@mealbridge.demo", "donor", "(212) 555-0101", {
        "organization": "Mulberry Street Kitchen", "org_type": "catering",
        "location": "245 Mulberry St, New York, NY 10012", "operating_hours": "Daily 08:00-21:00",
        "availability": "daily"}),
    ("Demo Recipient", "recipient@mealbridge.demo", "community", "(212) 555-0102", {
        "organization": "Chinatown Children's Center", "org_type": "children_center",
        "address": "60 Elizabeth St, New York, NY 10013", "pickup_time": "Weekdays 15:00-19:00",
        "target_group": "children", "people_served": 35, "capacity": 40, "cold_storage": True,
        "food_needs": ["cooked", "bakery", "produce"], "food_needs_other": "",
        "avoid_allergens": ["peanuts"], "diets": [], "no_diets": True,
        "dietary_notes": "Mild spice only"}),
]

# The rest of the neighbourhood. Nobody logs in as these.
OTHERS = [
    ("Maria Lopez", "prince-bakery@mealbridge.demo", "donor", "(212) 555-0111", {
        "organization": "Prince Street Bakery", "org_type": "bakery",
        "location": "120 Prince St, New York, NY 10012", "operating_hours": "Daily 07:00-20:00",
        "availability": "daily"}),
    ("James Carter", "canal-deli@mealbridge.demo", "donor", "(212) 555-0112", {
        "organization": "Canal Street Deli", "org_type": "restaurant",
        "location": "250 Canal St, New York, NY 10013", "operating_hours": "Mon-Sat 09:00-19:00",
        "availability": "weekly"}),
    ("Linda Chen", "les-seniors@mealbridge.demo", "community", "(212) 555-0121", {
        "organization": "Lower East Side Senior Center", "org_type": "nursing_care",
        "address": "80 Rivington St, New York, NY 10002", "pickup_time": "Daily 10:00-16:00",
        "target_group": "seniors", "people_served": 60, "capacity": 40, "cold_storage": True,
        "food_needs": ["cooked", "produce"], "food_needs_other": "", "avoid_allergens": [],
        "diets": ["soft"], "no_diets": False, "dietary_notes": "Low salt for residents"}),
    ("Robert Hayes", "bowery-shelter@mealbridge.demo", "community", "(212) 555-0122", {
        "organization": "Bowery Night Shelter", "org_type": "shelter",
        "address": "227 Bowery, New York, NY 10002", "pickup_time": "Every day 18:00-22:00",
        "target_group": "homeless", "people_served": 25, "capacity": 50, "cold_storage": False,
        "food_needs": ["cooked", "bakery", "packaged"], "food_needs_other": "", "avoid_allergens": [],
        "diets": [], "no_diets": True, "dietary_notes": ""}),
    ("Aisha Rahman", "two-bridges@mealbridge.demo", "community", "(212) 555-0123", {
        "organization": "Two Bridges Family Kitchen", "org_type": "community_org",
        "address": "50 Market St, New York, NY 10002", "pickup_time": "Weekends 11:00-15:00",
        "target_group": "families", "people_served": 50, "capacity": 60, "cold_storage": True,
        "food_needs": ["cooked", "produce", "other"], "food_needs_other": "Baby formula",
        "avoid_allergens": [], "diets": ["halal"], "no_diets": False,
        "dietary_notes": "Halal only, please"}),
    ("Kevin Park", "tribeca-youth@mealbridge.demo", "community", "(212) 555-0124", {
        "organization": "Tribeca Youth Center", "org_type": "children_center",
        "address": "150 Chambers St, New York, NY 10007", "pickup_time": "Weekdays 15:00-19:00",
        "target_group": "children", "people_served": 30, "capacity": 30, "cold_storage": False,
        "food_needs": ["bakery", "produce", "packaged"], "food_needs_other": "",
        "avoid_allergens": ["tree_nuts"], "diets": [], "no_diets": True, "dietary_notes": ""}),
]

# (provider email, photo or None, days from today, listing fields). Without a
# photo a listing shows the app's shared "no photo" picture.
LISTINGS = [
    ("provider@mealbridge.demo", None, 1, {
        "title": "Chicken teriyaki rice bowls", "category": "cooked", "servings": "30",
        "quantity_note": "30 bowls", "pickup_time": "18:00", "pickup_until": "20:00",
        "closes_at": "17:00", "storage": "refrigerated", "packaging": "individual",
        "allergens": ["soy", "wheat", "sesame"],
        "description": "Left over from a company lunch order. Packed at noon, kept chilled."}),
    ("provider@mealbridge.demo", "fruit.jpg", 1, {
        "title": "Fresh fruit platters", "category": "produce", "servings": "20",
        "quantity_note": "4 large platters", "pickup_time": "16:00", "pickup_until": "18:00",
        "storage": "refrigerated", "packaging": "bulk", "allergens": [],
        "diets": ["vegetarian", "vegan", "soft"],
        "description": "Cut fruit from an afternoon event that ended early."}),
    ("prince-bakery@mealbridge.demo", "bread.jpg", 1, {
        "title": "Assorted bread & pastries", "category": "bakery", "servings": "40",
        "quantity_note": "2 crates", "pickup_time": "19:00", "pickup_until": "20:00",
        "storage": "room", "packaging": "individual", "allergens": ["wheat", "milk", "eggs"],
        "diets": ["vegetarian"], "description": "Croissants, rolls and pastries from the day's counter."}),
    ("canal-deli@mealbridge.demo", None, 1, {
        "title": "Turkey and veggie sandwiches", "category": "cooked", "servings": "24",
        "quantity_note": "24 sandwiches", "pickup_time": "17:30", "pickup_until": "19:00",
        "storage": "refrigerated", "packaging": "individual", "allergens": ["wheat", "eggs", "milk"],
        "description": "Made this afternoon for a cancelled catering order."}),
    ("canal-deli@mealbridge.demo", None, 2, {
        "title": "Vegetable soup and rice", "category": "cooked", "servings": "20",
        "quantity_note": "2 pots, about 8 liters", "pickup_time": "17:00", "pickup_until": "19:00",
        "storage": "hot", "packaging": "bulk", "allergens": [],
        "diets": ["vegetarian", "vegan", "soft"],
        "description": "Bring your own containers. Mild, not spicy."}),
]

# (organization email, days from today, deadline time, post fields)
NEEDS = [
    ("recipient@mealbridge.demo", 2, "17:00", {
        "title": "Dinner for 35 children on Friday", "category": "cooked", "people": "35",
        "description": "Our cook is off sick this week. We can collect from 15:00."}),
    ("les-seniors@mealbridge.demo", 1, "11:00", {
        "title": "Soft side dishes for our residents", "category": "cooked", "people": "40",
        "description": "Low salt and easy to chew, please. We have a fridge."}),
    ("bowery-shelter@mealbridge.demo", 1, "20:00", {
        "title": "Bread for tomorrow's breakfast", "category": "bakery", "people": "25",
        "description": "Any bread or rolls. A volunteer can pick up tonight."}),
    ("two-bridges@mealbridge.demo", 3, "12:00", {
        "title": "Halal meals for weekend families", "category": "cooked", "people": "50",
        "description": "We cook for about 50 families on Saturdays. Halal only."}),
    ("tribeca-youth@mealbridge.demo", 2, "15:00", {
        "title": "Snacks for after-school club", "category": "packaged", "people": "30",
        "description": "Sealed snacks or drinks are best. No nuts, please."}),
]

# (organization email, listing title, message, people, pickup ETA, stage)
REQUESTS = [
    ("recipient@mealbridge.demo", "Chicken teriyaki rice bowls",
     "Dinner for our kids tomorrow, 35 of them. We can come right at 18:00.", "35", "18:00", "pending"),
    ("les-seniors@mealbridge.demo", "Fresh fruit platters",
     "Our residents would love fresh fruit with their afternoon tea.", "40", "16:30", "pending"),
    ("bowery-shelter@mealbridge.demo", "Turkey and veggie sandwiches",
     "Evening meal for our guests.", "25", "18:00", "accepted"),
    ("two-bridges@mealbridge.demo", "Vegetable soup and rice",
     "We'll bring our own pots for the family dinner.", "50", "17:30", "pending"),
    ("tribeca-youth@mealbridge.demo", "Assorted bread & pastries",
     "After-school snack for the students.", "30", "19:15", "pending"),
]


def account(name, email, role, phone, profile, new_password=False):
    """Return (user, password). The password is None if the account existed,
    unless new_password asks for a fresh one."""
    user = models.find_by_email(email)
    if user:
        # Earlier runs set these accounts up elsewhere (in Seoul at first), so
        # their details are brought up to date every time.
        models.update_profile(user, name=name, phone=phone, **profile)
        if not new_password:
            return user, None
        password = secrets.token_urlsafe(9)
        models.set_password(user["uid"], password)
        return user, password
    password = secrets.token_urlsafe(9)
    user = models.create_user(name, email, password, role, phone, **profile)
    models.set_verification(user["uid"], "approved", admin_uid="create_demo_data")
    return models.get_by_uid(user["uid"]), password


def photo(filename):
    """Store a demo photo the way the app stores uploads, and return its id,
    or '' for a listing without one."""
    if not filename:
        return ""
    image = Image.open(os.path.join(PHOTOS, filename)).convert("RGB")
    image.thumbnail((1600, 1600))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=82, optimize=True)
    return models.save_image(out.getvalue(), "image/jpeg")


def live_listing(user, title):
    """A listing of this title by this provider that is still up, if any."""
    for meal in models.meals_by_author(user["uid"]):
        if meal["title"] == title and models.listing_state(meal) not in ("expired", "cancelled", "completed"):
            return meal
    return None


def main():
    new_passwords = "--new-passwords" in sys.argv[1:]
    users, passwords = {}, []
    for spec in LOGINS:
        user, password = account(*spec, new_password=new_passwords)
        users[spec[1]] = user
        label = "Admin" if spec[1].startswith("admin@") else models.ROLES[spec[2]]
        passwords.append((label, spec[1], password))
    for spec in OTHERS:
        users[spec[1]] = account(*spec)[0]

    today = models.today()
    listings, posted = {}, 0
    for email, filename, days, fields in LISTINGS:
        author = users[email]
        meal = live_listing(author, fields["title"])
        if meal is None:
            day = (today + timedelta(days=days)).isoformat()
            fields = dict(fields)
            meal = models.create_meal(author, fields.pop("title"), models.user_address(author), day,
                                      pickup_date=day, image=photo(filename), **fields)
            posted += 1
        listings[meal["title"]] = meal

    asked = 0
    for email, title, message, people, eta, stage in REQUESTS:
        org, meal = users[email], listings[title]
        if models.request_for(meal["id"], org["uid"]):
            continue
        record = models.create_request(meal, org, message, people=people, pickup_eta=eta)
        asked += 1
        if stage == "accepted":
            models.answer_request(record["id"], "accepted")
            models.set_pickup_details(models.get_request(record["id"]), collector_name="Sam Rivera",
                                      collector_phone="(212) 555-0125", pickup_eta=eta,
                                      pickup_note="Blue van")

    needs = 0
    for email, days, clock, fields in NEEDS:
        org = users[email]
        if any(n["title"] == fields["title"] and n["state"] == "open"
               for n in models.needs_by_author(org["uid"])):
            continue
        day = (today + timedelta(days=days)).isoformat()
        models.create_need(org, fields["title"], fields["category"], fields["people"], day, clock,
                           description=fields["description"])
        needs += 1

    # An offer for the demo recipient to answer, with the reason it was matched.
    bread, recipient = listings["Assorted bread & pastries"], users["recipient@mealbridge.demo"]
    if not models.request_for(bread["id"], recipient["uid"]):
        reason = "; ".join(matching.fit(bread, recipient)["reasons"][:3])
        models.create_offer(bread, recipient, message="Fresh from today's counter.", reason=reason)

    print(f"{posted} listings and {needs} need posts posted, {asked} requests sent.")
    for label, email, password in passwords:
        if password:
            print(f"{label}: {email}  password: {password}")
        else:
            print(f"{label}: {email} already existed, password unchanged.")
    print("Log in at https://mealbridge2026.vercel.app/login")


if __name__ == "__main__":
    main()
