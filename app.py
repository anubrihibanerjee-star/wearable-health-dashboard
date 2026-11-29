from gevent import monkey
monkey.patch_all()
import os
import time
import sqlite3
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_from_directory
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "wearable-health-secure-secret-2026")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="gevent")

IST = timezone(timedelta(hours=5, minutes=30))
AUTH_DB = "doctors_auth.db"


# ==========================================
# 1. DOCTOR / USER AUTH DB (ZERO HEALTH DATA)
# ==========================================
def init_auth_db():
    conn = sqlite3.connect(AUTH_DB)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS doctors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            specialty TEXT DEFAULT 'General Physician',
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


init_auth_db()


# ==========================================
# 2. PER-USER ISOLATED RAM STATE (NO DATA MIXING)
# ==========================================
def default_vitals():
    return {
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
        "source": "Standby",
        "device_name": "Not Connected",
        "connected_devices": [],
        "lat": None,
        "lng": None,
        "status": "IDLE",
        "alert_level": "NORMAL",
        "alert_message": "Waiting for smartwatch or phone sensor connection...",
        "timestamp": "--:--:--"
    }


def create_user_bucket():
    return {
        "vitals": default_vitals(),
        "privacy": {
            "storage_mode": "Ephemeral RAM-Only (Zero Disk Retention)",
            "health_bytes_on_disk": 0,
            "packets_streamed": 0,
            "last_purge": "Never"
        },
        "emergency": {
            "patient_name": "Patient #01",
            "email": os.environ.get("DEFAULT_ALERT_EMAIL", ""),
            "phone": os.environ.get("DEFAULT_ALERT_PHONE", ""),
            "alerts_enabled": True,
            "cooldown_seconds": 300,
            "last_alert_ts": 0,
            "consecutive_critical": 0,
            "alert_history": []
        }
    }


# Keyed strictly by logged-in user email
user_buckets = {}
# Tracks which Socket.IO SID belongs to a /sensor bridge for instant wipe on close
active_sensor_sids = {}


def get_bucket(email):
    if email not in user_buckets:
        user_buckets[email] = create_user_bucket()
    return user_buckets[email]


def now_ist():
    return datetime.now(IST).strftime("%I:%M:%S %p")


# ==========================================
# 3. VERIFIED DUM DUM & NEARBY MEDICAL DIRECTORY
# ==========================================
VERIFIED_DUMDUM_DIRECTORY = [
    # 5+ Well-Known Private Hospitals & Specialist Clinics (Dum Dum & Nearby)
    {
        "name": "ILS Hospitals, Dum Dum (24x7 Multi-Specialty & Private Doctors)",
        "type": "Private Hospital",
        "address": "1, Mall Road, Near Nagerbazar Flyover, Dum Dum, Kolkata 700080",
        "phone": "03340315000",
        "emergency": True,
        "lat": 22.6177,
        "lng": 88.4144
    },
    {
        "name": "Apollo Clinic, Dum Dum (17+ Private Specialist Doctors)",
        "type": "Private Clinic & Doctors",
        "address": "986/3, Jessore Road, Opp. EMC Factory, Dum Dum, Kolkata 700055",
        "phone": "+919330003352",
        "emergency": False,
        "lat": 22.6122,
        "lng": 88.4106
    },
    {
        "name": "Charnock Hospital (24x7 Cardiac & Emergency Care)",
        "type": "Private Hospital",
        "address": "BMC195, Teghoria, Biswa Bangla Sarani, Kolkata 700157",
        "phone": "03340500500",
        "emergency": True,
        "lat": 22.6251,
        "lng": 88.4342
    },
    {
        "name": "Renaissance Hospital (Private Specialists & 24x7 Emergency)",
        "type": "Private Hospital",
        "address": "VIP Road, Dhalipara, Tegharia, Kolkata 700157",
        "phone": "03340144014",
        "emergency": True,
        "lat": 22.6238,
        "lng": 88.4328
    },
    {
        "name": "Spandan Hospital (Private Multi-Specialty & Doctors)",
        "type": "Private Hospital",
        "address": "VIP Road, Near Teghoria Bus Stop, Deshbandhunagar, Kolkata 700052",
        "phone": "03340586092",
        "emergency": True,
        "lat": 22.6213,
        "lng": 88.4310
    },
    {
        "name": "Zenith Super Specialist Hospital (Private Cardiac & Emergency)",
        "type": "Private Hospital",
        "address": "9/3 Feeder Road, Rathtala, Belghoria, Kolkata 700056",
        "phone": "03349499200",
        "emergency": True,
        "lat": 22.6562,
        "lng": 88.3777
    },
    # Government Medical Colleges & Municipal Hospitals (Dum Dum & Nearby)
    {
        "name": "Dum Dum Municipal Specialised Hospital (Govt / Municipal)",
        "type": "Govt Municipal Hospital",
        "address": "4, Hari Mohan Dutta Road, Dum Dum Cantonment, Kolkata 700028",
        "phone": "03325297216",
        "emergency": True,
        "lat": 22.6345,
        "lng": 88.4182
    },
    {
        "name": "R. G. Kar Medical College & Hospital (Govt Medical College)",
        "type": "Govt Medical College",
        "address": "1, Khudiram Bose Sarani, Shyambazar, Kolkata 700004",
        "phone": "03325557656",
        "emergency": True,
        "lat": 22.6046,
        "lng": 88.3782
    },
    {
        "name": "College of Medicine & Sagore Dutta Hospital (Govt Medical College)",
        "type": "Govt Medical College",
        "address": "Kamarhati, B.T. Road, Kolkata 700058",
        "phone": "03325834277",
        "emergency": True,
        "lat": 22.6746,
        "lng": 88.3736
    }
]


