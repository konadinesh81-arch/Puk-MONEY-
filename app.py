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

DEFAULT_ADMIN_USER = os.getenv("DASHBOARD_USER", "HUKUM")
DEFAULT_ADMIN_PASS = os.getenv("DASHBOARD_PASS", "HUKUM143")
MAX_TOTAL_BOTS = int(os.getenv("MAX_TOTAL_BOTS", "100"))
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


def normalize_users_and_accounts():
    changed_u = False
    for uname, u in USERS.items():
        role = u.get("role", "user")
        if role == "reseller" and "max_bots" not in u:
            u["max_bots"] = 0
            changed_u = True
        if role == "user":
            if "owner" not in u:
                u["owner"] = DEFAULT_ADMIN_USER
                changed_u = True
            if "allocated_bots" not in u:
                u["allocated_bots"] = 0
                changed_u = True
    if changed_u:
        save_json_file(USERS_FILE, USERS)

    changed_a = False
    for acc in ACCOUNTS:
        if "owner" not in acc:
            acc["owner"] = DEFAULT_ADMIN_USER
            changed_a = True
        if "assigned_to" not in acc:
            acc["assigned_to"] = ""
            changed_a = True
    if changed_a:
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)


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
    normalize_users_and_accounts()


def get_auth_user():
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "", 1).strip()
    sess = SESSIONS.get(token)
    if not sess:
        return None
    uname = sess["username"]
    with LOCK:
        u = USERS.get(uname)
    if not u:
        return None
    return {
        "username": uname,
        "role": u.get("role", "user"),
        "owner": u.get("owner", ""),
        "max_bots": int(u.get("max_bots", 0) or 0),
        "allocated_bots": int(u.get("allocated_bots", 0) or 0),
    }


def reseller_used_bots(reseller_name: str) -> int:
    return sum(1 for a in ACCOUNTS if a.get("owner") == reseller_name)


def reseller_allocated_to_users(reseller_name: str, exclude_user: str = "") -> int:
    total = 0
    for uname, u in USERS.items():
        if uname == exclude_user:
            continue
        if u.get("role") == "user" and u.get("owner") == reseller_name:
            total += int(u.get("allocated_bots", 0) or 0)
    return total


def user_assigned_bots_count(username: str) -> int:
    return sum(1 for a in ACCOUNTS if a.get("assigned_to") == username)


def get_scoped_accounts(auth: dict) -> List[dict]:
    role = auth.get("role")
    uname = auth.get("username")
    if role == "admin":
        return list(ACCOUNTS)
    if role == "reseller":
        return [a for a in ACCOUNTS if a.get("owner") == uname]
    return [a for a in ACCOUNTS if a.get("assigned_to") == uname]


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


def extract_yt_audio_url(url: str) -> Optional[dict]:
    cookie_file = os.getenv("YTDL_COOKIE_FILE", "")
    base_opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "auto",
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
                    return {
                        "url": info["url"],
                        "headers": info.get("http_headers") or {},
                    }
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
        self._manual_leave = False
        self._play_lock = asyncio.Lock()
        self._vc_lock = asyncio.Lock()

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
                    self._manual_leave = False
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
                if self.stay_247 and self.target_vc_id and not self._manual_leave:
                    vc = self._get_voice_client()
                    if not vc or not vc.is_connected():
                        add_log("WARN", f"[{self.label}] Watchdog rejoining VC {self.target_vc_id}...")
                        joined = await self.join_vc(self.target_guild_id, self.target_vc_id)
                        if joined:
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

    async def join_vc(self, guild_id: Optional[int], vc_id: int) -> bool:
        async with self._vc_lock:
            if not self._ready:
                add_log("WARN", f"[{self.label}] Client not ready yet; cannot join VC.")
                return False
            channel = self.client.get_channel(vc_id)
            if not channel or not isinstance(channel, discord.VoiceChannel):
                add_log("ERROR", f"[{self.label}] Voice channel {vc_id} not found.")
                return False

            self._manual_leave = False
            self.target_guild_id = channel.guild.id
            self.target_vc_id = channel.id

            try:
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
                vc = self._get_voice_client()
                if not vc or not vc.is_connected():
                    add_log("ERROR", f"[{self.label}] VC connection did not stay active.")
                    return False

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
                return True
            except Exception as exc:
                add_log("ERROR", f"[{self.label}] Failed to join VC {channel.name}: {exc}")
                return False

    async def leave_vc(self):
        async with self._vc_lock:
            self._manual_leave = True
            self.target_vc_id = None
            vc = self._get_voice_client()
            if vc:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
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
                    joined = await self.join_vc(self.target_guild_id, self.target_vc_id)
                    if not joined:
                        with LOCK:
                            AUDIO_STATE["playing"] = False
                        return
                    vc = self._get_voice_client()
            if not vc or not vc.is_connected():
                add_log("ERROR", f"[{self.label}] Not connected to a VC; cannot play.")
                with LOCK:
                    AUDIO_STATE["playing"] = False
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
                extracted = await self.loop.run_in_executor(None, extract_yt_audio_url, yt_url)
                if not extracted:
                    with LOCK:
                        AUDIO_STATE["playing"] = False
                    return
                stream_url = extracted["url"]
                ua = extracted["headers"].get("User-Agent")
                ua_opt = f' -user_agent "{ua}"' if ua else ""
                before_opts = f"{FFMPEG_BEFORE_OPTS}{ua_opt}"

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
                current_vc = self._get_voice_client()
                if not current_vc or not current_vc.is_connected() or self._manual_leave:
                    return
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


