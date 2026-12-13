"""Matching surplus food with the organizations that can use it.

One scoring function, `fit`, judges a listing against an organization's needs
profile. It serves both directions: providers see which organizations suit a
listing (`rank_orgs`) and organizations see which listings suit them
(`pick_recommended`). The AI step in ai.py only re-reads the top of this
ranking and puts it into words; the hard rules — allergens, dietary
requirements the food clearly breaks, verification — are enforced here, in code, so no explanation can talk its way past them.

Reasons are worded to read the same from either side ("Pickup is today",
"1.2 km away"), because the same match is explained to both.
"""
import re

import geocode
import models

# Past this many days without food, an organization gets a nudge up the list
# so the same few do not collect everything.
FAIRNESS_DAYS = 14

# Past this, nobody is driving over to collect a donation: the pairing is
# left out rather than ranked low.
MAX_TRIP_KM = 50

_TIME = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|시)?"
_RANGE = re.compile(_TIME + r"\s*(?:-|–|—|~|to)\s*" + _TIME, re.IGNORECASE)


def _int(value):
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def _minutes(hour, minute, suffix):
    hour, minute = int(hour), int(minute or 0)
    suffix = (suffix or "").lower()
    if suffix == "pm" and hour < 12:
        hour += 12
    elif suffix == "am" and hour == 12:
        hour = 0
    return hour * 60 + minute


def usual_hours(text):
    """Time ranges in free-text pickup hours ("Weekdays 18:00–21:00",
    "6-9pm", "18시~21시"), as (start, end) minutes after midnight."""
    ranges = []
    for match in _RANGE.finditer(text or ""):
        h1, m1, s1, h2, m2, s2 = match.groups()
        # "6-9pm": a suffix written once at the end applies to both ends.
        if not s1 and s2 and s2.lower() in ("am", "pm") and int(h1) <= int(h2):
            s1 = s2
        if int(h1) > 24 or int(h2) > 24:
            continue
        start, end = _minutes(h1, m1, s1), _minutes(h2, m2, s2)
        if start < end:
            ranges.append((start, end))
    return ranges


def _usual_days(text):
    text = (text or "").lower()
    if "weekday" in text or "평일" in text or "mon-fri" in text or "mon–fri" in text:
        return "weekdays"
    if "weekend" in text or "주말" in text:
        return "weekends"
    return ""


def _window(meal):
    """A listing's pickup window as (start, end) minutes, or None."""
    start = _clock(meal.get("pickup_time"))
    if start is None:
        return None
    end = _clock(meal.get("pickup_until"))
    return (start, end if end and end > start else start + 60)


def _clock(value):
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", (value or "").strip())
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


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


def _names(keys, table):
    return ", ".join(table[key].lower() for key in keys if key in table)


# Words in a listing that show it breaks a dietary requirement. Only clear
# cases: food that is merely not marked vegetarian is a warning, not a block.
_PORK = (r"pork|bacon|ham|sausages?|pepperoni|salami|prosciutto|chorizo|lard|spam|jeyuk|"
         r"돼지|삼겹|제육|햄|베이컨|소시지")
_MEAT = (_PORK + r"|beef|steak|brisket|bulgogi|galbi|veal|chicken|turkey|duck|lamb|mutton|"
         r"meat|meatballs?|burgers?|hot ?dogs?|소고기|쇠고기|불고기|갈비|닭|고기")
_SEAFOOD = r"fish|salmon|tuna|cod|anchov\w*|shrimp|prawns?|crab|clams?|oysters?|squid|생선|새우|멸치|참치|연어|오징어"
_ANIMAL = r"cheese|butter|cream|milk|yogh?urt|eggs?|honey|mayo\w*|치즈|버터|우유|계란|달걀|꿀"
_ALCOHOL = r"wine|beer|rum|sake|mirin|술|맥주|와인"


def _found(pattern, text):
    match = re.search(rf"(?<![a-z])({pattern})(?![a-z])", text)
    return match.group(1) if match else ""


