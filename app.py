import os
import time
import sqlite3
import requests
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_from_directory
from flask_socketio import SocketIO, emit
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "wearable-health-secure-secret-2026")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="gevent")

IST = timezone(timedelta(hours=5, minutes=30))
AUTH_DB = "doctors_auth.db"


# ==========================================
# 1. DOCTOR AUTH DB (ONLY LOGIN CREDENTIALS - ZERO HEALTH DATA)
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
# 2. EPHEMERAL RAM-ONLY HEALTH STATE (0 BYTES ON DISK)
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
        "source": "Waiting for Device",
        "device_name": "Not Connected",
        "connected_devices": [],
        "lat": None,
        "lng": None,
        "status": "IDLE",
        "alert_level": "NORMAL",
        "alert_message": "All vitals within safe range",
        "timestamp": "--:--:--"
    }


live_vitals = default_vitals()

privacy_audit = {
    "storage_mode": "Ephemeral RAM-Only (Zero Disk Retention)",
    "health_bytes_on_disk": 0,
    "packets_streamed": 0,
    "last_purge": "Never"
}

emergency_config = {
    "patient_name": "Patient #01",
    "email": os.environ.get("DEFAULT_ALERT_EMAIL", ""),
    "phone": os.environ.get("DEFAULT_ALERT_PHONE", ""),
    "alerts_enabled": True,
    "cooldown_seconds": 300,
    "last_alert_ts": 0,
    "consecutive_critical": 0,
    "alert_history": []
}


def now_ist():
    return datetime.now(IST).strftime("%I:%M:%S %p")


# ==========================================
# 3. CLINICAL RISK EVALUATION & AUTO EMAIL/SMS
# ==========================================
def evaluate_clinical_risk(hr, spo2):
    """
    Returns (alert_level, alert_message, is_critical)
    Levels: NORMAL | WARNING | CRITICAL
    """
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


def dispatch_emergency_alerts(reason, hr, spo2, lat=None, lng=None, is_test=False):
    """Non-blocking background task to send Email & SMS alerts."""
    email_to = emergency_config.get("email", "").strip()
    phone_to = emergency_config.get("phone", "").strip()
    patient = emergency_config.get("patient_name", "Patient")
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

    # --- A. Send Email via Brevo HTTPS API (Free Tier, works reliably on Render) ---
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
            email_status = f"Queued/Simulated to {email_to} (Set BREVO_API_KEY on Render for live email)"

    # --- B. Send SMS via Twilio REST API or Fast2SMS ---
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
            sms_status = f"Queued/Simulated to {phone_to} (Set TWILIO keys on Render for live SMS)"

    alert_record = {
        "time": time_str,
        "reason": reason,
        "hr": hr,
        "spo2": spo2,
        "email_status": email_status,
        "sms_status": sms_status,
        "is_test": is_test
    }
    emergency_config["alert_history"].insert(0, alert_record)
    emergency_config["alert_history"] = emergency_config["alert_history"][:15]

    socketio.emit("emergency_alert_triggered", alert_record)


# ==========================================
# 4. PAGE ROUTES & PWA ASSETS
# ==========================================
@app.route("/")
def index():
    if "doctor" not in session:
        return redirect(url_for("login_page"))
    return render_template("dashboard.html", doctor=session["doctor"])


