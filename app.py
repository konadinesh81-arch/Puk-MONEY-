import hashlib
import os
import secrets
import time
import urllib.request
import urllib.error
import json
from functools import wraps
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()

def clamp_bots(val) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 1
    return max(1, min(100, n))

ADMIN_USER = os.environ.get("ADMIN_USER", "HUKUM")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "HUKUM1")

users = {
    ADMIN_USER: {
        "username": ADMIN_USER,
        "password_hash": hash_pw(ADMIN_PASS),
        "role": "admin",
        "limit": 100,
        "created_by": "system",
    }
}
sessions = {}

SERVERS = [
    {
        "id": "111000111000111",
        "name": "Team CTK HQ",
        "voice_channels": [
            {"id": "111001", "name": "General VC"},
            {"id": "111002", "name": "BGMI Squad 1"},
            {"id": "111003", "name": "BGMI Squad 2"},
            {"id": "111004", "name": "Free Fire Lobby"},
            {"id": "111005", "name": "Music Lounge"},
            {"id": "111006", "name": "Chill & Talk"},
            {"id": "111007", "name": "AFK Zone"},
        ],
    },
    {
        "id": "222000222000222",
        "name": "Madhu Playz Community",
        "voice_channels": [
            {"id": "222001", "name": "Live Stream VC"},
            {"id": "222002", "name": "Waiting Room"},
            {"id": "222003", "name": "Team Voice 1"},
            {"id": "222004", "name": "Team Voice 2"},
            {"id": "222005", "name": "24/7 Music"},
        ],
    },
]

accounts = {}
audio_state = {
    "volume": 100,
    "filters": {
        "bass_boost": False,
        "nightcore": False,
        "distortion": False,
        "mono": False,
    },
    "playing": False,
}
activity_logs = []

def log_event(level, message):
    activity_logs.insert(0, {
        "timestamp": time.strftime("%H:%M:%S"),
        "level": level,
        "message": message,
    })
    if len(activity_logs) > 200:
        activity_logs.pop()

def get_current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth.split(" ", 1)[1].strip()
    username = sessions.get(token)
    return users.get(username) if username else None

def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Unauthorized"}), 401
        return fn(user, *args, **kwargs)
    return wrapper

@app.route("/")
def serve_dashboard():
    if os.path.exists("index.html"):
        return send_from_directory(".", "index.html")
    return send_from_directory(".", "discord-control-dashboard.html")

@app.route("/api/tokens/verify", methods=["POST"])
def verify_discord_token():
    data = request.get_json(force=True)
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "Incorrect token"}), 400

    req = urllib.request.Request(
        "https://discord.com/api/v10/users/@me",
        headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0"
        },
        method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                info = json.loads(resp.read().decode("utf-8"))
                uname = info.get("global_name") or info.get("username")
                return jsonify({"ok": True, "username": uname, "id": info.get("id")})
            return jsonify({"ok": False, "error": "Incorrect token"}), 401
    except urllib.error.HTTPError:
        return jsonify({"ok": False, "error": "Incorrect token"}), 401
    except Exception:
        return jsonify({"ok": False, "error": "Incorrect token"}), 400

@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(force=True)
    username = data.get("username", "").strip()
    password = data.get("password", "")
    user = users.get(username)
    if not user or user["password_hash"] != hash_pw(password):
        return jsonify({"error": "Invalid username or password"}), 401
    token = secrets.token_hex(24)
    sessions[token] = username
    log_event("INFO", f"{username} ({user['role']}) logged in.")
    return jsonify({"token": token, "username": username, "role": user["role"]})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
