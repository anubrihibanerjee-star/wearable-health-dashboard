# VitalSync Cloud

A real-time, zero-retention wearable health monitoring and clinical telemetry web application. A smartwatch or smartphone streams live vitals to a cloud web dashboard, and the system automatically emails an emergency contact when readings go out of safe clinical range.

**Live App:** https://wearable-health-dashboard.onrender.com

The watch connects over Bluetooth (Web Bluetooth API) to a phone or PC, which streams the readings to a Flask-SocketIO cloud server. Anyone logged into the same account can monitor the live telemetry securely from anywhere.

---

## How it works

```mermaid
flowchart LR
    W[Smartwatch / BLE Hardware] -->|Web Bluetooth| P[Phone Hub /sensor]
    PH[Phone Hybrid Mode: Camera PPG & Step Counter] --> P
    P -->|Socket.IO WSS| S[Flask Server app.py]
    S -->|Isolated Room Updates| D[Live Clinical Console /]
    S -->|Critical Reading| E[Brevo Email Alert]
```

1. **Phone Hub (`/sensor`)** is a mobile-first web page (installable as a PWA) that connects to a smartwatch or BLE medical sensors via the Web Bluetooth API—or uses the phone's own Camera PPG and accelerometer in **Phone Hybrid Mode**—and streams heart rate, SpO2, steps, battery, and GPS to the server.
2. **Server (`app.py`)** is a Flask + Flask-SocketIO (gevent) backend. It manages SQLite user authentication, isolates each user's live telemetry inside private Socket.IO rooms in RAM (zero disk retention for vitals), evaluates clinical alert rules, tracks two-way session presence, and dispatches emergency emails via Brevo.
3. **Dashboard (`/`)** is the **Live Clinical Console**. It displays real-time vitals and waveforms, a nearby emergency hospital/doctor/pharmacy map with in-app navigation, emergency email alert settings, and a one-click privacy purge panel.

---

## Features

### Phone Hub (`/sensor`)
- **Smartwatch BLE Bridge:** Connects to smartwatches over Web Bluetooth to stream heart rate, SpO2, steps, and battery.
- **Fail-Safe Phone Hybrid Mode:** Works even without a watch (or when a watch uses a locked proprietary protocol) using rear-camera fingertip PPG for heart rate and the phone accelerometer for step counting.
- **Smart Mode Switching:** Switching between Watch Mode and Phone Mode wipes stale HR/SpO2/BP values while carrying over your existing step count seamlessly.
- **Additional BLE Medical Hardware:** Supports pairing standard Bluetooth medical devices:
  - Blood Pressure Monitor (`0x1810`)
  - Digital Thermometer (`0x1809`)
  - Blood Glucometer (`0x1808`)
- **Clinical Alert Demo Simulator:** Built-in Heart Rate and SpO2 sliders to test critical thresholds and live emergency email alerts without needing abnormal real vitals.
- **Live GPS Sharing & PWA:** Shares patient coordinates for emergency lookup and installs directly on Android home screens via `/sensor-manifest.json`.

### Dashboard (`/`)
- **Live Monitor:** Displays heart rate, SpO2, device battery & charging state, steps, estimated calories and distance, a live Chart.js heart rate waveform, and extended BLE readings (BP, temperature, glucose, GPS).
- **Two-Way Session Presence:** Live status banners notify the user if the Laptop Dashboard or Phone Sensor Hub is not yet open for the current session.
- **Nearby Doctors, Hospitals & Medical Shops:**
  - **Default Priority Emergency Directory:** Instant access to verified Kolkata / Dum Dum emergency hospitals.
  - **Live GPS Area Scan (up to 20 km):** Client-side OpenStreetMap / Overpass API scanner that finds nearby emergency hospitals, private doctors/clinics, and private medical shops (pharmacies) sorted by distance.
  - **In-App Turn-by-Turn Route Preview:** Draws road routes directly on the Leaflet map with road distance and estimated driving time using **OSRM**.
- **Automated Email Alerts:** Configure patient name and emergency contact email, send manual test alerts, and inspect the live alert dispatch log (timestamps in IST).
- **Zero-Retention Privacy Shield:** Displays total packets streamed in RAM and provides one-click immediate purge of all live telemetry.

### Server (`app.py`)
- Email/password sign-up and sign-in backed by SQLite (`SHA-256` password hashing).
- Strict multi-user data isolation using private Socket.IO rooms (`join_room(email)` and `to=email`).
- Dynamic PWA manifest and service worker routes (`/manifest.json`, `/sensor-manifest.json`, `/sw.js`).
- Automated emergency notifications via the **Brevo Transactional Email API**.

---

## Alert rules

| Level | Heart Rate (BPM) | SpO2 |
| :--- | :--- | :--- |
| **Normal** | 60 to 100 | 95% or higher |
| **Warning** | 50 to 59, or 101 to 120 | 92% to 94% |
| **Critical (Email Sent)** | Below 50, or above 120 | Below 92% |

- At most one emergency alert email is sent every **10 seconds** per account (cooldown protection).
- A reading of `0` is treated as "no reading" and does not trigger false alarms.

---

## Watch & hardware support