@app.route("/login")
def login_page():
    if "doctor" in session:
        return redirect(url_for("index"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("doctor", None)
    return redirect(url_for("login_page"))


@app.route("/sensor")
def sensor_page():
    return render_template("sensor.html")


@app.route("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="application/javascript")


@app.route("/manifest.json")
def manifest_file():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


# ==========================================
# 5. AUTH REST APIs (REGISTER & SIGN IN)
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
    return jsonify({"ok": True, "redirect": "/"})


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
    return jsonify({"ok": True, "redirect": "/"})


# ==========================================
# 6. EMERGENCY CONTACT & PRIVACY APIs
# ==========================================
@app.route("/api/emergency-contact", methods=["GET", "POST"])
def api_emergency_contact():
    if "doctor" not in session:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        emergency_config["patient_name"] = (data.get("patient_name") or "Patient #01").strip()
        emergency_config["email"] = (data.get("email") or "").strip()
        emergency_config["phone"] = (data.get("phone") or "").strip()
        emergency_config["alerts_enabled"] = bool(data.get("alerts_enabled", True))
        return jsonify({"ok": True, "config": emergency_config})

    return jsonify({"ok": True, "config": emergency_config})


@app.route("/api/test-alert", methods=["POST"])
def api_test_alert():
    if "doctor" not in session:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    hr = live_vitals.get("heart_rate") or 128
    spo2 = live_vitals.get("spo2") or 91
    socketio.start_background_task(
        dispatch_emergency_alerts,
        "Manual Emergency Test Alert Triggered from Doctor Console",
        hr, spo2, live_vitals.get("lat"), live_vitals.get("lng"), True
    )
    return jsonify({"ok": True, "message": "Test alert dispatched in background."})


@app.route("/api/privacy-status", methods=["GET"])
def api_privacy_status():
    return jsonify({"ok": True, "privacy": privacy_audit})


@app.route("/api/purge-data", methods=["POST"])
def api_purge_data():
    global live_vitals
    live_vitals = default_vitals()
    privacy_audit["packets_streamed"] = 0
    privacy_audit["last_purge"] = now_ist()
    emergency_config["consecutive_critical"] = 0
    socketio.emit("vitals_update", live_vitals)
    socketio.emit("privacy_update", privacy_audit)
    return jsonify({"ok": True, "privacy": privacy_audit})


# ==========================================
# 7. NEARBY DOCTORS & HOSPITALS SCANNER (FREE OPENSTREETMAP)
# ==========================================
@app.route("/api/nearby-doctors", methods=["GET"])
def api_nearby_doctors():
    try:
        lat = float(request.args.get("lat", 0))
        lng = float(request.args.get("lng", 0))
        radius = int(request.args.get("radius", 4000))
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid coordinates"}), 400

    if lat == 0 and lng == 0:
        return jsonify({"ok": False, "error": "Location coordinates required"}), 400

    overpass_query = f"""
    [out:json][timeout:15];
    (
      node["amenity"~"hospital|clinic|doctors"](around:{radius},{lat},{lng});
      way["amenity"~"hospital|clinic|doctors"](around:{radius},{lat},{lng});
    );
    out center 40;
    """

    mirrors = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter"
    ]

    elements = []
    for url in mirrors:
        try:
            res = requests.post(url, data={"data": overpass_query}, timeout=12)
            if res.status_code == 200:
                elements = res.json().get("elements", [])
                break
        except Exception:
            continue

    places = []
    seen = set()
    for el in elements:
        tags = el.get("tags", {})
        name = tags.get("name") or tags.get("operator")
        if not name:
            continue
        p_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        p_lng = el.get("lon") or (el.get("center") or {}).get("lon")
        if not p_lat or not p_lng:
            continue

        key = f"{name.lower()}_{round(p_lat, 4)}"
        if key in seen:
            continue
        seen.add(key)

        amenity = tags.get("amenity", "clinic").title()
        address_parts = [
            tags.get("addr:street", ""),
            tags.get("addr:suburb", ""),
            tags.get("addr:city", "")
        ]
        address = ", ".join([p for p in address_parts if p]) or "Address available on Google Maps"
        phone = tags.get("phone") or tags.get("contact:phone") or ""
        emergency_flag = tags.get("emergency", "").lower() == "yes" or amenity == "Hospital"

        # Approximate straight-line distance in km
        d_lat = (p_lat - lat) * 111.0
        d_lng = (p_lng - lng) * 111.0 * 0.92
        dist_km = round((d_lat ** 2 + d_lng ** 2) ** 0.5, 2)

        places.append({
            "name": name,
            "type": amenity,
            "address": address,
            "phone": phone,
            "emergency": emergency_flag,
            "lat": p_lat,
            "lng": p_lng,
            "distance_km": dist_km,
            "maps_url": f"https://www.google.com/maps/dir/?api=1&destination={p_lat},{p_lng}"
        })

    places.sort(key=lambda x: x["distance_km"])
    return jsonify({
        "ok": True,
        "total_count": len(places),
        "radius_km": round(radius / 1000, 1),
        "places": places
    })


# ==========================================
# 8. REAL-TIME WEBSOCKET STREAMING (FLASK-SOCKETIO)
# ==========================================
@socketio.on("connect")
def handle_connect():
    emit("vitals_update", live_vitals)
    emit("privacy_update", privacy_audit)


def process_incoming_telemetry(data):
    global live_vitals
    if not isinstance(data, dict):
        return

    numeric_keys = ["heart_rate", "spo2", "steps", "calories", "distance", "battery", "bp_sys", "bp_dia", "temperature", "glucose", "lat", "lng"]
    for k in numeric_keys:
        if k in data and data[k] is not None:
            live_vitals[k] = data[k]

    if "charging" in data:
        live_vitals["charging"] = bool(data["charging"])
    if "source" in data:
        live_vitals["source"] = str(data["source"])
    if "device_name" in data:
        live_vitals["device_name"] = str(data["device_name"])
    if "connected_devices" in data and isinstance(data["connected_devices"], list):
        live_vitals["connected_devices"] = data["connected_devices"]

    live_vitals["timestamp"] = now_ist()
    live_vitals["status"] = "LIVE"

    hr = live_vitals.get("heart_rate") or 0
    spo2 = live_vitals.get("spo2") or 0
    level, msg, is_critical = evaluate_clinical_risk(hr, spo2)
    live_vitals["alert_level"] = level
    live_vitals["alert_message"] = msg

    privacy_audit["packets_streamed"] += 1

    # False-alarm protection (3 consecutive critical packets) + 5-min cooldown
    if is_critical and emergency_config["alerts_enabled"]:
        emergency_config["consecutive_critical"] += 1
        now_ts = time.time()
        cooldown_passed = (now_ts - emergency_config["last_alert_ts"]) >= emergency_config["cooldown_seconds"]
        if emergency_config["consecutive_critical"] >= 3 and cooldown_passed:
            emergency_config["last_alert_ts"] = now_ts
            emergency_config["consecutive_critical"] = 0
            socketio.start_background_task(
                dispatch_emergency_alerts,
                msg, hr, spo2, live_vitals.get("lat"), live_vitals.get("lng"), False
            )
    else:
        emergency_config["consecutive_critical"] = 0

    emit("vitals_update", live_vitals, broadcast=True)
    emit("privacy_update", privacy_audit, broadcast=True)


@socketio.on("sensor_data")
def handle_sensor_data(data):
    process_incoming_telemetry(data)


@socketio.on("update_data")
def handle_legacy_update(data):
    process_incoming_telemetry(data)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port, debug=False)
