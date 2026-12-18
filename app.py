import asyncio
import json
import os
import secrets
import shutil
import threading
import time
from datetime import datetime
from typing import Dict, List, Optional

import discord
import yt_dlp
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.utils import secure_filename

app = Flask(__name__, static_folder="static")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
ACCOUNTS_FILE = os.path.join(DATA_DIR, "accounts.json")
VARS_FILE = os.path.join(DATA_DIR, "variables.json")

DEFAULT_ADMIN_USER = os.getenv("DASHBOARD_USER", "admin")
DEFAULT_ADMIN_PASS = os.getenv("DASHBOARD_PASS", "HUKUM143")
CREATABLE_ROLES = ("reseller", "user")

LOCK = threading.Lock()
SESSIONS: Dict[str, dict] = {}
USERS: Dict[str, dict] = {}
ACCOUNTS: List[dict] = []
VARIABLES: Dict[str, str] = {}
LOGS: List[dict] = []

BOT_LOOPS: Dict[str, asyncio.AbstractEventLoop] = {}
BOT_CLIENTS: Dict[str, "SelfBotWorker"] = {}

AUDIO_STATE = {
    "source_mode": "yt",
    "yt_url": "",
    "audio_file_name": "",
    "audio_file_path": "",
    "loop": False,
    "playing": False,
    "volume": 100,
    "filters": {
        "bass_boost": False,
        "nightcore": False,
        "distortion": False,
        "mono": False,
    },
}

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"
FFMPEG_BEFORE_OPTS = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"


def add_log(level: str, message: str):
    ts = datetime.now().strftime("%H:%M:%S")
    with LOCK:
        LOGS.append({"timestamp": ts, "level": level, "message": message})
        if len(LOGS) > 250:
            del LOGS[:-250]


def mask_token(tok: str) -> str:
    if len(tok) <= 8:
        return "***"
    return f"{tok[:4]}...{tok[-4:]}"


def load_json_file(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(path: str, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def init_persistence():
    global USERS, ACCOUNTS, VARIABLES
    loaded_users = load_json_file(USERS_FILE, {})
    if not loaded_users:
        loaded_users = {
            DEFAULT_ADMIN_USER: {
                "username": DEFAULT_ADMIN_USER,
                "password": DEFAULT_ADMIN_PASS,
                "role": "admin",
            }
        }
        save_json_file(USERS_FILE, loaded_users)
    USERS = loaded_users
    ACCOUNTS = load_json_file(ACCOUNTS_FILE, [])
    VARIABLES = load_json_file(VARS_FILE, {})


def get_auth_user():
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "", 1).strip()
    return SESSIONS.get(token)


def build_ffmpeg_options(volume: int, filters: dict) -> str:
    af = []
    vol = max(0.0, min(5.0, volume / 100.0))
    if abs(vol - 1.0) > 0.01:
        af.append(f"volume={vol:.2f}")
    if filters.get("bass_boost"):
        af.append("bass=g=10")
    if filters.get("nightcore"):
        af.append("asetrate=48000*1.25,aresample=48000")
    if filters.get("distortion"):
        af.append("acrusher=level_in=4:level_out=1:bits=8:mode=log:aa=1")
    if filters.get("mono"):
        af.append("pan=mono|c0=0.5*c0+0.5*c1")
    opts = "-vn"
    if af:
        opts += f' -af "{",".join(af)}"'
    return opts


def extract_yt_audio_url(url: str) -> Optional[str]:
    cookie_file = os.getenv("YTDL_COOKIE_FILE", "")
    base_opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "auto",
        "source_address": "0.0.0.0",
    }
    if cookie_file and os.path.exists(cookie_file):
        base_opts["cookiefile"] = cookie_file

    ydl_candidates = [
        {
            **base_opts,
            "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
            "extractor_args": {"youtube": {"player_client": ["android", "web_safari", "web"]}},
        },
        {
            **base_opts,
            "format": "bestaudio/best",
        },
    ]
    last_err = None
    for opts in ydl_candidates:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    continue
                if "entries" in info and info["entries"]:
                    info = next((e for e in info["entries"] if e), None)
                if info and info.get("url"):
                    return info["url"]
        except Exception as exc:
            last_err = exc
    add_log("ERROR", f"yt-dlp extraction failed: {last_err}")
    return None