def iter_scoped_targets(auth: dict, target: str) -> List[SelfBotWorker]:
    allowed_ids = [a["id"] for a in get_scoped_accounts(auth)]
    if target == "ALL":
        return [BOT_CLIENTS[aid] for aid in allowed_ids if aid in BOT_CLIENTS]
    if target in allowed_ids and target in BOT_CLIENTS:
        return [BOT_CLIENTS[target]]
    return []


def collect_servers(scoped_accounts: List[dict]) -> List[dict]:
    allowed = {a["id"] for a in scoped_accounts}
    seen = {}
    for aid, w in BOT_CLIENTS.items():
        if aid not in allowed:
            continue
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
    return jsonify({"ok": True, "ffmpeg": bool(shutil.which("ffmpeg")), "max_total_bots": MAX_TOTAL_BOTS})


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
    role = auth.get("role")
    uname = auth.get("username")
    if role not in ("admin", "reseller"):
        return jsonify({"error": "Insufficient permissions"}), 403

    with LOCK:
        out = []
        for u_name, u in USERS.items():
            u_role = u.get("role", "user")
            if role == "reseller" and not (u_role == "user" and u.get("owner") == uname):
                continue
            out.append({
                "username": u_name,
                "role": u_role,
                "owner": u.get("owner", ""),
                "max_bots": int(u.get("max_bots", 0) or 0),
                "allocated_bots": int(u.get("allocated_bots", 0) or 0),
                "assigned_count": user_assigned_bots_count(u_name),
                "used_bots": reseller_used_bots(u_name) if u_role == "reseller" else 0,
            })
    return jsonify({"users": out, "max_total_bots": MAX_TOTAL_BOTS})


@app.route("/api/users", methods=["POST"])
def create_user():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    actor_role = auth.get("role")
    actor_name = auth.get("username")
    if actor_role not in ("admin", "reseller"):
        return jsonify({"error": "Insufficient permissions"}), 403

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

    quota = max(0, int(data.get("quota", 0) or 0))

    with LOCK:
        if username in USERS:
            return jsonify({"error": "User already exists"}), 409

        if actor_role == "admin":
            if role == "reseller":
                current_reseller_caps = sum(
                    int(u.get("max_bots", 0) or 0)
                    for u in USERS.values()
                    if u.get("role") == "reseller"
                )
                if current_reseller_caps + quota > MAX_TOTAL_BOTS:
                    return jsonify({
                        "error": f"Exceeds global limit ({MAX_TOTAL_BOTS}). Available: {MAX_TOTAL_BOTS - current_reseller_caps}"
                    }), 400
                USERS[username] = {
                    "username": username,
                    "password": password,
                    "role": "reseller",
                    "max_bots": quota,
                }
            else:
                USERS[username] = {
                    "username": username,
                    "password": password,
                    "role": "user",
                    "owner": actor_name,
                    "allocated_bots": quota,
                }
        else:
            if role != "user":
                return jsonify({"error": "Resellers can only create user accounts"}), 403
            reseller_cap = int(USERS[actor_name].get("max_bots", 0) or 0)
            already_alloc = reseller_allocated_to_users(actor_name)
            if already_alloc + quota > reseller_cap:
                return jsonify({
                    "error": f"Exceeds your reseller quota ({reseller_cap}). Available to allocate: {reseller_cap - already_alloc}"
                }), 400
            USERS[username] = {
                "username": username,
                "password": password,
                "role": "user",
                "owner": actor_name,
                "allocated_bots": quota,
            }
        save_json_file(USERS_FILE, USERS)

    add_log("ACTION", f"'{actor_name}' created '{username}' ({role}, quota={quota}).")
    return jsonify({"ok": True, "username": username, "role": role, "quota": quota})