| Reading / Device | Bluetooth Service / Characteristic |
| :--- | :--- |
| Heart Rate (Watch) | `0x180D` → `0x2A37` (Standard BLE) |
| Battery Level | `0x180F` → `0x2A19` (Standard BLE) |
| SpO2, HR & Activity | `0xFEEA` → `0xFEE3` / `0xFEE1` (Vendor-specific) |
| Steps | `0xFEE7` → `0xFEA1` (Vendor-specific) |
| Blood Pressure Monitor | `0x1810` (Standard BLE) |
| Digital Thermometer | `0x1809` (Standard BLE) |
| Blood Glucometer | `0x1808` (Standard BLE) |

> **Note:** Vendor-specific smartwatch services (`0xFEEA`, `0xFEE7`) were tested against a Fire-Boltt smartwatch (`FB BSW042`). Watches with locked/encrypted proprietary protocols may not expose these services over Web Bluetooth; use **Phone Hybrid Mode** in those cases.

---

## Tech stack

- **Backend:** Python, Flask, Flask-SocketIO (`gevent`), SQLite, Gunicorn
- **Frontend:** HTML, CSS, JavaScript, Socket.IO client, Chart.js, Leaflet.js
- **Browser APIs:** Web Bluetooth API, Geolocation API, MediaDevices / Camera API (PPG), DeviceMotion API, Battery Status API
- **External Services:** Brevo (Email API), Overpass API / OpenStreetMap (20 km live medical scan), OSRM (In-app road routing), UptimeRobot (24/7 keep-alive)

---

## Project structure

```text
wearable-health-dashboard/
├── app.py                   # Flask + Socket.IO server: auth, isolated rooms, alerts, PWA routes
├── requirements.txt         # Python dependencies
├── templates/
│   ├── login.html           # Sign in / create account page
│   ├── dashboard.html       # Live Clinical Console (/)
│   ├── sensor.html          # VitalSync Phone Hub (/sensor)
│   └── test_watch.py        # Standalone Bleak Bluetooth test script for laptops
└── README.md
```

*(PWA files `/manifest.json`, `/sensor-manifest.json`, and `/sw.js` are served directly from Flask routes inside `app.py`.)*

---

## Getting started

### Requirements
- Python 3 (tested on 3.12)
- **Browser for Phone Hub:** Google Chrome or Microsoft Edge on Android or desktop. Web Bluetooth is not supported in Firefox or iOS Safari/Chrome.

### Run locally

```bash
git clone [https://github.com/anubrihibanerjee-star/wearable-health-dashboard.git](https://github.com/anubrihibanerjee-star/wearable-health-dashboard.git)
cd wearable-health-dashboard
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open `http://localhost:5000` in your browser.

> Web Bluetooth, GPS, and Camera APIs only work on `localhost` or over **HTTPS**. To connect from a smartphone, use the deployed HTTPS URL.

### Usage
1. Open `/login` and create an account (or sign in).
2. On your smartphone near the watch, open `/sensor` with the **same email**, tap **Scan & Connect Watch**, or switch to **Phone Hybrid Mode** if you don't have a compatible watch.
3. On your laptop or any other device, log in with the same email and open `/` to view the live clinical dashboard.
4. In the **Email Alerts** tab, save an emergency contact email and click **Send Test Email Alert** to verify delivery.

---

## Configuration

Set these environment variables in production (e.g., on Render):

| Variable | Description | Default |
| :--- | :--- | :--- |
| `SECRET_KEY` | Signs Flask login sessions (use a long random string in production) | Built-in dev key |
| `SQLITE_DB_PATH` | Path to the SQLite user accounts database | `vitalsync.db` |
| `BREVO_API_KEY` | Brevo v3 API key for dispatching emergency alert emails | Not set |
| `SENDER_EMAIL` | Verified sender email address configured in Brevo | Not set |
| `PORT` | Port used when running `python app.py` directly | `5000` |

If `BREVO_API_KEY` or `SENDER_EMAIL` is not set, alerts are simulated in the alert log without sending actual emails.

---

## Deploy

Deploy on any host supporting long-lived WebSockets (such as **Render**) with the following start command:

```bash
gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 app:app
```

- Always use a **single worker (`-w 1`)** because live telemetry and presence state are kept in RAM.
- Add the environment variables from the table above.
- On free tiers with ephemeral disks, SQLite files reset on redeploy unless `SQLITE_DB_PATH` points to a persistent disk.
- *(Optional)* Set up an **UptimeRobot** HTTP monitor pinging your URL every 5 minutes to prevent free-tier cold sleeps.

---

## Testing the watch from a laptop

`templates/test_watch.py` is a standalone diagnostic script using `bleak` that connects to a smartwatch from a laptop and prints heart rate, steps, battery, and raw vendor GATT payloads:

```bash
pip install bleak
python templates/test_watch.py
```

Set `WATCH_MAC` at the top of the file to your watch's Bluetooth address and wake the watch screen while scanning.

---

## Limitations

- One account maps to one active patient stream (no multi-patient hospital ward view yet).
- Live vitals are intentionally **RAM-only** (zero-retention); no historical database is stored and live readings clear on server restart.
- Emergency contact configurations and alert history are kept in memory and reset on server restart.
- Live 20 km area search relies on public Overpass API mirrors, which can occasionally rate-limit heavy queries; the built-in priority directory covers the Kolkata / Dum Dum area.

---

## Disclaimer

VitalSync Cloud is an academic/learning project. It is **not** a certified medical device and must not be used for clinical diagnosis, medical decisions, or as a substitute for professional emergency medical services.