def diet_conflict(meal, required):
    """Why a listing breaks one of `required` (diet keys), or ''. Read from its
    title, notes and allergens; a listing marked with the diet is trusted."""
    text = " ".join(str(meal.get(k) or "") for k in ("title", "quantity_note", "description")).lower()
    # Plant-based stand-ins name the thing they replace.
    text = re.sub(r"(soy|oat|almond|rice|coconut|peanut|apple|veggie|vegan|vegetarian|plant[- ]based|"
                  r"meatless|mock|faux)\s+\w+", " ", text)
    marked = set(meal.get("diets") or [])
    allergens = set(meal.get("allergens") or [])
    if "vegan" in marked:
        marked.add("vegetarian")
    for key in required:
        name = models.DIETS.get(key, key)
        if key in marked:
            continue
        if key in ("vegetarian", "vegan"):
            word = _found(_MEAT + "|" + _SEAFOOD, text) or ("fish" if allergens & {"fish", "shellfish"} else "")
            if not word and key == "vegan":
                word = _found(_ANIMAL, text) or ("dairy or eggs" if allergens & {"milk", "eggs"} else "")
            if word:
                return f"Contains {word}, so it isn't {name.lower()}"
        elif key == "halal":
            word = _found(_PORK + "|" + _ALCOHOL, text)
            if word:
                return f"Contains {word}, so it isn't halal"
            word = _found(_MEAT, text)
            if word:
                return f"Contains {word} that isn't marked halal"
    return ""


def _too_far(km, meal, org):
    """Why the food is out of reach for this organization, or ''. Without
    coordinates on one side, two different cities count as out of reach."""
    if km is not None:
        return f"{km:,.0f} km away, too far to collect" if km > MAX_TRIP_KM else ""
    meal_address = str(meal.get("location") or "").lower()
    address = str(models.user_address(org) or "").lower()
    meal_area = [part for part in _area(meal_address) if part]
    area = [part for part in _area(address) if part]
    if not meal_area or not area:
        return ""
    # Addresses are written differently ("New York, NY 10012" or "Chinatown,
    # New York, NY 10013"), so either one naming the other's area is enough.
    if any(part in address for part in meal_area) or any(part in meal_address for part in area):
        return ""
    return f"In {area[-1].title()}, not {meal_area[-1].title()}"


def fit(meal, org, here=None, on_day=None, last_got=None):
    """How well one listing suits one organization.

    Returns {'score', 'reasons', 'warnings', 'blocked', 'km'}. `reasons` are
    short phrases, strongest first; `warnings` are things to double-check;
    `blocked` is why this pairing must never be suggested, or ''. `here`
    replaces the organization's registered position (a recipient browsing
    with their live location), and `last_got` is models.last_received().
    """
    on_day = on_day or models.today()
    scored, warnings = [], []  # scored holds (points, reason)

    avoided = [key for key in meal.get("allergens") or [] if key in (org.get("avoid_allergens") or [])]
    point = here or models.user_point(org)
    km = geocode.distance_km(point, models.meal_point(meal))
    if avoided:
        return {
            "score": 0, "reasons": [], "warnings": [], "km": km,
            "blocked": f"Contains {_names(avoided, models.ALLERGENS)}, which is on the avoid list",
        }
    conflict = diet_conflict(meal, [key for key in org.get("diets") or [] if key in models.DIETS])
    if conflict:
        return {"score": 0, "reasons": [], "warnings": [], "km": km, "blocked": conflict}
    too_far = _too_far(km, meal, org)
    if too_far:
        return {"score": 0, "reasons": [], "warnings": [], "km": km, "blocked": too_far}

    category = meal.get("category")
    if category and category in (org.get("food_needs") or []):
        scored.append((3, f"{models.CATEGORIES[category]} is on the needs list"))

    required = [key for key in org.get("diets") or [] if key in models.DIETS]
    offered = set(meal.get("diets") or [])
    if "vegan" in offered:
        offered.add("vegetarian")
    unmet = [key for key in required if key not in offered]
    if unmet:
        scored.append((-3, ""))
        warnings.append(f"Not marked {_names(unmet, models.DIETS)}, which is required")
    elif required:
        scored.append((2, f"Meets the {_names(required, models.DIETS)} requirement"))

    count = models.serving_count(meal)
    people = _int(org.get("people_served"))
    capacity = _int(org.get("capacity"))
    if count and people:
        if count >= people:
            scored.append((3, f"Enough for all {people} people served"))
        elif count >= people / 2:
            scored.append((2, f"Feeds {count} of the {people} people served"))
        else:
            scored.append((1, f"A top-up for {people} people"))
    if count and capacity and count > capacity:
        scored.append((-2, ""))
        warnings.append(f"More than the pickup capacity of {capacity} servings")

    if km is not None:
        if km <= models.NEAR_KM:
            scored.append((4, f"{km:.1f} km away"))
        elif km <= 5:
            scored.append((3, f"{km:.1f} km away"))
        elif km <= models.MAX_NEAR_KM:
            scored.append((2, f"{km:.0f} km away"))
        elif km <= 20:
            warnings.append(f"{km:.0f} km away")
        else:
            scored.append((-2, ""))
            warnings.append(f"{km:.0f} km away, a long trip")
    else:
        # No coordinates on one side: fall back to comparing districts.
        meal_district, meal_city = _area(meal.get("location", ""))
        district, city = _area(models.user_address(org))
        if district and meal_district == district:
            scored.append((3, f"Same district ({district.title()})"))
        elif city and meal_city == city:
            scored.append((1, "Same city"))

    if meal.get("storage") in ("refrigerated", "frozen"):
        if org.get("cold_storage"):
            scored.append((1, "Has cold storage"))
        elif "cold_storage" in org:
            scored.append((-2, ""))
            warnings.append("Needs a fridge or freezer, and none is listed")

    window = _window(meal)
    hours = usual_hours(org.get("pickup_time"))
    if window and hours:
        if any(start < window[1] and window[0] < end for start, end in hours):
            scored.append((2, "Pickup window fits the usual pickup hours"))
        else:
            scored.append((-1, ""))
            warnings.append(f"Outside the usual pickup hours ({org.get('pickup_time')})")
    days = models.pickup_in_days(meal, on_day)
    usual_days = _usual_days(org.get("pickup_time"))
    if days is not None and usual_days:
        weekend = (on_day.weekday() + days) % 7 >= 5
        if (usual_days == "weekdays") == weekend:
            scored.append((-1, ""))
            warnings.append(f"Pickup day is outside the usual {usual_days}")
    if days == 0:
        scored.append((2, "Pickup is today"))
    elif days == 1:
        scored.append((1, "Pickup is tomorrow"))

    if last_got is not None:
        got = last_got.get(org.get("uid"))
        if got is None:
            scored.append((1, "Has not received a donation yet"))
        elif (on_day - got).days >= FAIRNESS_DAYS:
            scored.append((1, f"Last received food {(on_day - got).days} days ago"))

    scored.sort(key=lambda item: item[0], reverse=True)
    return {
        "score": sum(points for points, _ in scored),
        "reasons": [reason for points, reason in scored if reason and points > 0],
        "warnings": warnings,
        "blocked": "",
        "km": km,
    }


