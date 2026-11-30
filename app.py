from gevent import monkey
monkey.patch_all()

import os
import time
import math
import sqlite3
import hashlib
from datetime import datetime, timezone, timedelta
from functools import wraps

import requests
from flask import Flask, render_template, request, redirect, url_for, session, jsonify
from flask_socketio import SocketIO, emit, join_room

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "vitalsync-cloud-secret-key-2026")

socketio = SocketIO(app, async_mode="gevent", cors_allowed_origins="*")

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    return datetime.now(IST)


DB_PATH = os.environ.get("SQLITE_DB_PATH", "vitalsync.db")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "").strip()

HR_LOW_CRIT = 50
HR_HIGH_CRIT = 120
SPO2_LOW_CRIT = 92
ALERT_COOLDOWN_SEC = 10

MEMORY_USERS = {}
MEMORY_ALERT_CONFIGS = {}
SESSION_STATES = {}


def hash_pw(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def init_db():
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS doctors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL,
                specialty TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()
    except Exception as e:
        print("DB init note:", e)


init_db()


def save_user_record(email: str, password: str, full_name: str = "Clinical User", specialty: str = "Personal Health & Telemetry"):
    email_norm = email.strip().lower()
    pw_hash = hash_pw(password)
    record = {
        "email": email_norm,
        "password_hash": pw_hash,
        "full_name": full_name.strip() or "Clinical User",
        "specialty": specialty.strip() or "Personal Health & Telemetry",
    }
    MEMORY_USERS[email_norm] = record
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO doctors (email, password_hash, full_name, specialty, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                password_hash = excluded.password_hash,
                full_name = excluded.full_name,
                specialty = excluded.specialty
        """, (email_norm, pw_hash, record["full_name"], record["specialty"], now_ist().isoformat()))
        conn.commit()
        conn.close()
    except Exception as e:
        print("DB save note:", e)
    return record


def get_user_record(email: str):
    email_norm = (email or "").strip().lower()
    if not email_norm:
        return None
    if email_norm in MEMORY_USERS:
        return MEMORY_USERS[email_norm]
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT email, password_hash, full_name, specialty FROM doctors WHERE email = ?", (email_norm,))
        row = cur.fetchone()
        conn.close()
        if row:
            rec = {"email": row[0], "password_hash": row[1], "full_name": row[2], "specialty": row[3]}
            MEMORY_USERS[email_norm] = rec
            return rec
    except Exception as e:
        print("DB read note:", e)
    return None


def default_vitals_state():
    return {
        "timestamp": now_ist().strftime("%I:%M:%S %p"),
        "heart_rate": 0,
        "spo2": 0,
        "steps": 0,
        "calories": 0,
        "distance": 0.0,
        "battery": None,
        "charging": False,
        "bp_sys": None,
        "bp_dia": None,
        "temperature": None,
        "glucose": None,
        "lat": None,
        "lng": None,
        "source": "Standby",
        "device_name": "Not Connected",
        "alert_level": "NORMAL",
        "alert_message": "All vitals within safe clinical range (HR 60-100 BPM, SpO2 >= 95%).",
    }


def get_session_bucket(email: str):
    key = (email or "guest").strip().lower()
    if key not in SESSION_STATES:
        SESSION_STATES[key] = {
            "vitals": default_vitals_state(),
            "packets_streamed": 0,
            "last_purge": "Never",
            "last_alert_ts": 0.0,
            "alert_config": {
                "patient_name": "Patient #01",
                "email": key if "@" in key else "",
                "alerts_enabled": True,
                "alert_history": [],
            },
        }
    if key in MEMORY_ALERT_CONFIGS:
        SESSION_STATES[key]["alert_config"] = MEMORY_ALERT_CONFIGS[key]
    return SESSION_STATES[key]


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_email" not in session:
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated


@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "VitalSync Cloud",
        "short_name": "VitalSync",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#070d19",
        "theme_color": "#0b1120",
        "icons": [
            {
                "src": "https://cdn-icons-png.flaticon.com/512/2966/2966327.png",
                "sizes": "512x512",
                "type": "image/png",
            }
        ],
    })


@app.route("/sensor-manifest.json")
def sensor_manifest():
    return jsonify({
        "name": "VitalSync Phone Hub",
        "short_name": "VitalSync Hub",
        "start_url": "/sensor",
        "scope": "/sensor",
        "display": "standalone",
        "background_color": "#070d19",
        "theme_color": "#0b1120",
        "icons": [
            {
                "src": "https://cdn-icons-png.flaticon.com/512/2966/2966327.png",
                "sizes": "512x512",
                "type": "image/png",
            }
        ],
    })


@app.route("/sw.js")
def service_worker():
    js = """
    self.addEventListener('install', (e) => { self.skipWaiting(); });
    self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
    self.addEventListener('fetch', (e) => {});
    """
    return js, 200, {"Content-Type": "application/javascript"}


@app.route("/login", methods=["GET", "POST"])
def login_page():
    error = None
    if request.method == "POST":
        mode = request.form.get("mode", "login")
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        full_name = (request.form.get("full_name") or "Clinical User").strip()
        specialty = (request.form.get("specialty") or "Personal Health & Telemetry").strip()

        if not email or not password:
            error = "Please enter both email and password."
        elif mode == "register":
            save_user_record(email, password, full_name, specialty)
            session["user_email"] = email
            session.permanent = True
            get_session_bucket(email)
            return redirect(url_for("dashboard"))
        else:
            existing = get_user_record(email)
            if existing and existing["password_hash"] == hash_pw(password):
                session["user_email"] = email
                session.permanent = True
                get_session_bucket(email)
                return redirect(url_for("dashboard"))
            elif not existing:
                save_user_record(email, password, full_name, specialty)
                session["user_email"] = email
                session.permanent = True
                get_session_bucket(email)
                return redirect(url_for("dashboard"))
            else:
                error = "Invalid password for this email."

    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    email = session.pop("user_email", None)
    if email and email in SESSION_STATES:
        SESSION_STATES[email]["vitals"] = default_vitals_state()
        socketio.emit("vitals_update", SESSION_STATES[email]["vitals"], to=email)
    return redirect(url_for("login_page"))


@app.route("/")
@login_required
def dashboard():
    email = session["user_email"]
    rec = get_user_record(email) or {
        "email": email,
        "full_name": "Clinical User",
        "specialty": "Personal Health & Telemetry",
    }
    return render_template("dashboard.html", doctor=rec)


@app.route("/sensor")
@login_required
def sensor():
    email = session["user_email"]
    rec = get_user_record(email) or {
        "email": email,
        "full_name": "Clinical User",
        "specialty": "Personal Health & Telemetry",
    }
    return render_template("sensor.html", doctor=rec)


def send_brevo_email(to_email: str, subject: str, html_body: str) -> str:
    if not to_email:
        return "Skipped (No Email Set)"
    if not BREVO_API_KEY or not SENDER_EMAIL:
        return "Simulated (Set BREVO_API_KEY & SENDER_EMAIL on Render)"
    try:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "accept": "application/json",
                "api-key": BREVO_API_KEY,
                "content-type": "application/json",
            },
            json={
                "sender": {"name": "VitalSync Cloud Alert", "email": SENDER_EMAIL},
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": html_body,
            },
            timeout=10,
        )
        if resp.status_code in (200, 201, 202):
            return f"Sent via Brevo ({to_email})"
        return f"Brevo Error ({resp.status_code})"
    except Exception as e:
        return f"Email Failed ({str(e)[:45]})"


def trigger_emergency_alert(email: str, bucket, reason: str, hr: int, spo2: int):
    now = time.time()
    if now - bucket["last_alert_ts"] < ALERT_COOLDOWN_SEC:
        return
    bucket["last_alert_ts"] = now

    cfg = bucket["alert_config"]
    patient = cfg.get("patient_name") or "Patient #01"
    to_email = (cfg.get("email") or "").strip()
    ts = now_ist().strftime("%I:%M:%S %p IST")

    subject = f"🚨 VitalSync Alert: {reason} ({patient})"
    html = f"""
    <div style="font-family: Arial, sans-serif; padding: 16px; border: 2px solid #e11d48; border-radius: 10px;">
      <h2 style="color: #e11d48; margin-top: 0;">🚨 VitalSync Clinical Health Alert</h2>
      <p><strong>Patient:</strong> {patient}</p>
      <p><strong>Alert Reason:</strong> {reason}</p>
      <p><strong>Heart Rate:</strong> {hr} BPM | <strong>SpO2:</strong> {spo2}%</p>
      <p><strong>Timestamp:</strong> {ts}</p>
    </div>
    """
    email_status = send_brevo_email(to_email, subject, html)

    entry = {
        "time": ts,
        "reason": reason,
        "hr": hr,
        "spo2": spo2,
        "email_status": email_status,
    }
    cfg.setdefault("alert_history", []).insert(0, entry)
    cfg["alert_history"] = cfg["alert_history"][:25]
    MEMORY_ALERT_CONFIGS[email] = cfg

    socketio.emit("emergency_alert_triggered", entry, to=email)


def evaluate_vitals_and_alert(email: str, bucket, v: dict):
    hr = int(v.get("heart_rate") or 0)
    spo2 = int(v.get("spo2") or 0)

    reasons = []
    if hr > 0 and hr < HR_LOW_CRIT:
        reasons.append(f"Critical Low Heart Rate ({hr} BPM < {HR_LOW_CRIT})")
    elif hr > HR_HIGH_CRIT:
        reasons.append(f"Critical High Heart Rate ({hr} BPM > {HR_HIGH_CRIT})")

    if spo2 > 0 and spo2 < SPO2_LOW_CRIT:
        reasons.append(f"Critical Low Blood Oxygen ({spo2}% < {SPO2_LOW_CRIT}%)")

    if reasons:
        v["alert_level"] = "CRITICAL"
        v["alert_message"] = " | ".join(reasons)
        trigger_emergency_alert(email, bucket, ", ".join(reasons), hr, spo2)
    elif (hr > 0 and (hr < 60 or hr > 100)) or (spo2 > 0 and spo2 < 95):
        v["alert_level"] = "WARNING"
        v["alert_message"] = f"Borderline vitals detected — HR: {hr} BPM, SpO2: {spo2}%."
    else:
        v["alert_level"] = "NORMAL"
        v["alert_message"] = "All vitals within safe clinical range (HR 60-100 BPM, SpO2 >= 95%)."


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


VERIFIED_KOLKATA_HOSPITALS = [
    {"name": "ILS Hospitals, Dum Dum", "type": "Multi-Speciality Emergency Hospital", "cat": "hospital", "address": "1, Mall Road, Dum Dum, Kolkata 700028", "lat": 22.6345, "lng": 88.4182, "phone": "+913340315001", "emergency": True},
    {"name": "Apollo Clinic (Jessore Road / Bangur)", "type": "Polyclinic & Doctors", "cat": "doctor", "address": "986/3, Jessore Road, Bangur Avenue, Kolkata 700055", "lat": 22.6078, "lng": 88.4065, "phone": "+919330003352", "emergency": False},
    {"name": "Charnock Hospital", "type": "Multi-Speciality & Critical Care", "cat": "hospital", "address": "BMC 195, Biswa Bangla Sarani, Teghoria, Kolkata 700052", "lat": 22.6164, "lng": 88.4368, "phone": "+913340500500", "emergency": True},
    {"name": "Tulip Nursing Home", "type": "24x7 Nursing Home & Emergency", "cat": "hospital", "address": "96, Rishi Bankim Chandra Rd, Gorabazar, Dum Dum, Kolkata 700028", "lat": 22.6215, "lng": 88.4095, "phone": "+913325299045", "emergency": True},
    {"name": "R.G. Kar Medical College & Hospital", "type": "Government Medical College & Trauma Center", "cat": "hospital", "address": "1, Khudiram Bose Sarani, Belgachia, Kolkata 700004", "lat": 22.6019, "lng": 88.3827, "phone": "+913325557656", "emergency": True},
    {"name": "Calcutta National Medical College & Hospital", "type": "Government Medical College Hospital", "cat": "hospital", "address": "32, Gorachand Road, Beniapukur, Kolkata 700014", "lat": 22.5484, "lng": 88.3746, "phone": "+919784614520", "emergency": True},
    {"name": "IPGMER & S.S.K.M. Hospital", "type": "Government Super-Speciality Hospital", "cat": "hospital", "address": "244, AJC Bose Road, Bhowanipore, Kolkata 700071", "lat": 22.5403, "lng": 88.3425, "phone": "+913322236026", "emergency": True},
]


def query_overpass_medical(lat: float, lng: float, radius_m: int, category: str):
    if category == "hospital":
        amenity_regex = "hospital"
    elif category == "doctor":
        amenity_regex = "clinic|doctors"
    elif category == "pharmacy":
        amenity_regex = "pharmacy"
    else:
        amenity_regex = "hospital|clinic|doctors|pharmacy"

    overpass_ql = f"""
    [out:json][timeout:18];
    (
      node["amenity"~"^{amenity_regex}$"](around:{radius_m},{lat},{lng});
      way["amenity"~"^{amenity_regex}$"](around:{radius_m},{lat},{lng});
    );
    out center 120;
    """

    endpoints = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]

    data = None
    for url in endpoints:
        try:
            resp = requests.post(url, data={"data": overpass_ql}, timeout=18)
            if resp.status_code == 200:
                data = resp.json()
                break
        except Exception:
            continue

    if not data or "elements" not in data:
        return None

    places = []
    seen = set()
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        name = (tags.get("name") or tags.get("name:en") or "").strip()
        if not name:
            continue

        p_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        p_lng = el.get("lon") or (el.get("center") or {}).get("lon")
        if p_lat is None or p_lng is None:
            continue

        dedup_key = (name.lower(), round(float(p_lat), 3), round(float(p_lng), 3))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        amenity = (tags.get("amenity") or "").lower()
        if amenity == "hospital":
            p_type, p_cat, is_emg = "Emergency Hospital", "hospital", True
        elif amenity == "clinic":
            p_type, p_cat, is_emg = "Clinic / Polyclinic", "doctor", tags.get("emergency") == "yes"
        elif amenity == "doctors":
            p_type, p_cat, is_emg = "Private Doctor", "doctor", tags.get("emergency") == "yes"
        else:
            p_type, p_cat, is_emg = "Private Medical Shop / Pharmacy", "pharmacy", False

        addr_parts = [
            tags.get("addr:full"),
            tags.get("addr:street"),
            tags.get("addr:suburb"),
            tags.get("addr:city"),
        ]
        address = ", ".join([a for a in addr_parts if a]) or "Live GPS Verified Location"
        phone = tags.get("phone") or tags.get("contact:phone") or ""
        dist = haversine_km(lat, lng, float(p_lat), float(p_lng))

        places.append({
            "name": name,
            "type": p_type,
            "cat": p_cat,
            "address": address,
            "lat": float(p_lat),
            "lng": float(p_lng),
            "phone": phone,
            "emergency": is_emg,
            "distance_km": dist,
        })

    places.sort(key=lambda x: x["distance_km"])
    return places[:75]


@app.route("/api/nearby-doctors")
@login_required
def api_nearby_doctors():
    mode = (request.args.get("mode") or "default").strip().lower()
    category = (request.args.get("category") or "all").strip().lower()
    try:
        lat = float(request.args.get("lat", 22.6200))
        lng = float(request.args.get("lng", 88.4150))
        radius_m = int(float(request.args.get("radius", 20000)))
    except Exception:
        lat, lng, radius_m = 22.6200, 88.4150, 20000

    radius_m = max(1000, min(radius_m, 25000))

    if mode == "live":
        live_places = query_overpass_medical(lat, lng, radius_m, category)
        if live_places is None:
            return jsonify({
                "ok": False,
                "error": "Live map server is busy right now. Please retry or use Default Emergency Directory.",
            })
        return jsonify({
            "ok": True,
            "mode": "live",
            "radius_km": round(radius_m / 1000.0, 1),
            "total_count": len(live_places),
            "places": live_places,
        })

    # Default priority emergency directory (Dum Dum / Kolkata)
    places = []
    for h in VERIFIED_KOLKATA_HOSPITALS:
        dist = haversine_km(lat, lng, h["lat"], h["lng"])
        places.append({**h, "distance_km": dist})

    places.sort(key=lambda x: x["distance_km"])
    return jsonify({
        "ok": True,
        "mode": "default",
        "total_count": len(places),
        "places": places,
    })


@app.route("/api/emergency-contact", methods=["GET", "POST"])
@login_required
def api_emergency_contact():
    email = session["user_email"]
    bucket = get_session_bucket(email)
    cfg = bucket["alert_config"]

    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        cfg["patient_name"] = (body.get("patient_name") or "Patient #01").strip()
        cfg["email"] = (body.get("email") or "").strip()
        cfg["alerts_enabled"] = bool(body.get("alerts_enabled", True))
        MEMORY_ALERT_CONFIGS[email] = cfg
        return jsonify({"ok": True, "config": cfg})

    return jsonify({"ok": True, "config": cfg})


@app.route("/api/test-alert", methods=["POST"])
@login_required
def api_test_alert():
    email = session["user_email"]
    bucket = get_session_bucket(email)
    bucket["last_alert_ts"] = 0.0
    v = bucket["vitals"]
    hr = int(v.get("heart_rate") or 128)
    spo2 = int(v.get("spo2") or 91)
    trigger_emergency_alert(email, bucket, "Manual Emergency Test Alert Triggered", hr, spo2)
    return jsonify({"ok": True})


@app.route("/api/purge-data", methods=["POST"])
@login_required
def api_purge_data():
    email = session["user_email"]
    bucket = get_session_bucket(email)
    bucket["vitals"] = default_vitals_state()
    bucket["packets_streamed"] = 0
    bucket["last_purge"] = now_ist().strftime("%I:%M:%S %p IST")
    socketio.emit("vitals_update", bucket["vitals"], to=email)
    socketio.emit("privacy_update", {
        "packets_streamed": bucket["packets_streamed"],
        "last_purge": bucket["last_purge"],
    }, to=email)
    return jsonify({"ok": True})


@socketio.on("connect")
def handle_connect():
    email = (session.get("user_email") or "guest").strip().lower()
    join_room(email)
    bucket = get_session_bucket(email)
    emit("vitals_update", bucket["vitals"])
    emit("privacy_update", {
        "packets_streamed": bucket["packets_streamed"],
        "last_purge": bucket["last_purge"],
    })


@socketio.on("sensor_data")
def handle_sensor_data(data):
    email = (session.get("user_email") or "guest").strip().lower()
    bucket = get_session_bucket(email)
    v = bucket["vitals"]

    if isinstance(data, dict):
        for field in ("heart_rate", "spo2", "steps", "calories", "distance", "battery", "charging", "bp_sys", "bp_dia", "temperature", "glucose", "lat", "lng", "source", "device_name"):
            if field in data:
                v[field] = data[field]

    v["timestamp"] = now_ist().strftime("%I:%M:%S %p")
    bucket["packets_streamed"] += 1

    evaluate_vitals_and_alert(email, bucket, v)

    socketio.emit("vitals_update", v, to=email)
    socketio.emit("privacy_update", {
        "packets_streamed": bucket["packets_streamed"],
        "last_purge": bucket["last_purge"],
    }, to=email)


@socketio.on("sensor_disconnected")
def handle_sensor_disconnected():
    email = (session.get("user_email") or "guest").strip().lower()
    bucket = get_session_bucket(email)
    bucket["vitals"] = default_vitals_state()
    socketio.emit("vitals_update", bucket["vitals"], to=email)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port)