def map_presence(p: str) -> discord.Status:
    return {
        "online": discord.Status.online,
        "idle": discord.Status.idle,
        "dnd": discord.Status.dnd,
        "invisible": discord.Status.invisible,
    }.get((p or "online").lower(), discord.Status.online)


def build_custom_activity(emoji: str, text: str) -> Optional[discord.CustomActivity]:
    emoji = (emoji or "").strip()
    text = (text or "").strip()
    if not emoji and not text:
        return None
    partial = discord.PartialEmoji(name=emoji) if emoji else None
    try:
        return discord.CustomActivity(name=text or " ", emoji=partial)
    except Exception:
        label = f"{emoji} {text}".strip() if emoji else text
        return discord.CustomActivity(name=label or " ")


class SelfBotWorker:
    def __init__(self, acc_id: str, label: str, token: str):
        self.acc_id = acc_id
        self.label = label
        self.token = token
        self.loop = asyncio.new_event_loop()
        self.client = discord.Client()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.target_guild_id: Optional[int] = None
        self.target_vc_id: Optional[int] = None
        self.stay_247 = False
        self.presence = "online"
        self.custom_emoji = ""
        self.custom_status = ""
        self.self_mute = False
        self.self_deaf = False
        self._ready = False
        self._watchdog_started = False
        self._play_lock = asyncio.Lock()

        @self.client.event
        async def on_ready():
            self._ready = True
            self._update_account_meta(username=str(self.client.user), connected=True)
            add_log("ACTION", f"[{self.label}] Logged in as {self.client.user}")
            if self.presence != "online" or self.custom_status or self.custom_emoji:
                try:
                    await self.update_presence(
                        self.presence, self.custom_emoji, self.custom_status, clear_status=False
                    )
                except Exception:
                    pass
            if self.stay_247 and self.target_vc_id:
                await asyncio.sleep(1.0)
                await self.join_vc(self.target_guild_id, self.target_vc_id)
            if not self._watchdog_started:
                self._watchdog_started = True
                self.loop.create_task(self._vc_watchdog())

        @self.client.event
        async def on_voice_state_update(member, before, after):
            if self.client.user and member.id == self.client.user.id:
                if after.channel is None:
                    self._update_account_meta(vc_id="", vc_name="")
                else:
                    self._update_account_meta(
                        connected=True,
                        server_id=str(after.channel.guild.id),
                        server_name=after.channel.guild.name,
                        vc_id=str(after.channel.id),
                        vc_name=after.channel.name,
                    )

    def _run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.client.start(self.token))
        except Exception as exc:
            add_log("ERROR", f"[{self.label}] Login/connection error: {exc}")
            self._update_account_meta(connected=False)

    def start(self):
        BOT_CLIENTS[self.acc_id] = self
        BOT_LOOPS[self.acc_id] = self.loop
        self.thread.start()

    def _update_account_meta(self, **kwargs):
        with LOCK:
            for acc in ACCOUNTS:
                if acc["id"] == self.acc_id:
                    acc.update(kwargs)
                    break
            save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    def get_servers(self) -> List[dict]:
        if not self._ready:
            return []
        out = []
        for g in self.client.guilds:
            vcs = [{"id": str(vc.id), "name": vc.name} for vc in g.voice_channels]
            out.append({"id": str(g.id), "name": g.name, "voice_channels": vcs})
        return out

    def _get_voice_client(self):
        for vc in self.client.voice_clients:
            if self.target_guild_id is None or vc.guild.id == self.target_guild_id:
                return vc
        return self.client.voice_clients[0] if self.client.voice_clients else None

    async def _vc_watchdog(self):
        while not self.client.is_closed():
            try:
                if self.stay_247 and self.target_vc_id:
                    vc = self._get_voice_client()
                    if not vc or not vc.is_connected():
                        add_log("WARN", f"[{self.label}] Watchdog rejoining VC {self.target_vc_id}...")
                        await self.join_vc(self.target_guild_id, self.target_vc_id)
                        with LOCK:
                            should_play = AUDIO_STATE["playing"]
                            sm = AUDIO_STATE["source_mode"]
                            yu = AUDIO_STATE["yt_url"]
                            fp = AUDIO_STATE["audio_file_path"]
                            vol = AUDIO_STATE["volume"]
                            flt = dict(AUDIO_STATE["filters"])
                        if should_play:
                            await asyncio.sleep(1.5)
                            await self.play_audio(sm, yu, fp, vol, flt)
            except Exception as exc:
                add_log("WARN", f"[{self.label}] Watchdog rejoin error: {exc}")
            await asyncio.sleep(6)

    async def join_vc(self, guild_id: Optional[int], vc_id: int):
        channel = self.client.get_channel(vc_id)
        if not channel or not isinstance(channel, discord.VoiceChannel):
            add_log("ERROR", f"[{self.label}] Voice channel {vc_id} not found.")
            return
        self.target_guild_id = channel.guild.id
        self.target_vc_id = channel.id
        vc = self._get_voice_client()
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
        else:
            if vc:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            vc = await channel.connect(
                reconnect=True,
                timeout=30.0,
                self_mute=self.self_mute,
                self_deaf=self.self_deaf,
            )
        await asyncio.sleep(0.8)
        self._update_account_meta(
            connected=True,
            server_id=str(channel.guild.id),
            server_name=channel.guild.name,
            vc_id=str(channel.id),
            vc_name=channel.name,
            target_guild_id=self.target_guild_id,
            target_vc_id=self.target_vc_id,
        )
        add_log("ACTION", f"[{self.label}] Joined VC: {channel.guild.name} / {channel.name}")

    async def leave_vc(self):
        self.target_vc_id = None
        vc = self._get_voice_client()
        if vc:
            await vc.disconnect(force=True)
        self._update_account_meta(vc_id="", vc_name="", target_vc_id=None)
        add_log("ACTION", f"[{self.label}] Left VC.")

    async def set_voice_flags(self, mute: Optional[bool] = None, deaf: Optional[bool] = None):
        if mute is not None:
            self.self_mute = mute
        if deaf is not None:
            self.self_deaf = deaf
        vc = self._get_voice_client()
        if vc and vc.guild:
            await vc.guild.change_voice_state(
                channel=vc.channel,
                self_mute=self.self_mute,
                self_deaf=self.self_deaf,
            )
            add_log("INFO", f"[{self.label}] Voice state updated (mute={self.self_mute}, deaf={self.self_deaf}).")

    async def update_presence(self, presence: str, emoji: str, text: str, clear_status: bool = False):
        if not self._ready:
            add_log("WARN", f"[{self.label}] Worker not ready yet; status queued.")
            self.presence = (presence or "online").lower()
            if clear_status:
                self.custom_emoji = ""
                self.custom_status = ""
            else:
                self.custom_emoji = (emoji or "").strip()
                self.custom_status = (text or "").strip()
            self._update_account_meta(
                presence=self.presence,
                custom_emoji=self.custom_emoji,
                custom_status=self.custom_status,
            )
            return

        self.presence = (presence or "online").lower()
        if clear_status:
            self.custom_emoji = ""
            self.custom_status = ""
            activity = None
        else:
            self.custom_emoji = (emoji or "").strip()
            self.custom_status = (text or "").strip()
            activity = build_custom_activity(self.custom_emoji, self.custom_status)

        try:
            await self.client.change_presence(status=map_presence(self.presence), activity=activity)
            self._update_account_meta(
                presence=self.presence,
                custom_emoji=self.custom_emoji,
                custom_status=self.custom_status,
            )
            add_log("ACTION", f"[{self.label}] Presence updated to {self.presence}.")
        except Exception as exc:
            add_log("ERROR", f"[{self.label}] Status update failed: {exc}")

    async def play_audio(self, source_mode: str, yt_url: str, file_path: str, volume: int, filters: dict):
        async with self._play_lock:
            vc = self._get_voice_client()
            if not vc or not vc.is_connected():
                if self.target_vc_id:
                    await self.join_vc(self.target_guild_id, self.target_vc_id)
                    vc = self._get_voice_client()
            if not vc or not vc.is_connected():
                add_log("ERROR", f"[{self.label}] Not connected to a VC; cannot play.")
                return

            if source_mode == "file":
                if not file_path or not os.path.exists(file_path):
                    add_log("ERROR", f"[{self.label}] Audio file not found.")
                    return
                stream_url = file_path
                before_opts = "-nostdin"
            else:
                if not yt_url:
                    add_log("ERROR", f"[{self.label}] Empty YouTube URL.")
                    return
                stream_url = await self.loop.run_in_executor(None, extract_yt_audio_url, yt_url)
                if not stream_url:
                    return
                before_opts = FFMPEG_BEFORE_OPTS

            if vc.is_playing() or vc.is_paused():
                vc.stop()

            ffmpeg_opts = build_ffmpeg_options(volume, filters)
            source = discord.FFmpegPCMAudio(
                stream_url,
                executable=FFMPEG_BIN,
                before_options=before_opts,
                options=ffmpeg_opts,
            )

            def _after(err):
                if err:
                    add_log("ERROR", f"[{self.label}] Playback error: {err}")
                with LOCK:
                    should_loop = AUDIO_STATE["loop"] and AUDIO_STATE["playing"]
                    sm = AUDIO_STATE["source_mode"]
                    yu = AUDIO_STATE["yt_url"]
                    fp = AUDIO_STATE["audio_file_path"]
                    vol = AUDIO_STATE["volume"]
                    flt = dict(AUDIO_STATE["filters"])
                if should_loop and not self.client.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        self.play_audio(sm, yu, fp, vol, flt), self.loop
                    )

            vc.play(source, after=_after)
            add_log("ACTION", f"[{self.label}] Playing audio ({source_mode}).")

    async def stop_audio(self):
        vc = self._get_voice_client()
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        add_log("WARN", f"[{self.label}] Stopped audio.")

    async def shutdown(self):
        self.stay_247 = False
        try:
            await self.leave_vc()
        except Exception:
            pass
        await self.client.close()