@app.route("/api/users/<username>/quota", methods=["POST"])
def update_quota(username):
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    actor_role = auth.get("role")
    actor_name = auth.get("username")
    if actor_role not in ("admin", "reseller"):
        return jsonify({"error": "Insufficient permissions"}), 403

    data = request.get_json(silent=True) or {}
    quota = max(0, int(data.get("quota", 0) or 0))

    with LOCK:
        target = USERS.get(username)
        if not target:
            return jsonify({"error": "User not found"}), 404
        t_role = target.get("role")

        if actor_role == "admin" and t_role == "reseller":
            used = reseller_used_bots(username)
            if quota < used:
                return jsonify({"error": f"Quota cannot be lower than currently owned bots ({used})"}), 400
            other_caps = sum(
                int(u.get("max_bots", 0) or 0)
                for n, u in USERS.items()
                if n != username and u.get("role") == "reseller"
            )
            if other_caps + quota > MAX_TOTAL_BOTS:
                return jsonify({"error": f"Exceeds global limit ({MAX_TOTAL_BOTS})"}), 400
            target["max_bots"] = quota
        elif t_role == "user" and (actor_role == "admin" or target.get("owner") == actor_name):
            owner = target.get("owner")
            assigned = user_assigned_bots_count(username)
            if quota < assigned:
                return jsonify({"error": f"Quota cannot be lower than assigned bots ({assigned})"}), 400
            if owner in USERS and USERS[owner].get("role") == "reseller":
                cap = int(USERS[owner].get("max_bots", 0) or 0)
                others = reseller_allocated_to_users(owner, exclude_user=username)
                if others + quota > cap:
                    return jsonify({"error": f"Exceeds reseller quota ({cap})"}), 400
            target["allocated_bots"] = quota
        else:
            return jsonify({"error": "Forbidden"}), 403
        save_json_file(USERS_FILE, USERS)

    add_log("ACTION", f"'{actor_name}' updated quota for '{username}' to {quota}.")
    return jsonify({"ok": True, "username": username, "quota": quota})


@app.route("/api/users/<username>", methods=["DELETE"])
def delete_user(username):
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    actor_role = auth.get("role")
    actor_name = auth.get("username")
    if username == actor_name:
        return jsonify({"error": "Cannot delete your own active account"}), 400

    with LOCK:
        target = USERS.get(username)
        if not target:
            return jsonify({"error": "User not found"}), 404
        if actor_role == "reseller" and not (target.get("role") == "user" and target.get("owner") == actor_name):
            return jsonify({"error": "Forbidden"}), 403
        if actor_role not in ("admin", "reseller"):
            return jsonify({"error": "Forbidden"}), 403

        for acc in ACCOUNTS:
            if acc.get("assigned_to") == username:
                acc["assigned_to"] = ""
        USERS.pop(username)
        save_json_file(USERS_FILE, USERS)
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    add_log("WARN", f"'{actor_name}' deleted user '{username}'.")
    return jsonify({"ok": True})


@app.route("/api/state")
def get_state():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        scoped = get_scoped_accounts(auth)
        audio_safe = {k: v for k, v in AUDIO_STATE.items() if k != "audio_file_path"}
        logs_copy = list(LOGS[-100:])
        vars_copy = dict(VARIABLES)
        accs_copy = [{k: v for k, v in a.items() if k != "token"} for a in scoped]
        users_for_assign = [
            {"username": n, "allocated_bots": int(u.get("allocated_bots", 0) or 0)}
            for n, u in USERS.items()
            if u.get("role") == "user" and (auth["role"] == "admin" or u.get("owner") == auth["username"])
        ]
        quota_info = {
            "max_total_bots": MAX_TOTAL_BOTS,
            "total_bots": len(ACCOUNTS),
            "my_max_bots": auth["max_bots"],
            "my_used_bots": reseller_used_bots(auth["username"]) if auth["role"] == "reseller" else len(scoped),
            "my_allocated_bots": auth["allocated_bots"],
        }
    return jsonify({
        "servers": collect_servers(scoped),
        "accounts": accs_copy,
        "users_for_assign": users_for_assign,
        "quota": quota_info,
        "audio": audio_safe,
        "variables": vars_copy,
        "logs": logs_copy,
        "role": auth.get("role", "user"),
        "username": auth.get("username", ""),
    })


