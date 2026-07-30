"""
MIET Smart Car Pooling — Streamlit App
---------------------------------------
A working rebuild of the MIET carpool prototype as a real, deployable
Streamlit app. Rides are stored in a shared SQLite database on the server,
so when someone offers a ride (typing their name in "Your name"), that
exact name + ride shows up for every other user / device hitting the same
deployed app.

Run locally:
    pip install -r requirements.txt
    streamlit run app.py

Deploy: see README.md
"""

import sqlite3
import hashlib
import math
import uuid
from datetime import datetime, date

import streamlit as st
import pandas as pd

try:
    from streamlit_js_eval import get_geolocation
    GEO_AVAILABLE = True
except ImportError:
    GEO_AVAILABLE = False

# =========================================================================
# CONFIG
# =========================================================================
DB_PATH = "carpool.db"
MIET_DOMAIN = "@mietjammu.in"
NAVY = "#0B1657"
NAVY_DARK = "#081142"
GOLD = "#F5B301"
GREEN = "#3FB65F"
BG = "#F4F6FB"

st.set_page_config(
    page_title="MIET Smart Car Pooling",
    page_icon="🚗",
    layout="centered",
    initial_sidebar_state="expanded",
)

# =========================================================================
# LOCAL "SMART LOCATION" DATA
# No Google Maps API key is wired in yet (that needs your own key + a
# Cloudflare/Google billing account — see README "Real Google Maps" section).
# Until then, these presets act as instant, no-setup autocomplete + auto
# distance/ETA, covering the common MIET-area routes.
# =========================================================================
LOCATION_PRESETS = {
    "MIET Campus, Jammu": 0,
    "Jammu Railway Station": 6,
    "Jammu Bus Stand": 5,
    "Gandhi Nagar, Jammu": 8,
    "Trikuta Nagar, Jammu": 4,
    "Jammu Airport": 12,
    "Janipur, Jammu": 7,
    "Talab Tillo, Jammu": 3,
    "Other (type manually)": None,
}

# Approximate real-world coordinates for the same presets, used for the
# live map / distance calculations (Live Tracking tab). Good enough for
# ETA/distance display purposes; swap for geocoded values if precision
# ever matters.
LOCATION_COORDS = {
    "MIET Campus, Jammu": (32.7370, 74.8570),
    "Jammu Railway Station": (32.6934, 74.8639),
    "Jammu Bus Stand": (32.7266, 74.8570),
    "Gandhi Nagar, Jammu": (32.7180, 74.8480),
    "Trikuta Nagar, Jammu": (32.7010, 74.8710),
    "Jammu Airport": (32.6890, 74.8380),
    "Janipur, Jammu": (32.7460, 74.8390),
    "Talab Tillo, Jammu": (32.7330, 74.8650),
}

VEHICLE_MILEAGE = {
    "Hatchback (e.g. Swift, i20)": 18.0,
    "Sedan (e.g. City, Verna)": 15.0,
    "SUV (e.g. Creta, Seltos)": 12.0,
    "Bike / Scooter": 40.0,
    "Electric Vehicle (EV)": 0.0,
    "Other / custom mileage": 18.0,
}