def run_coro(acc_id: str, coro):
    worker = BOT_CLIENTS.get(acc_id)
    if worker and worker.loop.is_running():
        asyncio.run_coroutine_threadsafe(coro, worker.loop)


def iter_targets(target: str) -> List[SelfBotWorker]:
    if target == "ALL":
        return list(BOT_CLIENTS.values())
    w = BOT_CLIENTS.get(target)
    return [w] if w else []


def collect_servers() -> List[dict]:
    seen = {}
    for w in BOT_CLIENTS.values():
        for s in w.get_servers():
            if s["id"] not in seen:
                seen[s["id"]] = s
    return list(seen.values())


def restore_saved_workers():
    with LOCK:
        snapshot = [dict(a) for a in ACCOUNTS]
    for acc in snapshot:
        tok = acc.get("token")
        if not tok:
            continue
        worker = SelfBotWorker(acc["id"], acc.get("username", "Account"), tok)
        worker.stay_247 = bool(acc.get("stay_247", False))
        worker.presence = acc.get("presence", "online")
        worker.custom_emoji = acc.get("custom_emoji", "")
        worker.custom_status = acc.get("custom_status", "")
        if acc.get("target_guild_id"):
            worker.target_guild_id = int(acc["target_guild_id"])
        if acc.get("target_vc_id"):
            worker.target_vc_id = int(acc["target_vc_id"])
        worker.start()