@app.route("/api/accounts", methods=["POST"])
def add_accounts():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    role = auth.get("role")
    uname = auth.get("username")
    if role == "user":
        return jsonify({"error": "Users cannot add raw bot tokens; contact your reseller"}), 403

    data = request.get_json(silent=True) or {}
    lines = [str(x).strip() for x in (data.get("raw_lines") or []) if str(x).strip()]
    assign_to = (data.get("assign_to") or "").strip()

    to_start = []
    with LOCK:
        if assign_to:
            target_u = USERS.get(assign_to)
            if not target_u or target_u.get("role") != "user":
                return jsonify({"error": "Invalid assign_to user"}), 400
            if role == "reseller" and target_u.get("owner") != uname:
                return jsonify({"error": "You can only assign to users under your reseller account"}), 403

        parsed = []
        for raw in lines:
            if ":" in raw:
                label, tok = raw.split(":", 1)
            else:
                label, tok = f"Account_{len(ACCOUNTS) + len(parsed) + 1}", raw
            label = label.strip() or f"Account_{len(ACCOUNTS) + len(parsed) + 1}"
            tok = tok.strip()
            if tok:
                parsed.append((label, tok))

        if not parsed:
            return jsonify({"error": "No valid tokens provided"}), 400

        if len(ACCOUNTS) + len(parsed) > MAX_TOTAL_BOTS:
            return jsonify({"error": f"Global bot limit ({MAX_TOTAL_BOTS}) exceeded"}), 400

        if role == "reseller":
            cap = int(USERS[uname].get("max_bots", 0) or 0)
            used = reseller_used_bots(uname)
            if used + len(parsed) > cap:
                return jsonify({"error": f"Reseller quota ({cap}) exceeded. Used: {used}"}), 400

        if assign_to:
            u_alloc = int(USERS[assign_to].get("allocated_bots", 0) or 0)
            u_assigned = user_assigned_bots_count(assign_to)
            if u_assigned + len(parsed) > u_alloc:
                return jsonify({"error": f"User quota ({u_alloc}) exceeded. Assigned: {u_assigned}"}), 400

        for label, tok in parsed:
            acc_id = secrets.token_hex(6)
            entry = {
                "id": acc_id,
                "username": label,
                "token": tok,
                "masked": mask_token(tok),
                "owner": uname if role == "reseller" else DEFAULT_ADMIN_USER,
                "assigned_to": assign_to,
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
            ACCOUNTS.append(entry)
            to_start.append((acc_id, label, tok))
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    for acc_id, label, tok in to_start:
        SelfBotWorker(acc_id, label, tok).start()

    add_log("INFO", f"'{uname}' started {len(to_start)} account worker(s).")
    return jsonify({"ok": True, "added": len(to_start)})


@app.route("/api/accounts/<acc_id>/assign", methods=["POST"])
def assign_account(acc_id):
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    role = auth.get("role")
    uname = auth.get("username")
    if role == "user":
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    assign_to = (data.get("assign_to") or "").strip()

    with LOCK:
        acc = next((a for a in ACCOUNTS if a["id"] == acc_id), None)
        if not acc:
            return jsonify({"error": "Account not found"}), 404
        if role == "reseller" and acc.get("owner") != uname:
            return jsonify({"error": "Forbidden"}), 403

        if assign_to:
            target_u = USERS.get(assign_to)
            if not target_u or target_u.get("role") != "user":
                return jsonify({"error": "Invalid user"}), 400
            if role == "reseller" and target_u.get("owner") != uname:
                return jsonify({"error": "Forbidden"}), 403
            if acc.get("assigned_to") != assign_to:
                alloc = int(target_u.get("allocated_bots", 0) or 0)
                used = user_assigned_bots_count(assign_to)
                if used + 1 > alloc:
                    return jsonify({"error": f"User quota ({alloc}) exceeded"}), 400
        acc["assigned_to"] = assign_to
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    add_log("INFO", f"'{uname}' assigned account {acc_id} -> '{assign_to or 'unassigned'}'.")
    return jsonify({"ok": True})


@app.route("/api/accounts/<acc_id>", methods=["DELETE"])
def delete_account(acc_id):
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    role = auth.get("role")
    uname = auth.get("username")

    with LOCK:
        acc = next((a for a in ACCOUNTS if a["id"] == acc_id), None)
        if not acc:
            return jsonify({"error": "Account not found"}), 404
        if role == "reseller" and acc.get("owner") != uname:
            return jsonify({"error": "Forbidden"}), 403
        if role == "user" and acc.get("assigned_to") != uname:
            return jsonify({"error": "Forbidden"}), 403
        ACCOUNTS[:] = [a for a in ACCOUNTS if a["id"] != acc_id]
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    worker = BOT_CLIENTS.pop(acc_id, None)
    BOT_LOOPS.pop(acc_id, None)
    if worker and worker.loop.is_running():
        asyncio.run_coroutine_threadsafe(worker.shutdown(), worker.loop)
    add_log("WARN", f"Removed account {acc_id}.")
    return jsonify({"ok": True})


@app.route("/api/accounts/clear", methods=["POST"])
def clear_accounts():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    role = auth.get("role")
    uname = auth.get("username")
    if role == "user":
        return jsonify({"error": "Forbidden"}), 403

    with LOCK:
        if role == "admin":
            removed_ids = [a["id"] for a in ACCOUNTS]
            ACCOUNTS.clear()
        else:
            removed_ids = [a["id"] for a in ACCOUNTS if a.get("owner") == uname]
            ACCOUNTS[:] = [a for a in ACCOUNTS if a.get("owner") != uname]
        save_json_file(ACCOUNTS_FILE, ACCOUNTS)

    for aid in removed_ids:
        worker = BOT_CLIENTS.pop(aid, None)
        BOT_LOOPS.pop(aid, None)
        if worker and worker.loop.is_running():
            asyncio.run_coroutine_threadsafe(worker.shutdown(), worker.loop)
    add_log("WARN", f"'{uname}' cleared {len(removed_ids)} account(s).")
    return jsonify({"ok": True, "cleared": len(removed_ids)})


@app.route("/api/status/update", methods=["POST"])
def update_status():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    target = data.get("target", "ALL")
    for w in iter_scoped_targets(auth, target):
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
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    target = data.get("target", "ALL")
    server_id = int(data["server_id"]) if str(data.get("server_id", "")).isdigit() else None
    vc_id = int(data["vc_id"]) if str(data.get("vc_id", "")).isdigit() else None

    for w in iter_scoped_targets(auth, target):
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
    auth = get_auth_user()
    if not auth:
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
    auth = get_auth_user()
    if not auth:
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
        server_id = int(data["server_id"]) if str(data.get("server_id", "")).isdigit() else None
        vc_id = int(data["vc_id"]) if str(data.get("vc_id", "")).isdigit() else None
        targets = iter_scoped_targets(auth, target)
        if not targets:
            return jsonify({"error": "No target accounts available"}), 400

        with LOCK:
            AUDIO_STATE["playing"] = True

        async def _join_and_play(worker: SelfBotWorker):
            if vc_id:
                worker.target_guild_id = server_id
                worker.target_vc_id = vc_id
                joined = await worker.join_vc(server_id, vc_id)
                if not joined:
                    with LOCK:
                        AUDIO_STATE["playing"] = False
                    return
            await worker.play_audio(sm, yu, fp, vol, flt)

        for w in targets:
            run_coro(w.acc_id, _join_and_play(w))
    elif action == "stop":
        with LOCK:
            AUDIO_STATE["playing"] = False
        for w in iter_scoped_targets(auth, target):
            run_coro(w.acc_id, w.stop_audio())
    else:
        add_log("INFO", "Updated audio settings.")
    return jsonify({"ok": True})


@app.route("/api/variables", methods=["POST"])
def save_var():
    auth = get_auth_user()
    if not auth:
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
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        VARIABLES.pop(key, None)
        save_json_file(VARS_FILE, VARIABLES)
    add_log("WARN", f"Deleted variable '{key}'.")
    return jsonify({"ok": True})


@app.route("/api/logs/clear", methods=["POST"])
def clear_logs():
    auth = get_auth_user()
    if not auth:
        return jsonify({"error": "Unauthorized"}), 401
    with LOCK:
        LOGS.clear()
    return jsonify({"ok": True})


init_persistence()
restore_saved_workers()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