def rank_orgs(meal, orgs, last_got=None, limit=8):
    """Organizations for a listing, best first, as (suggested, ruled_out).

    Each entry is the fit() result plus 'org'. Organizations the food is
    unsafe for are ruled out with the reason, so the provider can see why
    someone they expected is missing; ones with nothing in favour are left
    out of the suggestions.
    """
    suggested, ruled_out = [], []
    for org in orgs:
        if org.get("uid") == meal.get("author_uid"):
            continue
        result = dict(fit(meal, org, last_got=last_got), org=org)
        if result["blocked"]:
            ruled_out.append(result)
        elif result["score"] > 0:
            suggested.append(result)
    suggested.sort(key=lambda item: item["score"], reverse=True)
    return suggested[:limit], ruled_out


def pick_recommended(meals, viewer, here=None, count=4):
    """Split meals into (recommended, rest), keeping the original order in both.

    Every meal gets its 'fit' for the viewer, so cards can warn about an
    allergen the viewer avoids. Recommended ones also carry a 'reason', the
    strongest point in their favour. `here` is the viewer's current position
    if their browser shared one; their registered address is used otherwise.
    Listings that match nothing about the viewer are never recommended.
    """
    profile = dict(viewer)
    if not profile.get("people_served"):
        # Profiles from before needs registration: size by their last post.
        profile["people_served"] = models.reference_servings(viewer["uid"])
    on_day = models.today()

    scored = []
    for index, meal in enumerate(meals):
        meal["fit"] = fit(meal, profile, here=here, on_day=on_day)
        if not meal["fit"]["blocked"] and meal["fit"]["score"] > 0 and meal["fit"]["reasons"]:
            scored.append((meal["fit"]["score"], -index, meal))

    # Highest score first; ties keep the feed's own order.
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    picked_ids = set()
    recommended = []
    for _, _, meal in scored[:count]:
        # The row already shows the distance, so lead with another reason.
        reasons = meal["fit"]["reasons"]
        other = [reason for reason in reasons if not reason.endswith("km away")]
        recommended.append(dict(meal, reason=(other or reasons)[0]))
        picked_ids.add(meal["id"])
    return recommended, [m for m in meals if m["id"] not in picked_ids]


def needs_board(orgs, provider, limit=6):
    """Recipient organizations to show a provider, nearest first. Each
    carries its distance from the provider as 'km'."""
    here = models.user_point(provider)
    board = []
    for org in orgs:
        km = geocode.distance_km(here, models.user_point(org))
        board.append(dict(org, km=km))
    board.sort(key=lambda o: (o["km"] is None, o["km"] or 0))
    return board[:limit]