@app.route("/")
@app.route("/index.html")
def index():
    static_index = os.path.join(BASE_DIR, "static", "index.html")
    if os.path.exists(static_index):
        return send_from_directory("static", "index.html")
    root_index = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(root_index):
        return send_from_directory(BASE_DIR, "index.html")
    return "index.html not found", 404


@app.route("/health")
def health():
    return jsonify({"ok": True, "ffmpeg": bool(shutil.which("ffmpeg"))})


@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    with LOCK:
        user = USERS.get(username)
    if not user or not secrets.compare_digest(password, user.get("password", "")):
        return jsonify({"error": "Invalid credentials"}), 401
    token = secrets.token_hex(24)
    role = user.get("role", "user")
    with LOCK:
        SESSIONS[token] = {"username": username, "role": role, "created": time.time()}
    add_log("ACTION", f"Operator '{username}' ({role}) logged in.")
    return jsonify({"token": token, "username": username, "role": role})


@app.route("/api/users", methods=["GET"])
def list_users():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    if auth.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403
    with LOCK:
        out = [{"username": u["username"], "role": u["role"]} for u in USERS.values()]
    return jsonify({"users": out})


@app.route("/api/users", methods=["POST"])
def create_user():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    if auth.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    role = (data.get("role") or "user").strip().lower()
    if role == "admin":
        return jsonify({"error": "Only reseller and user accounts can be created"}), 400
    if role not in CREATABLE_ROLES:
        role = "user"
    if not username or len(password) < 4:
        return jsonify({"error": "Username and password (min 4 chars) required"}), 400
    with LOCK:
        if username in USERS:
            return jsonify({"error": "User already exists"}), 409
        USERS[username] = {"username": username, "password": password, "role": role}
        save_json_file(USERS_FILE, USERS)
    add_log("ACTION", f"Admin '{auth['username']}' created user '{username}' ({role}).")
    return jsonify({"ok": True, "username": username, "role": role})