# ==========================================
# 4. CLINICAL RISK & AUTO EMAIL/SMS ALERTS
# ==========================================
def evaluate_clinical_risk(hr, spo2):
    issues = []
    critical = False
    warning = False

    if hr and hr > 0:
        if hr < 50:
            critical = True
            issues.append(f"Critical Low Heart Rate / Severe Bradycardia ({hr} BPM)")
        elif hr < 60:
            warning = True
            issues.append(f"Low Heart Rate Warning / Bradycardia ({hr} BPM)")
        elif hr > 120:
            critical = True
            issues.append(f"Critical High Heart Rate / Severe Tachycardia ({hr} BPM)")
        elif hr > 100:
            warning = True
            issues.append(f"High Heart Rate Warning / Tachycardia ({hr} BPM)")

    if spo2 and spo2 > 0:
        if spo2 < 92:
            critical = True
            issues.append(f"Critical Low Blood Oxygen / Hypoxemia (SpO2 {spo2}%)")
        elif spo2 < 95:
            warning = True
            issues.append(f"Low SpO2 Warning ({spo2}%)")

    if critical:
        return "CRITICAL", " | ".join(issues), True
    if warning:
        return "WARNING", " | ".join(issues), False
    return "NORMAL", "All vitals within normal clinical range", False