# =========================================================================
# DATABASE — shared across every user/session/device hitting this deployment
# =========================================================================
@st.cache_resource
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS users(
        email TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        dept TEXT,
        gender TEXT,
        age INTEGER,
        role TEXT DEFAULT 'rider',
        semester TEXT,
        category TEXT DEFAULT 'student',
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS rides(
        id TEXT PRIMARY KEY,
        driver_name TEXT NOT NULL,
        driver_email TEXT,
        from_loc TEXT,
        to_loc TEXT,
        ride_date TEXT,
        ride_time TEXT,
        eta_minutes INTEGER,
        price INTEGER,
        fare_type TEXT,
        seats_total INTEGER,
        seats_left INTEGER,
        vehicle TEXT,
        plate TEXT,
        audience TEXT,
        dept_filter TEXT DEFAULT 'any',
        gender_filter TEXT DEFAULT 'any',
        driver_dept TEXT,
        driver_gender TEXT,
        driver_semester TEXT,
        about TEXT,
        status TEXT DEFAULT 'active',
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS bookings(
        id TEXT PRIMARY KEY,
        ride_id TEXT,
        rider_name TEXT NOT NULL,
        rider_email TEXT,
        seats INTEGER,
        status TEXT DEFAULT 'upcoming',
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS messages(
        id TEXT PRIMARY KEY,
        ride_id TEXT,
        sender_email TEXT,
        sender_name TEXT,
        body TEXT,
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS notifications(
        id TEXT PRIMARY KEY,
        user_email TEXT,
        body TEXT,
        ride_id TEXT,
        is_read INTEGER DEFAULT 0,
        created_at TEXT
    )""")
    conn.commit()

    # ---- safe migration: add any newly-introduced columns to an existing DB
    def _ensure_column(table, col, coltype_with_default):
        existing = [r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()]
        if col not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype_with_default}")

    _ensure_column("users", "semester", "TEXT")
    _ensure_column("users", "category", "TEXT DEFAULT 'student'")
    _ensure_column("rides", "dept_filter", "TEXT DEFAULT 'any'")
    _ensure_column("rides", "gender_filter", "TEXT DEFAULT 'any'")
    _ensure_column("rides", "driver_dept", "TEXT")
    _ensure_column("rides", "driver_gender", "TEXT")
    _ensure_column("rides", "driver_semester", "TEXT")
    _ensure_column("rides", "status", "TEXT DEFAULT 'active'")
    _ensure_column("rides", "driver_lat", "REAL")
    _ensure_column("rides", "driver_lng", "REAL")
    _ensure_column("rides", "driver_loc_updated_at", "TEXT")
    conn.commit()
    return conn


conn = get_conn()

SEMESTERS = ["N/A (not a student)", "1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th"]
CATEGORIES = ["Student", "Teacher", "Other Staff", "Outsider / Visitor"]
CATEGORY_TO_AUDIENCE = {"Student": "student", "Teacher": "teacher", "Other Staff": "staff", "Outsider / Visitor": "any"}


def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


# ---------- user helpers ----------
def create_user(name, email, pw, dept, gender, age, role, semester, category):
    conn.execute(
        "INSERT INTO users(email,name,password_hash,dept,gender,age,role,semester,category,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (email, name, hash_pw(pw), dept, gender, age, role, semester, category, datetime.utcnow().isoformat()),
    )
    conn.commit()


def update_user(email, name, dept, gender, age, semester, category):
    conn.execute(
        "UPDATE users SET name=?, dept=?, gender=?, age=?, semester=?, category=? WHERE email=?",
        (name, dept, gender, age, semester, category, email),
    )
    conn.commit()


def get_user(email):
    row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    return dict(row) if row else None


def verify_login(email, pw):
    u = get_user(email)
    if not u:
        return None
    return u if u["password_hash"] == hash_pw(pw) else None


# ---------- notification helpers ----------
def notify_user(user_email, body, ride_id=None):
    if not user_email:
        return
    nid = "n" + uuid.uuid4().hex[:10]
    conn.execute(
        "INSERT INTO notifications(id,user_email,body,ride_id,is_read,created_at) VALUES(?,?,?,?,0,?)",
        (nid, user_email, body, ride_id, datetime.utcnow().isoformat()),
    )
    conn.commit()


def get_notifications(user_email, limit=30):
    q = "SELECT * FROM notifications WHERE user_email=? ORDER BY created_at DESC LIMIT ?"
    return [dict(r) for r in conn.execute(q, (user_email, limit)).fetchall()]


def unread_notification_count(user_email):
    q = "SELECT COUNT(*) FROM notifications WHERE user_email=? AND is_read=0"
    return conn.execute(q, (user_email,)).fetchone()[0]


def mark_notifications_read(user_email):
    conn.execute("UPDATE notifications SET is_read=1 WHERE user_email=?", (user_email,))
    conn.commit()


# ---------- ride helpers ----------
def publish_ride(driver_name, driver_email, from_loc, to_loc, ride_date, ride_time,
                  eta_minutes, price, fare_type, seats, vehicle, plate, audience,
                  gender_filter, driver_dept, driver_gender, driver_semester, about):
    rid = "r" + uuid.uuid4().hex[:10]
    conn.execute(
        """INSERT INTO rides(id,driver_name,driver_email,from_loc,to_loc,ride_date,ride_time,
           eta_minutes,price,fare_type,seats_total,seats_left,vehicle,plate,audience,
           gender_filter,driver_dept,driver_gender,driver_semester,about,status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, driver_name, driver_email, from_loc, to_loc, ride_date, ride_time, eta_minutes,
         price, fare_type, seats, seats, vehicle, plate, audience,
         gender_filter, driver_dept, driver_gender, driver_semester, about, "active",
         datetime.utcnow().isoformat()),
    )
    conn.commit()
    return rid


def update_ride(ride_id, ride_date, ride_time, seats_total, price, about, audience, gender_filter):
    ride = get_ride(ride_id)
    if not ride:
        return False
    already_booked = ride["seats_total"] - ride["seats_left"]
    seats_total = max(seats_total, already_booked)  # can't shrink below what's already booked
    new_seats_left = seats_total - already_booked
    conn.execute(
        """UPDATE rides SET ride_date=?, ride_time=?, seats_total=?, seats_left=?, price=?,
           about=?, audience=?, gender_filter=? WHERE id=?""",
        (ride_date, ride_time, seats_total, new_seats_left, price, about, audience,
         gender_filter, ride_id),
    )
    conn.commit()
    return True


def cancel_ride(ride_id):
    # Soft-delete: keeps existing bookings intact (so riders who already
    # booked still see accurate history) but removes it from search results.
    conn.execute("UPDATE rides SET status='cancelled' WHERE id=?", (ride_id,))
    conn.commit()


def list_rides(from_filter=None, to_filter=None, only_future=True, only_open=True):
    q = "SELECT * FROM rides WHERE status='active'"
    params = []
    if only_open:
        q += " AND seats_left > 0"
    if only_future:
        q += " AND ride_date >= ?"
        params.append(date.today().isoformat())
    if from_filter:
        q += " AND from_loc LIKE ?"
        params.append(f"%{from_filter}%")
    if to_filter:
        q += " AND to_loc LIKE ?"
        params.append(f"%{to_filter}%")
    q += " ORDER BY ride_date ASC, ride_time ASC, created_at DESC"
    return [dict(r) for r in conn.execute(q, params).fetchall()]


def get_ride(ride_id):
    row = conn.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
    return dict(row) if row else None


def rider_eligibility_issues(ride, rider):
    """Checks the ride's gender + audience-category restrictions against
    the booking rider's profile. Department is information only, not enforced."""
    reasons = []
    gender_filter = ride.get("gender_filter") or "any"
    if gender_filter != "any" and rider["gender"].lower() != gender_filter.lower():
        reasons.append(f"open only to {gender_filter} riders")
    audience = ride.get("audience") or "any"
    rider_category_audience = CATEGORY_TO_AUDIENCE.get(rider.get("category") or "Student", "student")
    if audience != "any" and rider_category_audience != audience:
        reasons.append(f"open only to {AUDIENCE_LABEL.get(audience, audience)}")
    return reasons


def book_ride(ride_id, rider_name, rider_email, seats=1):
    ride = get_ride(ride_id)
    if not ride or ride["seats_left"] < seats:
        return False
    bid = "b" + uuid.uuid4().hex[:10]
    conn.execute(
        "INSERT INTO bookings(id,ride_id,rider_name,rider_email,seats,status,created_at) VALUES(?,?,?,?,?,?,?)",
        (bid, ride_id, rider_name, rider_email, seats, "upcoming", datetime.utcnow().isoformat()),
    )
    conn.execute("UPDATE rides SET seats_left = seats_left - ? WHERE id=?", (seats, ride_id))
    conn.commit()
    notify_user(
        ride["driver_email"],
        f"🎉 {rider_name} booked {seats} seat(s) on your ride {ride['from_loc']} → {ride['to_loc']} "
        f"({ride['ride_date']} {ride['ride_time']}).",
        ride_id,
    )
    return True


# ---------- messaging helpers ----------
def send_message(ride_id, sender_name, sender_email, body):
    if not body.strip():
        return
    mid = "m" + uuid.uuid4().hex[:10]
    conn.execute(
        "INSERT INTO messages(id,ride_id,sender_email,sender_name,body,created_at) VALUES(?,?,?,?,?,?)",
        (mid, ride_id, sender_email, sender_name, body.strip(), datetime.utcnow().isoformat()),
    )
    conn.commit()

    # notify everyone else involved with this ride: the driver, plus
    # anyone who has booked or previously messaged on this thread
    ride = get_ride(ride_id)
    recipients = set()
    if ride:
        recipients.add(ride["driver_email"])
    for b in conn.execute("SELECT DISTINCT rider_email FROM bookings WHERE ride_id=?", (ride_id,)).fetchall():
        recipients.add(b[0])
    for m in conn.execute("SELECT DISTINCT sender_email FROM messages WHERE ride_id=?", (ride_id,)).fetchall():
        recipients.add(m[0])
    recipients.discard(sender_email)
    preview = body.strip() if len(body.strip()) <= 60 else body.strip()[:57] + "..."
    for email in recipients:
        notify_user(email, f"💬 {sender_name}: {preview}", ride_id)


def get_messages(ride_id):
    q = "SELECT * FROM messages WHERE ride_id=? ORDER BY created_at ASC"
    return [dict(r) for r in conn.execute(q, (ride_id,)).fetchall()]


def ride_ids_messaged_by(email):
    q = "SELECT DISTINCT ride_id FROM messages WHERE sender_email=?"
    return {r[0] for r in conn.execute(q, (email,)).fetchall()}


def my_bookings(rider_email):
    q = """SELECT b.*, r.driver_name, r.from_loc, r.to_loc, r.ride_date, r.ride_time, r.price, r.vehicle
           FROM bookings b JOIN rides r ON b.ride_id = r.id
           WHERE b.rider_email = ? ORDER BY b.created_at DESC"""
    return [dict(r) for r in conn.execute(q, (rider_email,)).fetchall()]


def my_offered_rides(driver_email):
    q = "SELECT * FROM rides WHERE driver_email=? ORDER BY created_at DESC"
    return [dict(r) for r in conn.execute(q, (driver_email,)).fetchall()]


def initials_of(name):
    parts = [p for p in name.strip().split(" ") if p]
    return ("".join(p[0] for p in parts[:2])).upper() or "U"


# ---------- live location helpers ----------
def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(min(1, math.sqrt(a)))


def eta_minutes_for_km(km, avg_speed_kmh=25):
    return max(1, round((km / avg_speed_kmh) * 60))


def update_driver_location(ride_id, lat, lng):
    conn.execute(
        "UPDATE rides SET driver_lat=?, driver_lng=?, driver_loc_updated_at=? WHERE id=?",
        (lat, lng, datetime.utcnow().isoformat(), ride_id),
    )
    conn.commit()


def guess_coords(location_name):
    """Best-effort coordinates for a free-typed or preset location name."""
    if not location_name:
        return None
    if location_name in LOCATION_COORDS:
        return LOCATION_COORDS[location_name]
    for name_, coords in LOCATION_COORDS.items():
        if name_.split(",")[0].lower() in location_name.lower():
            return coords
    return LOCATION_COORDS["MIET Campus, Jammu"]


# ---------- AI-style match score (heuristic, explainable) ----------
def ai_match_score(ride, user, search_from=None, search_to=None):
    """A transparent, rule-based 'match quality' score (not a black box) —
    combines route relevance, timing proximity, and profile fit into a
    single 0-100 percentage so riders can quickly compare rides, the same
    way the AI Recommendations screen in the app design does."""
    score = 55
    reasons = []

    if search_from and search_from.lower() in (ride.get("from_loc") or "").lower():
        score += 12
        reasons.append("Same pickup point")
    if search_to and search_to.lower() in (ride.get("to_loc") or "").lower():
        score += 12
        reasons.append("Same destination")

    try:
        ride_dt = datetime.strptime(f"{ride['ride_date']} {ride['ride_time']}", "%Y-%m-%d %H:%M")
        hours_away = abs((ride_dt - datetime.now()).total_seconds()) / 3600
        if hours_away <= 2:
            score += 10
            reasons.append("Departs soon — great timing")
        elif hours_away <= 6:
            score += 5
    except Exception:
        pass

    if ride.get("seats_left", 0) >= 2:
        score += 5
        reasons.append("Good seat availability")

    rider_category_audience = CATEGORY_TO_AUDIENCE.get(user.get("category") or "Student", "student")
    if (ride.get("audience") or "any") in ("any", rider_category_audience):
        score += 6
        reasons.append("Matches your profile")

    if ride.get("driver_dept") and user.get("dept") and ride["driver_dept"] == user["dept"]:
        score += 5
        reasons.append(f"Same {user['dept']} department")

    # small deterministic variation per ride so scores don't feel identical
    variation = (int(hashlib.sha256(ride["id"].encode()).hexdigest(), 16) % 7) - 3
    score = max(60, min(98, score + variation))
    return score, reasons


# =========================================================================
# STYLE — mirrors the navy/gold MIET Car Pooling prototype's design language
# =========================================================================
st.markdown(f"""
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@600;700;800&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
    html, body, [class*="css"] {{ font-family:'Inter',sans-serif; }}
    .stApp {{ background:#DDE2ED; }}
    h1,h2,h3 {{ font-family:'Poppins','Inter',sans-serif; color:{NAVY}; }}
    #MainMenu {{visibility:hidden;}}
    footer {{visibility:hidden;}}
    header[data-testid="stHeader"] {{ background:transparent; }}

    /* the whole app as one soft floating "card", echoing the phone-shell look */
    .block-container {{
        background:{BG};
        border-radius:28px;
        padding:2rem 1.6rem 3rem !important;
        box-shadow:0 30px 60px -20px rgba(11,22,87,0.25);
        margin-top:1.2rem;
    }}
    section[data-testid="stSidebar"] > div {{
        background:{NAVY_DARK};
        border-radius:0 24px 24px 0;
    }}
    section[data-testid="stSidebar"] p,
    section[data-testid="stSidebar"] span,
    section[data-testid="stSidebar"] label,
    section[data-testid="stSidebar"] div[data-testid="stMarkdownContainer"] {{ color:#EDEFFB !important; }}
    section[data-testid="stSidebar"] .stButton>button {{
        background:{GOLD}; color:{NAVY_DARK} !important; border:none; font-weight:700;
    }}
    section[data-testid="stSidebar"] .stButton>button p {{ color:{NAVY_DARK} !important; }}

    .hero {{
        background:linear-gradient(135deg,{NAVY} 0%, {NAVY_DARK} 100%);
        border-radius:22px; padding:26px 24px; color:#fff; margin-bottom:20px;
        box-shadow:0 16px 32px rgba(11,22,87,0.28);
    }}
    .hero .badge {{
        display:inline-flex; align-items:center; justify-content:center;
        width:34px; height:34px; border-radius:10px; background:{GOLD};
        color:{NAVY_DARK}; font-weight:800; font-size:15px; margin-right:10px;
        font-family:'Poppins',sans-serif;
    }}
    .hero h1 {{ color:#fff; font-size:24px; margin:8px 0 4px; font-family:'Poppins',sans-serif; }}
    .hero p {{ color:#B9C1E8; font-size:13px; margin:0; }}
    .stat-row {{ display:flex; gap:10px; margin-top:18px; }}
    .stat-chip {{ flex:1; background:rgba(255,255,255,0.12); border-radius:14px; padding:12px 6px; text-align:center; }}
    .stat-chip .val {{ font-size:18px; font-weight:800; color:{GOLD}; font-family:'Poppins',sans-serif; }}
    .stat-chip .lbl {{ font-size:9.5px; color:#C6CCED; margin-top:3px; text-transform:uppercase; letter-spacing:.03em; }}

    .brand-badge {{ display:inline-flex; align-items:center; gap:10px; margin-bottom:2px; }}
    .brand-badge .sq {{
        width:32px; height:32px; border-radius:9px; background:{GOLD};
        display:flex; align-items:center; justify-content:center; font-weight:800;
        color:{NAVY_DARK}; font-size:14px; font-family:'Poppins',sans-serif;
    }}

    .quick-grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin:4px 0 22px; }}
    .quick-item {{ display:flex; flex-direction:column; align-items:center; gap:6px; }}
    .quick-item .ic {{
        width:52px; height:52px; border-radius:16px; display:flex; align-items:center;
        justify-content:center; font-size:21px;
    }}
    .qi-1 .ic {{ background:#E6F0FF; }}
    .qi-2 .ic {{ background:#FFE9E9; }}
    .qi-3 .ic {{ background:#EDE7FF; }}
    .qi-4 .ic {{ background:#E6F8EC; }}
    .quick-item span {{ font-size:10.5px; font-weight:600; text-align:center; color:{NAVY}; }}
    div[data-testid="column"] .stButton>button {{ margin-top:-4px; }}

    .ride-card {{
        background:#fff; border:1px solid #E9ECF5; border-radius:18px;
        padding:18px 20px; margin-bottom:16px;
        box-shadow:0 3px 14px rgba(11,22,87,0.06);
        transition:box-shadow .15s ease, transform .15s ease;
    }}
    .ride-card:hover {{ box-shadow:0 10px 26px rgba(11,22,87,0.14); transform:translateY(-2px); }}
    .ride-top {{ display:flex; justify-content:space-between; align-items:flex-start; }}
    .avatar {{
        width:38px; height:38px; border-radius:50%; background:{NAVY}; color:#fff;
        display:inline-flex; align-items:center; justify-content:center;
        font-weight:700; font-size:13px; margin-right:10px; flex:none;
    }}
    .driver-name {{ font-weight:700; font-size:15.5px; color:{NAVY}; font-family:'Poppins',sans-serif; }}
    .ride-meta {{ font-size:12.5px; color:#8087A0; margin-top:2px; }}
    .price-tag {{ font-weight:800; font-size:19px; color:{NAVY}; text-align:right; font-family:'Poppins',sans-serif; }}
    .price-sub {{ font-size:11px; color:#8087A0; text-align:right; }}
    .route-line {{ font-size:13.5px; margin-top:12px; color:#1B2140; font-weight:500; }}
    .pill {{ display:inline-block; padding:3px 11px; border-radius:20px; font-size:11px; font-weight:700; margin-top:9px; margin-right:4px; }}
    .pill-gold {{ background:#FFF3D9; color:#B67D00; }}
    .pill-green {{ background:#E6F8EC; color:{GREEN}; }}

    .menu-item {{
        display:flex; align-items:center; gap:12px; padding:13px 4px;
        border-bottom:1px solid {"#E9ECF5"};
    }}
    .menu-item .mi-ic {{
        width:34px; height:34px; border-radius:10px; background:{BG};
        display:flex; align-items:center; justify-content:center; color:{NAVY}; font-size:15px; flex:none;
    }}
    .menu-item .mi-lbl {{ font-size:11px; color:#8087A0; }}
    .menu-item .mi-val {{ font-size:13.5px; font-weight:700; color:{NAVY}; margin-top:1px; }}

    .stButton>button {{ border-radius:12px; font-weight:600; }}
    .stButton>button[kind="primary"] {{ background:{NAVY}; border-color:{NAVY}; }}
    .fare-preview {{
        background:#EFF3FF; border:1px solid #D6E0FF; border-radius:12px;
        padding:12px 16px; font-weight:700; color:{NAVY}; margin:10px 0 16px;
    }}
    div[data-testid="stSidebarNav"] {{ display:none; }}

    /* ---- top app banner (matches the MIET Smart Car Pooling System mockup) ---- */
    .app-banner {{
        background:linear-gradient(120deg,{NAVY_DARK} 0%, {NAVY} 60%, #14206E 100%);
        border-radius:22px; padding:20px 24px; margin-bottom:18px; color:#fff;
        box-shadow:0 16px 32px rgba(11,22,87,0.30);
    }}
    .app-banner .row {{ display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:14px; }}
    .app-banner .brand {{ display:flex; align-items:center; gap:12px; }}
    .app-banner .brand .logo {{
        width:42px; height:42px; border-radius:12px; background:{GOLD}; color:{NAVY_DARK};
        display:flex; align-items:center; justify-content:center; font-weight:800; font-size:18px;
        font-family:'Poppins',sans-serif; flex:none;
    }}
    .app-banner .brand .title {{ font-family:'Poppins',sans-serif; font-weight:800; font-size:18px; line-height:1.1; }}
    .app-banner .brand .title span {{ color:{GOLD}; }}
    .app-banner .brand .subtitle {{ font-size:11.5px; color:#C6CCED; margin-top:2px; }}
    .app-banner .feature-strip {{ display:flex; gap:18px; flex-wrap:wrap; }}
    .app-banner .feature {{ display:flex; flex-direction:column; align-items:center; gap:3px; min-width:58px; }}
    .app-banner .feature .fi {{ font-size:17px; }}
    .app-banner .feature .fl {{ font-size:9px; color:#C6CCED; text-align:center; line-height:1.15; }}

    /* ---- pill-style top navigation (echoes the mockup's bottom icon bar) ---- */
    .navpill-wrap div[data-testid="column"] .stButton>button {{
        background:#fff; border:1px solid #E9ECF5; border-radius:14px;
        padding:10px 2px; font-size:11px; font-weight:700; color:{NAVY};
        box-shadow:0 2px 8px rgba(11,22,87,0.06);
    }}
    .navpill-wrap div[data-testid="column"] .stButton>button:hover {{ border-color:{GOLD}; color:{NAVY_DARK}; }}
    .navpill-active button {{ background:{NAVY} !important; color:#fff !important; border-color:{NAVY} !important; }}

    /* ---- AI match score badge ---- */
    .match-badge {{
        display:inline-flex; align-items:center; gap:5px; background:#EDE7FF; color:#5A3FD6;
        border-radius:20px; padding:3px 11px; font-size:11px; font-weight:800; margin-bottom:8px;
    }}
    .match-badge.high {{ background:#E6F8EC; color:{GREEN}; }}
    .rating-chip {{
        display:inline-flex; align-items:center; gap:3px; background:#FFF3D9; color:#B67D00;
        border-radius:20px; padding:2px 9px; font-size:10.5px; font-weight:700; margin-left:6px;
    }}
    .live-dot {{
        display:inline-block; width:8px; height:8px; border-radius:50%; background:{GREEN};
        margin-right:6px; box-shadow:0 0 0 3px rgba(63,182,95,0.25);
    }}
</style>
""", unsafe_allow_html=True)

# =========================================================================
# SESSION STATE
# =========================================================================
if "user" not in st.session_state:
    st.session_state.user = None
if "page" not in st.session_state:
    st.session_state.page = "home"
if "viewing_ride" not in st.session_state:
    st.session_state.viewing_ride = None
if "editing_ride" not in st.session_state:
    st.session_state.editing_ride = None
if "tracking_ride" not in st.session_state:
    st.session_state.tracking_ride = None

DEPTS = ["CSE", "ECE", "ME", "CE", "EE", "MBA", "Other"]

PAGE_LABELS = ["Home", "Find a Ride", "Offer a Ride", "My Bookings", "Live Tracking", "Messages", "Notifications", "Profile"]
PAGE_SLUGS = {
    "Home": "home", "Find a Ride": "find_ride", "Offer a Ride": "offer_ride",
    "My Bookings": "bookings", "Live Tracking": "live_tracking", "Messages": "messages",
    "Notifications": "notifications", "Profile": "profile",
}
SLUG_TO_LABEL = {v: k for k, v in PAGE_SLUGS.items()}


def navigate(slug):
    """Single source of truth for navigation — used by BOTH the sidebar
    radio and every in-page button. Only ever touches the plain `page`
    session_state value, never a widget-bound key (assigning into a
    widget's own key after that widget has already been drawn in the
    same run is what was throwing the StreamlitAPIException)."""
    st.session_state.page = slug
    st.rerun()


# =========================================================================
# TOP BANNER + PILL NAV — mirrors the "MIET SMART CAR POOLING SYSTEM"
# header + bottom icon bar from the app design.
# =========================================================================
def render_app_banner(subtitle="Smarter, Greener and Safer Daily Commute for MIET Community"):
    st.markdown(f"""
    <div class="app-banner">
      <div class="row">
        <div class="brand">
          <div class="logo">M</div>
          <div>
            <div class="title">MIET <span>SMART CAR POOLING</span></div>
            <div class="subtitle">{subtitle}</div>
          </div>
        </div>
        <div class="feature-strip">
          <div class="feature"><div class="fi">🤖</div><div class="fl">AI Powered<br/>Matching</div></div>
          <div class="feature"><div class="fi">📍</div><div class="fl">Live<br/>Tracking</div></div>
          <div class="feature"><div class="fi">🛡️</div><div class="fl">Secure<br/>Rides</div></div>
          <div class="feature"><div class="fi">🍃</div><div class="fl">Save Fuel &<br/>Reduce CO₂</div></div>
        </div>
      </div>
    </div>
    """, unsafe_allow_html=True)


def render_pill_nav():
    """A 5-icon pill navigation bar under the banner, echoing the phone
    mockup's bottom tab bar (Home / Find / Offer / Live / Profile)."""
    u = st.session_state.user
    current = st.session_state.page
    items = [
        ("home", "🏠", "Home"),
        ("find_ride", "🔎", "Find"),
        ("offer_ride", "➕", "Offer"),
        ("live_tracking", "📍", "Live"),
        ("profile", "👤", "Profile"),
    ]
    st.markdown('<div class="navpill-wrap">', unsafe_allow_html=True)
    cols = st.columns(5)
    for col, (slug, icon, label) in zip(cols, items):
        with col:
            active = " navpill-active" if current == slug else ""
            st.markdown(f'<div class="{active.strip()}">', unsafe_allow_html=True)
            if st.button(f"{icon}\n{label}", key=f"pillnav_{slug}", use_container_width=True):
                navigate(slug)
            st.markdown('</div>', unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)


# =========================================================================
# AUTH SCREENS
# =========================================================================
def render_auth():
    render_app_banner()
    st.markdown(f"""
    <div class="hero">
      <div class="badge">M</div>
      <h1>Welcome to MIET Car Pooling</h1>
      <p>Only verified MIET Jammu members ({MIET_DOMAIN}) can join. Share rides, split costs, travel safe.</p>
    </div>
    """, unsafe_allow_html=True)

    tab_login, tab_register = st.tabs(["Log in", "Create account"])

    with tab_login:
        with st.form("login_form"):
            email = st.text_input("MIET email", placeholder="you@mietjammu.in")
            pw = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Log in", use_container_width=True, type="primary")
        if submitted:
            if not email.lower().endswith(MIET_DOMAIN):
                st.error(f"Please log in with your MIET email ({MIET_DOMAIN})")
            else:
                u = verify_login(email.lower().strip(), pw)
                if not u:
                    st.error("Incorrect email or password.")
                else:
                    st.session_state.user = u
                    navigate("home")

    with tab_register:
        with st.form("register_form"):
            name = st.text_input("Full name")
            email_r = st.text_input("MIET email ", placeholder="you@mietjammu.in")
            col1, col2 = st.columns(2)
            with col1:
                pw1 = st.text_input("Password", type="password", key="rp1")
            with col2:
                pw2 = st.text_input("Confirm password", type="password", key="rp2")
            category = st.selectbox("I am a", CATEGORIES)
            col3, col4, col5 = st.columns(3)
            with col3:
                dept = st.selectbox("Department", DEPTS)
            with col4:
                gender = st.selectbox("Gender", ["Female", "Male", "Other"])
            with col5:
                age = st.number_input("Age", min_value=16, max_value=80, value=20)
            role = st.radio("I mainly want to", ["Rider", "Driver"], horizontal=True)
            semester = st.selectbox("Semester (select N/A if you're not a student)", SEMESTERS)
            submitted_r = st.form_submit_button("Create account", use_container_width=True, type="primary")

        if submitted_r:
            email_r = email_r.lower().strip()
            if not name.strip():
                st.error("Please enter your full name.")
            elif not email_r.endswith(MIET_DOMAIN):
                st.error(f"Only MIET email IDs ({MIET_DOMAIN}) can register.")
            elif get_user(email_r):
                st.error("An account with this email already exists — please log in instead.")
            elif len(pw1) < 6:
                st.error("Password must be at least 6 characters.")
            elif pw1 != pw2:
                st.error("Passwords do not match.")
            else:
                create_user(name.strip(), email_r, pw1, dept, gender, int(age), role.lower(), semester, category)
                st.success("Account created! Switch to the 'Log in' tab above and sign in.")


# =========================================================================
# SIDEBAR (only once logged in) — the ONE place page navigation is decided
# =========================================================================
def render_sidebar():
    u = st.session_state.user
    unread = unread_notification_count(u["email"])
    with st.sidebar:
        st.markdown('<div class="brand-badge"><div class="sq">M</div><b>MIET Pool</b></div>', unsafe_allow_html=True)
        st.markdown(f"**{u['name']}**")
        st.caption(f"{u['email']} · {u['dept']}")
        if unread:
            st.markdown(f"🔔 **{unread} new notification(s)**")
        st.divider()

        current_label = SLUG_TO_LABEL.get(st.session_state.page, "Home")
        labels_with_badge = [
            (f"{lbl} 🔴" if lbl == "Notifications" and unread else lbl) for lbl in PAGE_LABELS
        ]
        selected_display = st.radio("Navigate", labels_with_badge,
                                     index=PAGE_LABELS.index(current_label), label_visibility="collapsed")
        selected_label = selected_display.replace(" 🔴", "")
        st.session_state.page = PAGE_SLUGS[selected_label]

        st.divider()
        if st.button("Log out", use_container_width=True):
            st.session_state.user = None
            st.session_state.page = "home"
            st.rerun()


# =========================================================================
# RIDE CARD RENDERING (with a real seat-count picker before booking)
# =========================================================================
AUDIENCE_LABEL = {"any": None, "student": "Students Only", "teacher": "Teachers Only", "staff": "Other Staff Only"}


def _restriction_pills(r):
    """Actual booking restrictions (currently: gender only)."""
    pills = ""
    label = AUDIENCE_LABEL.get(r["audience"])
    if label:
        pills += f'<span class="pill pill-gold">{label}</span> '
    gender_filter = r.get("gender_filter") or "any"
    if gender_filter != "any":
        pills += f'<span class="pill pill-gold">{gender_filter} riders only</span> '
    return pills


def _driver_info_pills(r):
    """Informational only — who the driver is, not a restriction."""
    bits = []
    if r.get("driver_dept"):
        bits.append(f"🎓 {r['driver_dept']} Dept")
    if r.get("driver_gender"):
        bits.append(r["driver_gender"])
    if r.get("driver_semester") and not r["driver_semester"].startswith("N/A"):
        bits.append(f"{r['driver_semester']} sem")
    if not bits:
        return ""
    return f'<span class="pill pill-green">{" · ".join(bits)}</span> '


def render_ride_card(r, key_suffix="", search_from=None, search_to=None):
    fare_note = " · fuel/running-cost share" if r["fare_type"] == "share" else ""
    u = st.session_state.user
    score, _reasons = ai_match_score(r, u, search_from, search_to)
    badge_class = "match-badge high" if score >= 85 else "match-badge"
    live_flag = '<span class="rating-chip">📍 Live</span>' if r.get("driver_lat") else ""
    st.markdown(
        f"""<div class="ride-card">
          <div class="{badge_class}">🤖 {score}% Match</div>{live_flag}
          <div class="ride-top">
            <div style="display:flex;align-items:center;">
              <div class="avatar">{initials_of(r['driver_name'])}</div>
              <div>
                <div class="driver-name">{r['driver_name']} <span class="rating-chip">⭐ 4.8</span></div>
                <div class="ride-meta">{r['seats_left']} / {r['seats_total']} seats left · {r['ride_date']} · {r['ride_time']}</div>
              </div>
            </div>
            <div>
              <div class="price-tag">₹{r['price']}</div>
              <div class="price-sub">per seat</div>
            </div>
          </div>
          <div class="route-line">📍 {r['from_loc']} → {r['to_loc']}{fare_note}</div>
          {_driver_info_pills(r)}{_restriction_pills(r)}
        </div>""",
        unsafe_allow_html=True,
    )
    c1, c2, c3, c4 = st.columns([1.1, 0.9, 0.9, 1.1])
    with c1:
        if st.button("View details", key=f"view_{r['id']}{key_suffix}", use_container_width=True):
            st.session_state.viewing_ride = r["id"]
            st.rerun()
    with c2:
        seats_choice = st.number_input(
            "Seats", min_value=1, max_value=max(1, r["seats_left"]), value=1,
            key=f"seats_{r['id']}{key_suffix}", label_visibility="collapsed",
            disabled=r["seats_left"] <= 0,
        )
    with c3:
        if st.button("Book", key=f"book_{r['id']}{key_suffix}", use_container_width=True,
                      type="primary", disabled=r["seats_left"] <= 0):
            issues = rider_eligibility_issues(r, u)
            if issues:
                st.error("You can't book this ride — it's " + "; ".join(issues) + ".")
            else:
                ok = book_ride(r["id"], u["name"], u["email"], int(seats_choice))
                if ok:
                    st.toast(f"Booked {seats_choice} seat(s) with {r['driver_name']}! Check My Bookings.")
                    st.rerun()
                else:
                    st.error("Sorry, not enough seats left.")
    with c4:
        if st.button("📍 Track", key=f"track_{r['id']}{key_suffix}", use_container_width=True):
            st.session_state.tracking_ride = r["id"]
            navigate("live_tracking")


def render_my_ride_card(r):
    """Driver's own published ride, with Edit / Cancel instead of Book."""
    status_pill = '<span class="pill pill-green">Active</span>' if r["status"] == "active" \
        else '<span class="pill pill-gold">Cancelled</span>'
    fare_note = " · fuel/running-cost share" if r["fare_type"] == "share" else ""
    st.markdown(
        f"""<div class="ride-card">
          <div class="ride-top">
            <div>
              <div class="driver-name">📍 {r['from_loc']} → {r['to_loc']}</div>
              <div class="ride-meta">{r['seats_left']} / {r['seats_total']} seats left · {r['ride_date']} · {r['ride_time']}{fare_note}</div>
            </div>
            <div><div class="price-tag">₹{r['price']}</div><div class="price-sub">per seat</div></div>
          </div>
          {status_pill} {_driver_info_pills(r)}{_restriction_pills(r)}
        </div>""",
        unsafe_allow_html=True,
    )
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        if st.button("✏️ Edit", key=f"edit_{r['id']}", use_container_width=True,
                      disabled=r["status"] != "active"):
            st.session_state.editing_ride = r["id"]
            st.rerun()
    with c2:
        if st.button("💬 Messages", key=f"msg_{r['id']}", use_container_width=True):
            st.session_state.viewing_ride = r["id"]
            navigate("find_ride")
    with c3:
        if st.button("📍 Share location", key=f"track_own_{r['id']}", use_container_width=True,
                      disabled=r["status"] != "active"):
            st.session_state.tracking_ride = r["id"]
            navigate("live_tracking")
    with c4:
        if st.button("🗑️ Cancel ride", key=f"cancel_{r['id']}", use_container_width=True,
                      disabled=r["status"] != "active"):
            st.session_state[f"confirm_cancel_{r['id']}"] = True
            st.rerun()

    if st.session_state.get(f"confirm_cancel_{r['id']}"):
        st.warning("Cancel this ride? Riders who already booked will keep their booking record, "
                    "but the ride will no longer show up in searches.")
        cc1, cc2 = st.columns(2)
        with cc1:
            if st.button("Yes, cancel it", key=f"confirm_yes_{r['id']}", type="primary", use_container_width=True):
                cancel_ride(r["id"])
                st.session_state[f"confirm_cancel_{r['id']}"] = False
                st.toast("Ride cancelled.")
                st.rerun()
        with cc2:
            if st.button("No, keep it", key=f"confirm_no_{r['id']}", use_container_width=True):
                st.session_state[f"confirm_cancel_{r['id']}"] = False
                st.rerun()

    if st.session_state.get("editing_ride") == r["id"]:
        render_edit_ride_form(r)


def render_edit_ride_form(r):
    with st.container(border=True):
        st.markdown(f"**Editing: {r['from_loc']} → {r['to_loc']}**")
        c1, c2 = st.columns(2)
        with c1:
            new_date = st.date_input("Date", value=date.fromisoformat(r["ride_date"]), key=f"e_date_{r['id']}")
        with c2:
            h, m = map(int, r["ride_time"].split(":"))
            new_time = st.time_input("Time", value=datetime(2000, 1, 1, h, m).time(), key=f"e_time_{r['id']}")
        c3, c4 = st.columns(2)
        with c3:
            new_seats = st.number_input("Total seats", min_value=1, max_value=6,
                                         value=r["seats_total"], key=f"e_seats_{r['id']}")
        with c4:
            new_price = st.number_input("Price per seat (₹)", min_value=0,
                                         value=r["price"], step=5, key=f"e_price_{r['id']}")
        audience_rev = {"any": "Anyone", "student": "Students Only", "teacher": "Teachers Only", "staff": "Other Staff Only"}
        new_audience_label = st.selectbox("Who can book?", list(audience_rev.values()),
                                           index=list(audience_rev.keys()).index(r["audience"] or "any"),
                                           key=f"e_aud_{r['id']}")
        new_audience = {v: k for k, v in audience_rev.items()}[new_audience_label]

        gender_options = ["any", "Female", "Male"]
        new_gender = st.selectbox("Restrict to gender (optional)", gender_options,
                                   index=gender_options.index(r.get("gender_filter") or "any"),
                                   key=f"e_gender_{r['id']}")
        new_about = st.text_area("Note for riders", value=r.get("about") or "", key=f"e_about_{r['id']}")

        b1, b2 = st.columns(2)
        with b1:
            if st.button("💾 Save changes", key=f"save_{r['id']}", type="primary", use_container_width=True):
                update_ride(
                    r["id"], new_date.isoformat(), new_time.strftime("%H:%M"), int(new_seats),
                    int(new_price), new_about.strip(), new_audience, new_gender,
                )
                st.session_state.editing_ride = None
                st.toast("Ride updated.")
                st.rerun()
        with b2:
            if st.button("Cancel editing", key=f"stop_edit_{r['id']}", use_container_width=True):
                st.session_state.editing_ride = None
                st.rerun()


def render_chat(ride_id, ride_driver_email):
    """A simple message thread tied to one ride — usable before a rider
    books (to ask questions) and after (to coordinate pickup etc.)."""
    u = st.session_state.user
    st.markdown("#### 💬 Messages")
    msgs = get_messages(ride_id)
    if not msgs:
        st.caption("No messages yet — say hello 👋")
    else:
        for m in msgs[-25:]:
            who = "You" if m["sender_email"] == u["email"] else m["sender_name"]
            tag = " (driver)" if m["sender_email"] == ride_driver_email else ""
            st.markdown(f"**{who}{tag}:** {m['body']}")
    with st.form(f"chat_form_{ride_id}", clear_on_submit=True):
        body = st.text_input("Type a message", label_visibility="collapsed", placeholder="Type a message…")
        sent = st.form_submit_button("Send")
    if sent and body.strip():
        send_message(ride_id, u["name"], u["email"], body)
        st.rerun()


# =========================================================================
# PAGES
# =========================================================================
def page_home():
    u = st.session_state.user
    bookings_all = my_bookings(u["email"])
    upcoming = [b for b in bookings_all if b["status"] == "upcoming"]
    offered_all = my_offered_rides(u["email"])
    completed_rides = len(bookings_all) + len(offered_all)
    co2_kg = round(completed_rides * 2.1, 1)  # rough estimate: ~2.1kg CO2 avoided per shared trip

    st.markdown(f"""
    <div class="hero">
      <div class="badge">M</div>
      <h1>Hey, {u['name'].split(' ')[0]} 👋</h1>
      <p>Where are we headed today?</p>
      <div class="stat-row">
        <div class="stat-chip"><div class="val">{completed_rides}</div><div class="lbl">Rides Done</div></div>
        <div class="stat-chip"><div class="val">4.8★</div><div class="lbl">Your Rating</div></div>
        <div class="stat-chip"><div class="val">{co2_kg}kg</div><div class="lbl">CO₂ Saved</div></div>
      </div>
    </div>
    """, unsafe_allow_html=True)

    q1, q2, q3, q4, q5 = st.columns(5)
    with q1:
        if st.button("🔎\nFind", key="qi_find", use_container_width=True):
            navigate("find_ride")
    with q2:
        if st.button("🚗\nOffer", key="qi_offer", use_container_width=True):
            navigate("offer_ride")
    with q3:
        if st.button("📖\nBookings", key="qi_bookings", use_container_width=True):
            navigate("bookings")
    with q4:
        if st.button("📍\nLive", key="qi_live", use_container_width=True):
            navigate("live_tracking")
    with q5:
        if st.button("💬\nMessages", key="qi_messages", use_container_width=True):
            navigate("messages")
    st.write("")

    st.markdown("**Your upcoming bookings**")
    if not upcoming:
        st.info("No upcoming rides booked yet.")
    else:
        for b in upcoming[:3]:
            st.markdown(
                f"- **{b['from_loc']} → {b['to_loc']}** with {b['driver_name']} "
                f"on {b['ride_date']} at {b['ride_time']} · ₹{b['price']}/seat · {b['seats']} seat(s)"
            )

    st.markdown("**Rides you're offering**")
    offered = offered_all[:3]
    if not offered:
        st.info("You haven't published any rides yet.")
    else:
        for r in offered:
            st.markdown(
                f"- **{r['from_loc']} → {r['to_loc']}** on {r['ride_date']} at {r['ride_time']} · "
                f"{r['seats_left']}/{r['seats_total']} seats left"
            )


def page_find_ride():
    st.markdown("## 🧍 Find a Ride")
    u = st.session_state.user

    if st.session_state.viewing_ride:
        ride = get_ride(st.session_state.viewing_ride)
        if ride:
            render_ride_detail(ride)
            return
        else:
            st.session_state.viewing_ride = None

    with st.form("search_form"):
        c1, c2 = st.columns(2)
        with c1:
            from_loc = st.text_input("Pickup", value="MIET Campus, Jammu")
        with c2:
            to_loc = st.text_input("Destination", placeholder="e.g. Jammu Railway Station")
        searched = st.form_submit_button("Search rides", use_container_width=True, type="primary")

    if st.button("🔄 Refresh (see rides just published on other devices)"):
        st.rerun()

    from_filter = from_loc if searched and from_loc.strip() else None
    to_filter = to_loc if searched and to_loc.strip() else None

    if searched and not (from_loc.lower().find("miet") >= 0 or to_loc.lower().find("miet") >= 0):
        st.warning("⚠️ Either pickup or destination must be MIET Campus.")

    rides = list_rides(from_filter=from_filter, to_filter=to_filter)

    if not rides:
        st.info("No rides found. Try a different search, or offer one yourself!")
        return

    # AI-recommended ordering: highest match score first
    rides_scored = sorted(
        rides, key=lambda rr: ai_match_score(rr, u, from_filter, to_filter)[0], reverse=True
    )
    st.caption("🤖 Sorted by AI match score — best fit for you first.")
    for r in rides_scored:
        render_ride_card(r, search_from=from_filter, search_to=to_filter)


def render_ride_detail(r):
    if st.button("← Back to list"):
        st.session_state.viewing_ride = None
        st.rerun()
    st.markdown(f"### {r['driver_name']}")
    st.caption(r["about"] or "Verified MIET community member.")
    c1, c2, c3 = st.columns(3)
    c1.metric("Departure", r["ride_time"])
    c2.metric("Price / seat", f"₹{r['price']}")
    c3.metric("Seats left", f"{r['seats_left']}/{r['seats_total']}")
    st.markdown(f"**Route:** 📍 {r['from_loc']} → {r['to_loc']}")
    st.markdown(f"**Date:** {r['ride_date']}")
    st.markdown(f"**Vehicle:** {r['vehicle']} {('· ' + r['plate']) if r['plate'] else ''}")
    pills = _driver_info_pills(r) + _restriction_pills(r)
    if pills:
        st.markdown(pills, unsafe_allow_html=True)

    u = st.session_state.user
    issues = rider_eligibility_issues(r, u)
    if issues:
        st.warning("You're not eligible to book this ride — it's " + "; ".join(issues) + ".")
    seats_wanted = st.number_input("Seats to book", min_value=1, max_value=max(1, r["seats_left"]), value=1)
    if st.button("Book this ride", type="primary", disabled=(r["seats_left"] <= 0 or bool(issues))):
        ok = book_ride(r["id"], u["name"], u["email"], int(seats_wanted))
        if ok:
            st.toast(f"Booked {seats_wanted} seat(s) with {r['driver_name']}!")
            st.session_state.viewing_ride = None
            navigate("bookings")
        else:
            st.error("Not enough seats left.")

    st.divider()
    render_chat(r["id"], r["driver_email"])


def _location_picker(label, key_prefix, default_label):
    """Preset dropdown of common MIET-area locations (instant, no API key
    needed) + a manual box if the place isn't listed. Swap this for real
    Google Places Autocomplete once a Maps API key is wired in (see README)."""
    options = list(LOCATION_PRESETS.keys())
    default_index = options.index(default_label) if default_label in options else 0
    choice = st.selectbox(label, options, index=default_index, key=f"{key_prefix}_choice")
    if choice == "Other (type manually)":
        return st.text_input(f"{label} — full address", key=f"{key_prefix}_custom").strip()
    return choice


def page_offer_ride():
    st.markdown("## 🚗 Offer a Ride")
    u = st.session_state.user
    st.caption("Your name below is shown to every rider — on every device — exactly as you type it.")

    driver_name = st.text_input("Your name (shown to riders)", value=u["name"], key="offer_driver_name")

    st.markdown("#### Route")
    c1, c2 = st.columns(2)
    with c1:
        from_loc = _location_picker("Pickup", "offer_from", "MIET Campus, Jammu")
    with c2:
        to_loc = _location_picker("Destination", "offer_to", "Jammu Railway Station")

    # ---- auto distance, instantly, when the route changes; still editable ----
    route_key = (from_loc, to_loc)
    if st.session_state.get("offer_route_key") != route_key:
        st.session_state.offer_route_key = route_key
        known = None
        for name_, km in LOCATION_PRESETS.items():
            if km and (name_ == from_loc or name_ == to_loc):
                known = km
                break
        st.session_state.offer_distance = float(known) if known else 6.0

    c3, c4 = st.columns(2)
    with c3:
        distance = st.number_input("Distance (km) — auto-filled, editable", min_value=0.5,
                                    step=0.5, key="offer_distance")
    with c4:
        # ---- auto ETA, instantly, when distance changes; still editable ----
        if st.session_state.get("offer_eta_for_distance") != distance:
            st.session_state.offer_eta_for_distance = distance
            st.session_state.offer_eta = max(5, round((distance / 25) * 60))
        eta = st.number_input("ETA (minutes) — auto-filled, editable", min_value=5,
                               max_value=180, step=5, key="offer_eta")

    st.markdown("#### When")
    c5, c6 = st.columns(2)
    with c5:
        ride_date = st.date_input("Date", value=date.today(), min_value=date.today())
    with c6:
        ride_time = st.time_input("Departure time")

    st.markdown("#### Seats")
    seats = st.slider("Seats available", 1, 6, 3, key="offer_seats")

    st.markdown("#### Fare")
    fare_type = st.radio("Fare type", ["Flat amount", "Split fuel / running cost"],
                          horizontal=True, key="offer_fare_type")

    if fare_type == "Flat amount":
        price_per_seat = st.number_input("Price per seat (₹)", min_value=0, value=40, step=5, key="offer_flat_price")
        ftype = "flat"
        st.markdown(f'<div class="fare-preview">💰 ₹{int(price_per_seat)} per seat</div>', unsafe_allow_html=True)
    else:
        vehicle_type = st.selectbox("Vehicle type", list(VEHICLE_MILEAGE.keys()), key="offer_vehicle_type")
        # ---- immediately swap in the right fields when vehicle type changes ----
        if st.session_state.get("offer_vehicle_type_prev") != vehicle_type:
            st.session_state.offer_vehicle_type_prev = vehicle_type
            st.session_state.offer_mileage = VEHICLE_MILEAGE[vehicle_type]

        is_ev = vehicle_type == "Electric Vehicle (EV)"
        if is_ev:
            cost_per_km = st.number_input("Electricity cost (₹ per km)", min_value=0.0,
                                           value=1.0, step=0.5, key="offer_ev_cost")
            total_cost = cost_per_km * distance
        else:
            cc1, cc2 = st.columns(2)
            with cc1:
                fuel_price = st.number_input("Fuel price (₹/L)", min_value=1.0, value=100.0,
                                              step=1.0, key="offer_fuel_price")
            with cc2:
                mileage = st.number_input("Mileage (km/L)", min_value=1.0, step=1.0, key="offer_mileage")
            total_cost = (distance / mileage) * fuel_price if mileage else 0

        price_per_seat = round(total_cost / (seats + 1))
        ftype = "share"
        st.markdown(
            f'<div class="fare-preview">💰 ₹{price_per_seat} per seat '
            f'(trip total ≈ ₹{round(total_cost)}, split between you + {seats} seat(s))</div>',
            unsafe_allow_html=True,
        )

    st.markdown("#### Vehicle & audience")
    vc1, vc2 = st.columns(2)
    with vc1:
        vehicle_name = st.text_input("Vehicle name", placeholder="e.g. Maruti Swift", key="offer_vehicle_name")
    with vc2:
        plate = st.text_input("Plate number (optional)", placeholder="JK02AB1234", key="offer_plate")

    audience = st.selectbox(
        "Who can book this ride?",
        ["Anyone", "Students Only", "Teachers Only", "Other Staff Only"],
        key="offer_audience",
    )

    st.caption(
        f"Shown to riders as info: 🎓 {u['dept']} Dept · {u['gender']}"
        + (f" · {u['semester']} sem" if u.get("semester") and not u["semester"].startswith("N/A") else "")
    )
    gender_choice = st.selectbox(
        "Restrict this ride to a specific gender (optional)", ["Any", "Female", "Male"],
        key="offer_gender_filter",
    )

    about = st.text_area("A short note for riders (optional)",
                          placeholder="e.g. I drive daily, punctual, AC car.", key="offer_about")

    if st.button("Publish ride", type="primary", use_container_width=True):
        if not driver_name.strip():
            st.error("Please enter your name.")
            return
        if not from_loc or not to_loc:
            st.error("Please enter pickup and destination.")
            return
        if "miet" not in from_loc.lower() and "miet" not in to_loc.lower():
            st.error("⚠️ Either pickup or destination must be MIET Campus.")
            return

        audience_key = {"Anyone": "any", "Students Only": "student",
                         "Teachers Only": "teacher", "Other Staff Only": "staff"}[audience]
        gender_filter = "any" if gender_choice == "Any" else gender_choice

        rid = publish_ride(
            driver_name=driver_name.strip(),
            driver_email=u["email"],
            from_loc=from_loc,
            to_loc=to_loc,
            ride_date=ride_date.isoformat(),
            ride_time=ride_time.strftime("%H:%M"),
            eta_minutes=int(eta),
            price=int(price_per_seat),
            fare_type=ftype,
            seats=seats,
            vehicle=vehicle_name.strip() or "Not specified",
            plate=plate.strip(),
            audience=audience_key,
            gender_filter=gender_filter,
            driver_dept=u["dept"],
            driver_gender=u["gender"],
            driver_semester=u.get("semester"),
            about=(about.strip() or f"Published by {driver_name.strip()}."),
        )
        st.success(
            f"✅ Ride published as **{driver_name.strip()}** at ₹{int(price_per_seat)}/seat — "
            "it's now visible to every rider searching, on any device. "
            "You can edit or cancel it anytime from **My Bookings → Rides I'm offering**."
        )
        st.balloons()


def page_bookings():
    st.markdown("## 📖 My Bookings")
    u = st.session_state.user
    tab1, tab2 = st.tabs(["Rides I'm riding", "Rides I'm offering"])

    with tab1:
        bookings = my_bookings(u["email"])
        if not bookings:
            st.info("You haven't booked any rides yet.")
        for b in bookings:
            st.markdown(
                f"""<div class="ride-card">
                <div class="driver-name">{b['from_loc']} → {b['to_loc']}</div>
                <div class="ride-meta">Driver: {b['driver_name']} · {b['ride_date']} at {b['ride_time']} · {b['seats']} seat(s)</div>
                <div class="route-line">₹{b['price']}/seat · {b['vehicle']}</div>
                <span class="pill pill-green">{b['status'].title()}</span>
                </div>""",
                unsafe_allow_html=True,
            )
            bc1, bc2 = st.columns(2)
            with bc1:
                if st.button("💬 Message driver", key=f"msg_booking_{b['id']}", use_container_width=True):
                    st.session_state.viewing_ride = b["ride_id"]
                    navigate("find_ride")
            with bc2:
                if st.button("📍 Track live", key=f"track_booking_{b['id']}", use_container_width=True):
                    st.session_state.tracking_ride = b["ride_id"]
                    navigate("live_tracking")

    with tab2:
        offered = my_offered_rides(u["email"])
        if not offered:
            st.info("You haven't published any rides yet.")
        for r in offered:
            render_my_ride_card(r)


def page_messages():
    st.markdown("## 💬 Messages")
    u = st.session_state.user
    driver_ids = {r["id"] for r in my_offered_rides(u["email"])}
    booked_ids = {b["ride_id"] for b in my_bookings(u["email"])}
    messaged_ids = ride_ids_messaged_by(u["email"])
    all_ids = driver_ids | booked_ids | messaged_ids

    rides = [get_ride(rid) for rid in all_ids]
    rides = [r for r in rides if r]
    if not rides:
        st.info("No conversations yet. Message a driver from a ride's details page, "
                 "or wait for riders to message you about a ride you've offered.")
        return

    rides.sort(key=lambda x: x["created_at"], reverse=True)
    for r in rides:
        role_tag = "You're the driver" if r["driver_email"] == u["email"] else f"Driver: {r['driver_name']}"
        with st.expander(f"📍 {r['from_loc']} → {r['to_loc']} · {r['ride_date']} · {role_tag}"):
            render_chat(r["id"], r["driver_email"])


def page_notifications():
    st.markdown("## 🔔 Notifications")
    u = st.session_state.user
    notes = get_notifications(u["email"])
    if not notes:
        st.info("No notifications yet. You'll be notified here when someone books your ride or messages you.")
        return

    if st.button("Mark all as read"):
        mark_notifications_read(u["email"])
        st.rerun()

    for n in notes:
        unread_style = "border-left:4px solid " + GOLD + ";" if not n["is_read"] else ""
        st.markdown(
            f"""<div class="ride-card" style="{unread_style}">
              <div style="font-size:13.5px;">{n['body']}</div>
              <div class="ride-meta">{n['created_at'][:16].replace('T', ' ')}</div>
            </div>""",
            unsafe_allow_html=True,
        )
        if n["ride_id"] and st.button("View ride", key=f"note_view_{n['id']}"):
            st.session_state.viewing_ride = n["ride_id"]
            navigate("find_ride")
    mark_notifications_read(u["email"])


def page_profile():
    u = st.session_state.user
    st.markdown(f"""
    <div style="display:flex;flex-direction:column;align-items:center;padding:10px 0 20px;text-align:center;">
      <div class="avatar" style="width:78px;height:78px;font-size:26px;">{initials_of(u['name'])}</div>
      <div style="font-size:17px;font-weight:700;margin-top:10px;color:{NAVY};font-family:'Poppins',sans-serif;">{u['name']}</div>
      <div style="font-size:12px;color:#8087A0;margin-top:2px;">{u['email']}</div>
    </div>
    """, unsafe_allow_html=True)

    rows = [
        ("🎓", "Department", u["dept"]),
        ("⚧", "Gender", u["gender"]),
        ("🎂", "Age", str(u["age"])),
        ("📚", "Semester", u.get("semester") or "N/A"),
        ("🧭", "Preferred role", u["role"].title()),
    ]
    st.markdown('<div class="ride-card">', unsafe_allow_html=True)
    for icon, label, value in rows:
        st.markdown(
            f"""<div class="menu-item">
              <div class="mi-ic">{icon}</div>
              <div><div class="mi-lbl">{label}</div><div class="mi-val">{value}</div></div>
            </div>""",
            unsafe_allow_html=True,
        )
    st.markdown('</div>', unsafe_allow_html=True)

    st.write("")
    offered = my_offered_rides(u["email"])
    bookings = my_bookings(u["email"])
    c1, c2 = st.columns(2)
    c1.metric("Rides offered", len(offered))
    c2.metric("Rides booked", len(bookings))

    st.write("")
    if not st.session_state.get("editing_profile"):
        if st.button("✏️ Edit profile", use_container_width=True):
            st.session_state.editing_profile = True
            st.rerun()
    else:
        with st.container(border=True):
            st.markdown("**Edit profile**")
            new_name = st.text_input("Full name", value=u["name"], key="ep_name")
            new_category = st.selectbox("I am a", CATEGORIES,
                                         index=CATEGORIES.index(u.get("category") or "Student")
                                         if (u.get("category") or "Student") in CATEGORIES else 0,
                                         key="ep_category")
            c1, c2, c3 = st.columns(3)
            with c1:
                new_dept = st.selectbox("Department", DEPTS, index=DEPTS.index(u["dept"]) if u["dept"] in DEPTS else 0, key="ep_dept")
            with c2:
                new_gender = st.selectbox("Gender", ["Female", "Male", "Other"],
                                           index=["Female", "Male", "Other"].index(u["gender"]) if u["gender"] in ["Female", "Male", "Other"] else 0,
                                           key="ep_gender")
            with c3:
                new_age = st.number_input("Age", min_value=16, max_value=80, value=u["age"], key="ep_age")
            new_semester = st.selectbox("Semester", SEMESTERS,
                                         index=SEMESTERS.index(u["semester"]) if u.get("semester") in SEMESTERS else 0,
                                         key="ep_semester")
            b1, b2 = st.columns(2)
            with b1:
                if st.button("💾 Save", type="primary", use_container_width=True, key="ep_save"):
                    update_user(u["email"], new_name.strip(), new_dept, new_gender, int(new_age),
                                new_semester, new_category)
                    st.session_state.user = get_user(u["email"])
                    st.session_state.editing_profile = False
                    st.toast("Profile updated.")
                    st.rerun()
            with b2:
                if st.button("Cancel", use_container_width=True, key="ep_cancel"):
                    st.session_state.editing_profile = False
                    st.rerun()


def page_live_tracking():
    st.markdown("## 📍 Live Tracking")
    u = st.session_state.user

    candidates = []
    for b in my_bookings(u["email"]):
        if b["status"] == "upcoming":
            candidates.append((b["ride_id"],
                                f"{b['from_loc']} → {b['to_loc']} · {b['ride_date']} {b['ride_time']} "
                                f"(riding with {b['driver_name']})"))
    for r in my_offered_rides(u["email"]):
        if r["status"] == "active":
            candidates.append((r["id"],
                                f"{r['from_loc']} → {r['to_loc']} · {r['ride_date']} {r['ride_time']} "
                                f"(you're driving)"))
    # de-dupe while preserving order
    seen = set()
    candidates = [c for c in candidates if not (c[0] in seen or seen.add(c[0]))]

    if not candidates:
        st.info("You don't have any upcoming rides to track yet. Book a ride or offer one first, "
                 "then come back here to share or follow a live location.")
        return

    ids = [c[0] for c in candidates]
    labels = [c[1] for c in candidates]
    default_index = ids.index(st.session_state.tracking_ride) if st.session_state.tracking_ride in ids else 0
    chosen_label = st.selectbox("Select a ride to track", labels, index=default_index)
    ride_id = ids[labels.index(chosen_label)]
    st.session_state.tracking_ride = ride_id

    ride = get_ride(ride_id)
    if not ride:
        st.error("This ride no longer exists.")
        return

    is_driver = ride["driver_email"] == u["email"]

    st.markdown(
        f"""<div class="ride-card">
          <div class="driver-name">📍 {ride['from_loc']} → {ride['to_loc']}</div>
          <div class="ride-meta">{ride['ride_date']} at {ride['ride_time']} · Driver: {ride['driver_name']} · {ride['vehicle']}</div>
        </div>""",
        unsafe_allow_html=True,
    )

    if is_driver:
        st.markdown("#### 📡 Share your live location")
        if not GEO_AVAILABLE:
            st.warning(
                "Live location sharing needs the **streamlit-js-eval** package. "
                "Add `streamlit-js-eval` to `requirements.txt` and redeploy to enable this button."
            )
        else:
            if st.button("Share my live location now", type="primary", use_container_width=True):
                loc = get_geolocation()
                if loc and loc.get("coords"):
                    lat = loc["coords"]["latitude"]
                    lng = loc["coords"]["longitude"]
                    update_driver_location(ride_id, lat, lng)
                    st.toast("📍 Location shared — your riders can now see it!")
                    st.rerun()
                else:
                    st.info("Requesting location permission from your browser — please allow access, "
                             "then tap the button again if nothing updates.")
            st.caption("Riders following this ride will see your live position and an estimated arrival time. "
                        "Tap the button again anytime along the trip to refresh your position.")

    st.divider()
    if ride.get("driver_lat") and ride.get("driver_lng"):
        updated = (ride.get("driver_loc_updated_at") or "")[:16].replace("T", " ")
        st.markdown(f'<span class="live-dot"></span>**Live** — last updated {updated} UTC', unsafe_allow_html=True)

        dest_coords = guess_coords(ride["to_loc"])
        if dest_coords:
            dist = haversine_km(ride["driver_lat"], ride["driver_lng"], dest_coords[0], dest_coords[1])
            eta = eta_minutes_for_km(dist)
            c1, c2 = st.columns(2)
            c1.metric("Distance to destination", f"{dist:.1f} km")
            c2.metric("ETA", f"{eta} min")

        map_df = pd.DataFrame([{"lat": ride["driver_lat"], "lon": ride["driver_lng"]}])
        st.map(map_df, size=80, color="#0B1657")

        if st.button("🔄 Refresh"):
            st.rerun()
    else:
        st.info(
            "You haven't shared your live location yet — use the button above once you're on the way."
            if is_driver else
            "The driver hasn't shared a live location yet for this ride. Check back closer to departure time, "
            "or message them below."
        )

    st.divider()
    render_chat(ride_id, ride["driver_email"])


# =========================================================================
# ROUTER
# =========================================================================
if not st.session_state.user:
    render_auth()
else:
    render_sidebar()
    render_app_banner(subtitle="Smarter, Greener and Safer Daily Commute for MIET Community")
    render_pill_nav()
    page = st.session_state.page
    if page == "home":
        page_home()
    elif page == "find_ride":
        page_find_ride()
    elif page == "offer_ride":
        page_offer_ride()
    elif page == "bookings":
        page_bookings()
    elif page == "live_tracking":
        page_live_tracking()
    elif page == "messages":
        page_messages()
    elif page == "notifications":
        page_notifications()
    elif page == "profile":
        page_profile()
    else:
        page_home()