@app.route("/api/users/<username>", methods=["DELETE"])
def delete_user(username):
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    if auth.get("role") != "admin":
        return jsonify({"error": "Admin access required"}), 403
    if username == auth.get("username"):
        return jsonify({"error": "Cannot delete your own active admin account"}), 400
    with LOCK:
        if username not in USERS:
            return jsonify({"error": "User not found"}), 404
        USERS.pop(username)
        save_json_file(USERS_FILE, USERS)
    add_log("WARN", f"Admin '{auth['username']}' deleted user '{username}'.")
    return jsonify({"ok": True})


@app.route("/api/state")
def get_state():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        audio_safe = {k: v for k, v in AUDIO_STATE.items() if k != "audio_file_path"}
        logs_copy = list(LOGS[-100:])
        vars_copy = dict(VARIABLES)
        accs_copy = [{k: v for k, v in a.items() if k != "token"} for a in ACCOUNTS]
    return jsonify({
        "servers": collect_servers(),
        "accounts": accs_copy,
        "audio": audio_safe,
        "variables": vars_copy,
        "logs": logs_copy,
        "role": auth.get("role", "user"),
    })


@app.route("/api/accounts", methods=["POST"])
def add_accounts():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    lines = data.get("raw_lines") or []
    added = 0
    for raw in lines:
        raw = str(raw).strip()
        if not raw:
            continue
        if ":" in raw:
            label, tok = raw.split(":", 1)
        else:
            label, tok = f"Account_{len(ACCOUNTS)+1}", raw
        label = label.strip() or f"Account_{len(ACCOUNTS)+1}"
        tok = tok.strip()
        if not tok:
            continue
        acc_id = secrets.token_hex(6)
        entry = {
            "id": acc_id,
            "username": label,
            "token": tok,
            "masked": mask_token(tok),
            "connected": False,
            "server_id": "",
            "server_name": "",
            "vc_id": "",
            "vc_name": "",
            "presence": "online",
            "custom_emoji": "",
            "custom_status": "",
            "stay_247": False,
            "target_guild_id": None,
            "target_vc_id": None,
        }
        with LOCK:
            ACCOUNTS.append(entry)
            save_json_file(ACCOUNTS_FILE, ACCOUNTS)
        worker = SelfBotWorker(acc_id, label, tok)
        worker.start()
        added += 1
    add_log("INFO", f"Started {added} account worker(s).")
    return jsonify({"ok": True, "added": added})


@app.route("/api/accounts/<acc_id>", methods=["DELETE"])
def delete_account(acc_id):
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    worker = BOT_CLIENTS.pop(acc_id, None)
    BOT_LOOPS.pop(acc_id, None)
    if worker and worker.loop.is_running():
        asyncio.run_coroutine_threadsafe(worker.shutdown(), worker.loop)
    with LOCK:
        ACCOUNTS[:] = [a for a in ACCOUNTS if a["id"] != acc_id]
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)
    add_log("WARN", f"Removed account {acc_id}.")
    return jsonify({"ok": True})


@app.route("/api/accounts/clear", methods=["POST"])
def clear_accounts():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    for acc_id, worker in list(BOT_CLIENTS.items()):
        if worker.loop.is_running():
            asyncio.run_coroutine_threadsafe(worker.shutdown(), worker.loop)
    BOT_CLIENTS.clear()
    BOT_LOOPS.clear()
    with LOCK:
        ACCOUNTS.clear()
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)
    add_log("WARN", "Cleared all accounts.")
    return jsonify({"ok": True})


@app.route("/api/status/update", methods=["POST"])
def update_status():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    target = data.get("target", "ALL")
    for w in iter_targets(target):
        if "stay_247" in data:
            w.stay_247 = bool(data["stay_247"])
            w._update_account_meta(stay_247=w.stay_247)
        presence = data.get("presence", w.presence)
        emoji = data.get("custom_emoji", w.custom_emoji)
        text = data.get("custom_status", w.custom_status)
        clear_status = bool(data.get("clear_status", False))
        run_coro(w.acc_id, w.update_presence(presence, emoji, text, clear_status))
    return jsonify({"ok": True})