def dispatch_emergency_alerts(user_email, reason, hr, spo2, lat=None, lng=None, is_test=False):
    bucket = get_bucket(user_email)
    cfg = bucket["emergency"]
    email_to = cfg.get("email", "").strip()
    phone_to = cfg.get("phone", "").strip()
    patient = cfg.get("patient_name", "Patient")
    time_str = now_ist()
    dashboard_url = os.environ.get("RENDER_EXTERNAL_URL", "https://wearable-health-dashboard.onrender.com")

    maps_line = f"\nLocation: https://maps.google.com/?q={lat},{lng}" if (lat and lng) else ""
    prefix = "[TEST ALERT] " if is_test else "🚨 EMERGENCY HEALTH ALERT: "
    message_text = (
        f"{prefix}{reason}\n"
        f"Patient: {patient}\n"
        f"Heart Rate: {hr} BPM | SpO2: {spo2}%\n"
        f"Time: {time_str}{maps_line}\n"
        f"Live Monitor: {dashboard_url}"
    )

    email_status = "Skipped (No Email Set)"
    sms_status = "Skipped (No Phone Set)"

    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()
    sender_email = os.environ.get("SENDER_EMAIL", "").strip()
    if email_to:
        if brevo_key and sender_email:
            try:
                resp = requests.post(
                    "https://api.brevo.com/v3/smtp/email",
                    headers={
                        "accept": "application/json",
                        "api-key": brevo_key,
                        "content-type": "application/json"
                    },
                    json={
                        "sender": {"name": "VitalSync Health Monitor", "email": sender_email},
                        "to": [{"email": email_to}],
                        "subject": f"{prefix}{patient} — Vitals Risk Detected",
                        "textContent": message_text
                    },
                    timeout=10
                )
                email_status = "Sent via Brevo" if resp.status_code in (200, 201, 202) else f"API Error ({resp.status_code})"
            except Exception as e:
                email_status = f"Failed ({str(e)[:40]})"
        else:
            email_status = f"Simulated to {email_to} (Add BREVO_API_KEY on Render for live email)"

    tw_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    tw_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    tw_from = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    fast2sms_key = os.environ.get("FAST2SMS_API_KEY", "").strip()

    if phone_to:
        if tw_sid and tw_token and tw_from:
            try:
                resp = requests.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{tw_sid}/Messages.json",
                    auth=(tw_sid, tw_token),
                    data={"From": tw_from, "To": phone_to, "Body": message_text},
                    timeout=10
                )
                sms_status = "Sent via Twilio" if resp.status_code in (200, 201) else f"Twilio Error ({resp.status_code})"
            except Exception as e:
                sms_status = f"Failed ({str(e)[:40]})"
        elif fast2sms_key:
            try:
                clean_num = "".join(ch for ch in phone_to if ch.isdigit())[-10:]
                resp = requests.post(
                    "https://www.fast2sms.com/dev/bulkV2",
                    headers={"authorization": fast2sms_key},
                    data={"message": message_text[:160], "language": "english", "route": "q", "numbers": clean_num},
                    timeout=10
                )
                sms_status = "Sent via Fast2SMS" if resp.status_code == 200 else f"Fast2SMS Error ({resp.status_code})"
            except Exception as e:
                sms_status = f"Failed ({str(e)[:40]})"
        else:
            sms_status = f"Simulated to {phone_to} (Add TWILIO keys on Render for live SMS)"

    alert_record = {
        "time": time_str,
        "reason": reason,
        "hr": hr,
        "spo2": spo2,
        "email_status": email_status,
        "sms_status": sms_status,
        "is_test": is_test
    }
    cfg["alert_history"].insert(0, alert_record)
    cfg["alert_history"] = cfg["alert_history"][:15]
    socketio.emit("emergency_alert_triggered", alert_record, room=user_email)


# ==========================================
# 5. PAGE ROUTES & PWA ASSETS
# ==========================================
@app.route("/")
def index():
    if "doctor" not in session:
        session["next_url"] = "/"
        return redirect(url_for("login_page"))
    return render_template("dashboard.html", doctor=session["doctor"])


@app.route("/sensor")
def sensor_page():
    # Require same account login on phone so data stays 100% private per user
    if "doctor" not in session:
        session["next_url"] = "/sensor"
        return redirect(url_for("login_page"))
    return render_template("sensor.html", doctor=session["doctor"])


@app.route("/login")
def login_page():
    if "doctor" in session:
        return redirect(session.pop("next_url", "/"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("doctor", None)
    session.pop("next_url", None)
    return redirect(url_for("login_page"))


@app.route("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="application/javascript")


@app.route("/manifest.json")
def manifest_file():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


# ==========================================
# 6. AUTH REST APIs
# ==========================================
@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(silent=True) or {}
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    specialty = (data.get("specialty") or "General Physician").strip()

    if not full_name or not email or "@" not in email or len(password) < 4:
        return jsonify({"ok": False, "error": "Please enter a valid name, email, and password (min 4 chars)."}), 400

    pw_hash = generate_password_hash(password)
    try:
        conn = sqlite3.connect(AUTH_DB)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO doctors (full_name, email, password_hash, specialty, created_at) VALUES (?, ?, ?, ?, ?)",
            (full_name, email, pw_hash, specialty, now_ist())
        )
        conn.commit()
        conn.close()
    except sqlite3.IntegrityError:
        return jsonify({"ok": False, "error": "This email is already registered. Please Sign In."}), 409

    session["doctor"] = {"full_name": full_name, "email": email, "specialty": specialty}
    next_url = session.pop("next_url", "/")
    return jsonify({"ok": True, "redirect": next_url})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"ok": False, "error": "Email and password are required."}), 400

    conn = sqlite3.connect(AUTH_DB)
    cur = conn.cursor()
    cur.execute("SELECT full_name, email, password_hash, specialty FROM doctors WHERE email = ?", (email,))
    row = cur.fetchone()
    conn.close()

    if not row or not check_password_hash(row[2], password):
        return jsonify({"ok": False, "error": "Invalid email or password."}), 401

    session["doctor"] = {"full_name": row[0], "email": row[1], "specialty": row[3]}
    next_url = session.pop("next_url", "/")
    return jsonify({"ok": True, "redirect": next_url})