@app.route("/api/vc/action", methods=["POST"])
def vc_action():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    target = data.get("target", "ALL")
    server_id = int(data["server_id"]) if str(data.get("server_id", "")).isdigit() else None
    vc_id = int(data["vc_id"]) if str(data.get("vc_id", "")).isdigit() else None

    for w in iter_targets(target):
        if action == "join" and vc_id:
            run_coro(w.acc_id, w.join_vc(server_id, vc_id))
        elif action == "leave":
            run_coro(w.acc_id, w.leave_vc())
        elif action == "mute":
            run_coro(w.acc_id, w.set_voice_flags(mute=True))
        elif action == "unmute":
            run_coro(w.acc_id, w.set_voice_flags(mute=False))
        elif action == "deafen":
            run_coro(w.acc_id, w.set_voice_flags(deaf=True))
        elif action == "undeafen":
            run_coro(w.acc_id, w.set_voice_flags(deaf=False))
    return jsonify({"ok": True})


@app.route("/api/audio/upload", methods=["POST"])
def audio_upload():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "No file provided"}), 400
    safe = secure_filename(file.filename)
    dest = os.path.join(UPLOAD_DIR, safe)
    file.save(dest)
    with LOCK:
        AUDIO_STATE["audio_file_name"] = safe
        AUDIO_STATE["audio_file_path"] = dest
        AUDIO_STATE["source_mode"] = "file"
    add_log("INFO", f"Uploaded audio file: {safe}")
    return jsonify({"ok": True, "filename": safe})


@app.route("/api/audio/control", methods=["POST"])
def audio_control():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    action = data.get("action", "update")
    target = data.get("target", "ALL")

    with LOCK:
        if "source_mode" in data:
            AUDIO_STATE["source_mode"] = data["source_mode"]
        if "yt_url" in data:
            AUDIO_STATE["yt_url"] = data["yt_url"]
        if "loop" in data:
            AUDIO_STATE["loop"] = bool(data["loop"])
        if "volume" in data:
            AUDIO_STATE["volume"] = int(data["volume"])
        if isinstance(data.get("filters"), dict):
            AUDIO_STATE["filters"].update(data["filters"])

        sm = AUDIO_STATE["source_mode"]
        yu = AUDIO_STATE["yt_url"]
        fp = AUDIO_STATE["audio_file_path"]
        vol = AUDIO_STATE["volume"]
        flt = dict(AUDIO_STATE["filters"])

    if action == "play":
        with LOCK:
            AUDIO_STATE["playing"] = True
        server_id = int(data["server_id"]) if str(data.get("server_id", "")).isdigit() else None
        vc_id = int(data["vc_id"]) if str(data.get("vc_id", "")).isdigit() else None
        for w in iter_targets(target):
            if vc_id:
                w.target_guild_id = server_id
                w.target_vc_id = vc_id
            run_coro(w.acc_id, w.play_audio(sm, yu, fp, vol, flt))
    elif action == "stop":
        with LOCK:
            AUDIO_STATE["playing"] = False
        for w in iter_targets(target):
            run_coro(w.acc_id, w.stop_audio())
    else:
        add_log("INFO", "Updated audio settings.")
    return jsonify({"ok": True})


@app.route("/api/variables", methods=["POST"])
def save_var():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip()
    if not key:
        return jsonify({"error": "Key required"}), 400
    with LOCK:
        VARIABLES[key] = data.get("value", "")
        save_json_file(VARS_FILE, VARIABLES)
    add_log("INFO", f"Saved variable '{key}'.")
    return jsonify({"ok": True})


@app.route("/api/variables/<key>", methods=["DELETE"])
def delete_var(key):
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        VARIABLES.pop(key, None)
        save_json_file(VARS_FILE, VARIABLES)
    add_log("WARN", f"Deleted variable '{key}'.")
    return jsonify({"ok": True})


@app.route("/api/logs/clear", methods=["POST"])
def clear_logs():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        LOGS.clear()
    return jsonify({"ok": True})


init_persistence()
restore_saved_workers()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