# ==========================================
# 7. PER-USER EMERGENCY CONTACT & PRIVACY APIs
# ==========================================
@app.route("/api/emergency-contact", methods=["GET", "POST"])
def api_emergency_contact():
    if "doctor" not in session:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    email = session["doctor"]["email"]
    cfg = get_bucket(email)["emergency"]

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        cfg["patient_name"] = (data.get("patient_name") or "Patient #01").strip()
        cfg["email"] = (data.get("email") or "").strip()
        cfg["phone"] = (data.get("phone") or "").strip()
        cfg["alerts_enabled"] = bool(data.get("alerts_enabled", True))
        return jsonify({"ok": True, "config": cfg})

    return jsonify({"ok": True, "config": cfg})


@app.route("/api/test-alert", methods=["POST"])
def api_test_alert():
    if "doctor" not in session:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    email = session["doctor"]["email"]
    v = get_bucket(email)["vitals"]
    hr = v.get("heart_rate") or 128
    spo2 = v.get("spo2") or 91
    socketio.start_background_task(
        dispatch_emergency_alerts,
        email,
        "Manual Emergency Test Alert Triggered from Doctor Console",
        hr, spo2, v.get("lat"), v.get("lng"), True
    )
    return jsonify({"ok": True, "message": "Test alert dispatched in background."})


@app.route("/api/purge-data", methods=["POST"])
def api_purge_data():
    if "doctor" not in session:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    email = session["doctor"]["email"]
    bucket = get_bucket(email)
    bucket["vitals"] = default_vitals()
    bucket["privacy"]["packets_streamed"] = 0
    bucket["privacy"]["last_purge"] = now_ist()
    bucket["emergency"]["consecutive_critical"] = 0
    socketio.emit("vitals_update", bucket["vitals"], room=email)
    socketio.emit("privacy_update", bucket["privacy"], room=email)
    return jsonify({"ok": True, "privacy": bucket["privacy"]})


# ==========================================
# 8. NEARBY DOCTORS + VERIFIED DUM DUM DIRECTORY
# ==========================================
def approx_dist_km(lat1, lng1, lat2, lng2):
    d_lat = (lat2 - lat1) * 111.0
    d_lng = (lng2 - lng1) * 111.0 * 0.92
    return round((d_lat ** 2 + d_lng ** 2) ** 0.5, 2)


@app.route("/api/nearby-doctors", methods=["GET"])
def api_nearby_doctors():
    try:
        lat = float(request.args.get("lat", 22.6200))
        lng = float(request.args.get("lng", 88.4150))
        radius = int(request.args.get("radius", 4000))
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid coordinates"}), 400

    places = []
    seen = set()

    # 1. Always include verified Dum Dum Private & Govt Medical College Hospitals
    for item in VERIFIED_DUMDUM_DIRECTORY:
        dist_km = approx_dist_km(lat, lng, item["lat"], item["lng"])
        key = item["name"].lower()[:25]
        seen.add(key)
        places.append({
            "name": item["name"],
            "type": item["type"],
            "address": item["address"],
            "phone": item["phone"],
            "emergency": item["emergency"],
            "lat": item["lat"],
            "lng": item["lng"],
            "distance_km": dist_km,
            "maps_url": f"https://www.google.com/maps/dir/?api=1&destination={item['lat']},{item['lng']}"
        })

    # 2. Also query OpenStreetMap Overpass API with proper User-Agent for extra live results
    overpass_query = f"""
    [out:json][timeout:10];
    (
      node["amenity"~"hospital|clinic|doctors"](around:{radius},{lat},{lng});
      way["amenity"~"hospital|clinic|doctors"](around:{radius},{lat},{lng});
    );
    out center 25;
    """
    headers = {"User-Agent": "VitalSyncCloudHealthMonitor/1.0 (StudentProject)"}
    for url in ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]:
        try:
            res = requests.post(url, data={"data": overpass_query}, headers=headers, timeout=8)
            if res.status_code == 200:
                for el in res.json().get("elements", []):
                    tags = el.get("tags", {})
                    name = tags.get("name") or tags.get("operator")
                    if not name:
                        continue
                    p_lat = el.get("lat") or (el.get("center") or {}).get("lat")
                    p_lng = el.get("lon") or (el.get("center") or {}).get("lon")
                    if not p_lat or not p_lng:
                        continue
                    key = name.lower()[:25]
                    if key in seen:
                        continue
                    seen.add(key)
                    amenity = tags.get("amenity", "clinic").title()
                    address_parts = [tags.get("addr:street", ""), tags.get("addr:suburb", ""), tags.get("addr:city", "")]
                    address = ", ".join([p for p in address_parts if p]) or "Live Map Location (OpenStreetMap)"
                    places.append({
                        "name": name,
                        "type": amenity,
                        "address": address,
                        "phone": tags.get("phone") or tags.get("contact:phone") or "",
                        "emergency": tags.get("emergency", "").lower() == "yes" or amenity == "Hospital",
                        "lat": p_lat,
                        "lng": p_lng,
                        "distance_km": approx_dist_km(lat, lng, p_lat, p_lng),
                        "maps_url": f"https://www.google.com/maps/dir/?api=1&destination={p_lat},{p_lng}"
                    })
                break
        except Exception:
            continue

    places.sort(key=lambda x: x["distance_km"])
    return jsonify({
        "ok": True,
        "total_count": len(places),
        "radius_km": round(radius / 1000, 1),
        "places": places
    })


# ==========================================
# 9. PRIVATE SOCKET.IO ROOMS + INSTANT WIPE
# ==========================================
@socketio.on("connect")
def handle_connect():
    if "doctor" not in session:
        return False
    email = session["doctor"]["email"]
    join_room(email)
    bucket = get_bucket(email)
    emit("vitals_update", bucket["vitals"])
    emit("privacy_update", bucket["privacy"])


@socketio.on("register_sensor_client")
def handle_register_sensor():
    if "doctor" not in session:
        return
    email = session["doctor"]["email"]
    active_sensor_sids[request.sid] = email


def wipe_user_vitals(email):
    bucket = get_bucket(email)
    bucket["vitals"] = default_vitals()
    bucket["emergency"]["consecutive_critical"] = 0
    socketio.emit("vitals_update", bucket["vitals"], room=email)


@socketio.on("sensor_disconnected")
def handle_sensor_disconnected():
    if "doctor" not in session:
        return
    email = session["doctor"]["email"]
    wipe_user_vitals(email)


@socketio.on("disconnect")
def handle_disconnect():
    sid = request.sid
    if sid in active_sensor_sids:
        email = active_sensor_sids.pop(sid)
        wipe_user_vitals(email)


def process_incoming_telemetry(data):
    if "doctor" not in session or not isinstance(data, dict):
        return
    email = session["doctor"]["email"]
    active_sensor_sids[request.sid] = email
    bucket = get_bucket(email)
    v = bucket["vitals"]

    numeric_keys = ["heart_rate", "spo2", "steps", "calories", "distance", "battery", "bp_sys", "bp_dia", "temperature", "glucose", "lat", "lng"]
    for k in numeric_keys:
        if k in data and data[k] is not None:
            v[k] = data[k]

    if "charging" in data:
        v["charging"] = bool(data["charging"])
    if "source" in data:
        v["source"] = str(data["source"])
    if "device_name" in data:
        v["device_name"] = str(data["device_name"])

    v["timestamp"] = now_ist()
    v["status"] = "LIVE"

    hr = v.get("heart_rate") or 0
    spo2 = v.get("spo2") or 0
    level, msg, is_critical = evaluate_clinical_risk(hr, spo2)
    v["alert_level"] = level
    v["alert_message"] = msg

    bucket["privacy"]["packets_streamed"] += 1

    cfg = bucket["emergency"]
    if is_critical and cfg["alerts_enabled"]:
        cfg["consecutive_critical"] += 1
        now_ts = time.time()
        cooldown_passed = (now_ts - cfg["last_alert_ts"]) >= cfg["cooldown_seconds"]
        if cfg["consecutive_critical"] >= 3 and cooldown_passed:
            cfg["last_alert_ts"] = now_ts
            cfg["consecutive_critical"] = 0
            socketio.start_background_task(
                dispatch_emergency_alerts,
                email, msg, hr, spo2, v.get("lat"), v.get("lng"), False
            )
    else:
        cfg["consecutive_critical"] = 0

    # Emit ONLY to this user's private room
    socketio.emit("vitals_update", v, room=email)
    socketio.emit("privacy_update", bucket["privacy"], room=email)


@socketio.on("sensor_data")
def handle_sensor_data(data):
    process_incoming_telemetry(data)


@socketio.on("update_data")
def handle_legacy_update(data):
    process_incoming_telemetry(data)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port, debug=False)
