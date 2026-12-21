import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import discord
import requests
import yt_dlp
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = BASE_DIR / "uploads"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

USERS_FILE = DATA_DIR / "users.json"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
VARIABLES_FILE = DATA_DIR / "variables.json"

DEFAULT_ADMIN_USER = os.environ.get("DASHBOARD_USER", "HUKUM").strip() or "HUKUM"
MAX_TOTAL_BOTS = int(os.environ.get("MAX_TOTAL_BOTS", "100"))
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
TOKEN_TTL_SECONDS = int(os.environ.get("TOKEN_TTL_SECONDS", str(60 * 60 * 24 * 7)))
YTDL_COOKIE_FILE = os.environ.get("YTDL_COOKIE_FILE", "").strip()

VALID_ROLES = {"admin", "reseller", "user"}
VALID_PRESENCES = {"online", "idle", "dnd", "invisible"}
VALID_FILTERS = {"none", "bass_boost", "nightcore", "distortion", "mono"}

# ---------------------------------------------------------------------------
# Atomic Persistence & Thread-Safe State
# ---------------------------------------------------------------------------
STATE_LOCK = threading.RLock()
LOGS_LOCK = threading.RLock()
LOGS: List[Dict[str, Any]] = []
MAX_LOGS = 500


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    data = json.dumps(payload, indent=2, ensure_ascii=False)
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def add_log(level: str, message: str, account_id: Optional[str] = None, owner: Optional[str] = None) -> None:
    entry = {
        "id": uuid.uuid4().hex[:10],
        "ts": now_iso(),
        "level": level.upper(),
        "message": message,
        "account_id": account_id,
        "owner": owner,
    }
    with LOGS_LOCK:
        LOGS.append(entry)
        if len(LOGS) > MAX_LOGS:
            del LOGS[: len(LOGS) - MAX_LOGS]


def init_users() -> Dict[str, Dict[str, Any]]:
    if USERS_FILE.exists():
        users = read_json(USERS_FILE, {})
        if isinstance(users, dict) and users:
            return users

    env_pass = os.environ.get("DASHBOARD_PASS", "").strip()
    if env_pass:
        password = env_pass
        source = "env"
    else:
        password = secrets.token_urlsafe(12)
        source = "generated"

    users = {
        DEFAULT_ADMIN_USER: {
            "username": DEFAULT_ADMIN_USER,
            "password_hash": generate_password_hash(password),
            "role": "admin",
            "quota": MAX_TOTAL_BOTS,
            "owner": None,
            "created_at": now_iso(),
        }
    }
    atomic_write_json(USERS_FILE, users)
    if source == "generated":
        print(f"[SETUP] First-run admin created -> user: {DEFAULT_ADMIN_USER} | pass: {password}", flush=True)
    add_log("INFO", f"Initialized first-run admin account '{DEFAULT_ADMIN_USER}'.")
    return users


USERS: Dict[str, Dict[str, Any]] = init_users()
ACCOUNTS_META: Dict[str, Dict[str, Any]] = read_json(ACCOUNTS_FILE, {})
VARIABLES: Dict[str, str] = read_json(VARIABLES_FILE, {})


def save_users() -> None:
    atomic_write_json(USERS_FILE, USERS)


def save_accounts_meta() -> None:
    atomic_write_json(ACCOUNTS_FILE, {k: dict(v) for k, v in ACCOUNTS_META.items()})


def save_variables() -> None:
    atomic_write_json(VARIABLES_FILE, VARIABLES)


# ---------------------------------------------------------------------------
# Token Sanitization & Official Bot Preflight
# ---------------------------------------------------------------------------
def clean_bot_token(raw: str) -> str:
    token = (raw or "").strip()
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        token = token[1:-1].strip()
    for prefix in ("Bot ", "bot ", "Bearer ", "bearer "):
        if token.startswith(prefix):
            token = token[len(prefix) :].strip()
    return token


def parse_label_and_token(line: str) -> Tuple[Optional[str], str]:
    raw = (line or "").strip()
    if not raw:
        return None, ""
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        prefix_clean = prefix.strip()
        rest_clean = clean_bot_token(rest)
        if prefix_clean and rest_clean and "." in rest_clean and len(prefix_clean) <= 40:
            return prefix_clean, rest_clean
    return None, clean_bot_token(raw)


def verify_bot_token_rest(token: str) -> Tuple[bool, Dict[str, Any], str]:
    if not token:
        return False, {}, "Empty token"
    headers = {"Authorization": f"Bot {token}", "Accept": "application/json"}
    try:
        resp = requests.get("https://discord.com/api/v10/users/@me", headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            info = {
                "id": str(data.get("id", "")),
                "username": str(data.get("username", "")),
                "discriminator": str(data.get("discriminator", "0")),
            }
            return True, info, ""
        if resp.status_code == 401:
            return False, {}, "401 Unauthorized (invalid/revoked bot token)"
        return False, {}, f"HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as exc:
        return False, {}, f"REST check failed: {exc}"


# ---------------------------------------------------------------------------
# Signed Bearer Tokens for API Auth
# ---------------------------------------------------------------------------
def issue_auth_token(username: str, role: str) -> str:
    exp = int(time.time()) + TOKEN_TTL_SECONDS
    payload = f"{username}|{role}|{exp}".encode("utf-8")
    sig = hmac.new(SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{encoded}.{sig}"


def verify_auth_token(token: str) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    try:
        encoded, sig = token.rsplit(".", 1)
        padded = encoded + "=" * (-len(encoded) % 4)
        payload = base64.urlsafe_b64decode(padded.encode("ascii"))
        expected_sig = hmac.new(SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        username, role, exp_str = payload.decode("utf-8").split("|")
        if int(time.time()) > int(exp_str):
            return None
        with STATE_LOCK:
            user_rec = USERS.get(username)
            if not user_rec:
                return None
            return {"username": username, "role": user_rec.get("role", role)}
    except Exception:
        return None


# ---------------------------------------------------------------------------
# FFmpeg & yt-dlp Helpers
# ---------------------------------------------------------------------------
def build_ffmpeg_options(audio_filter: str, volume: float, is_stream: bool = True) -> Tuple[str, str]:
    before_parts = ["-nostdin"]
    if is_stream:
        before_parts.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    before_options = " ".join(before_parts)

    filters: List[str] = []
    vol = max(0.0, min(2.5, float(volume)))
    if audio_filter == "bass_boost":
        filters.append("bass=g=12:f=110:w=0.6")
    elif audio_filter == "nightcore":
        filters.append("asetrate=48000*1.25,aresample=48000,atempo=1.02")
    elif audio_filter == "distortion":
        filters.append("acrusher=level_in=8:level_out=10:bits=6:mode=log:aa=1")
    elif audio_filter == "mono":
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")

    filters.append(f"volume={vol:.2f}")
    return before_options, f'-vn -af "{",".join(filters)}"'


def resolve_ytdl_stream(url: str) -> Tuple[str, str]:
    clients = ["android", "web_safari", "web"]
    last_err: Optional[Exception] = None
    for client in clients:
        ydl_opts: Dict[str, Any] = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "default_search": "ytsearch",
            "extractor_args": {"youtube": {"player_client": [client]}},
        }
        if YTDL_COOKIE_FILE and os.path.exists(YTDL_COOKIE_FILE):
            ydl_opts["cookiefile"] = YTDL_COOKIE_FILE
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if "entries" in info and info["entries"]:
                    info = info["entries"][0]
                stream_url = info.get("url")
                title = info.get("title") or url
                if stream_url:
                    return stream_url, title
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"yt-dlp failed across clients {clients}: {last_err}")


# ---------------------------------------------------------------------------
# Official Bot Worker
# ---------------------------------------------------------------------------
class OfficialBotWorker:
    def __init__(self, acc_id: str, meta: Dict[str, Any]) -> None:
        self.acc_id = acc_id
        self.meta = meta
        self.token = clean_bot_token(meta.get("token", ""))
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.client: Optional[discord.Client] = None
        self.ready_event = threading.Event()
        self.stop_event = threading.Event()
        self.status = "starting"
        self.last_error: Optional[str] = None
        self.user_info: Dict[str, Any] = {}
        self.vc_lock = asyncio.Lock()
        self.play_lock = asyncio.Lock()
        self.manual_leave = False
        self.target_guild_id: Optional[int] = None
        self.target_channel_id: Optional[int] = None
        self.self_mute = False
        self.audio_state: Dict[str, Any] = {
            "source": None,
            "title": None,
            "is_file": False,
            "loop": False,
            "volume": 1.0,
            "filter": "none",
            "playing": False,
        }
        self._watchdog_task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run_thread, name=f"bot-{self.acc_id}", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.status = "stopped"
        if self.loop and not self.loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
                fut.result(timeout=8)
            except Exception:
                pass

    async def _shutdown(self) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        if self.client:
            for vc in list(self.client.voice_clients):
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            try:
                await self.client.close()
            except Exception:
                pass

    def _build_client(self) -> discord.Client:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True
        return discord.Client(intents=intents)

    def _run_thread(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._runner())
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            except Exception:
                pass
            self.loop.close()

    async def _runner(self) -> None:
        backoff = 5
        owner = self.meta.get("owner")

        ok, info, err = await asyncio.to_thread(verify_bot_token_rest, self.token)
        if ok:
            self.user_info = info
            add_log("INFO", f"Bot token verified for {info.get('username')} ({self.acc_id}).", self.acc_id, owner)
        else:
            self.status = "auth_failed"
            self.last_error = err
            add_log("ERROR", f"Bot token rejected for {self.acc_id}: {err}", self.acc_id, owner)
            if "401" in err or "Empty token" in err:
                return

        while not self.stop_event.is_set():
            self.client = self._build_client()
            client = self.client

            @client.event
            async def on_ready() -> None:
                self.status = "online"
                self.last_error = None
                self.ready_event.set()
                u = client.user
                self.user_info = {
                    "id": str(getattr(u, "id", self.user_info.get("id", ""))),
                    "username": str(getattr(u, "name", self.user_info.get("username", ""))),
                    "discriminator": str(getattr(u, "discriminator", "0")),
                }
                add_log("INFO", f"Bot online as {self.user_info['username']} ({self.acc_id}).", self.acc_id, owner)
                await self._apply_saved_presence()
                if self._watchdog_task is None or self._watchdog_task.done():
                    self._watchdog_task = asyncio.create_task(self._vc_watchdog())

            try:
                await client.start(self.token)
                break
            except discord.LoginFailure as exc:
                self.status = "login_failed"
                self.last_error = f"LoginFailure: {exc}"
                add_log("ERROR", f"LoginFailure for {self.acc_id}: {exc}", self.acc_id, owner)
                break
            except Exception as exc:
                self.status = "reconnecting"
                self.last_error = f"{type(exc).__name__}: {exc}"
                add_log("WARN", f"Gateway retry in {backoff}s for {self.acc_id}: {self.last_error}", self.acc_id, owner)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)

    def run_coro(self, coro: Any, timeout: float = 45.0) -> Any:
        if not self.loop or self.loop.is_closed():
            raise RuntimeError("Bot event loop is not running.")
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def invite_url(self) -> str:
        app_id = self.user_info.get("id")
        if not app_id:
            return ""
        return f"https://discord.com/oauth2/authorize?client_id={app_id}&scope=bot&permissions=36700160"

    async def _apply_saved_presence(self) -> None:
        if not self.client or not self.client.user:
            return
        status_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }
        status_enum = status_map.get(self.meta.get("presence", "online"), discord.Status.online)
        custom_text = (self.meta.get("custom_status") or "").strip()
        emoji = (self.meta.get("custom_emoji") or "").strip()
        activity = discord.Game(name=f"{emoji} {custom_text}".strip()) if (custom_text or emoji) else None
        try:
            await self.client.change_presence(status=status_enum, activity=activity)
        except Exception as exc:
            self.last_error = f"Presence error: {exc}"

    async def update_presence(self, presence: str, custom_status: str, custom_emoji: str, clear_status: bool, stay_247: bool) -> None:
        if clear_status:
            self.meta["custom_status"] = ""
            self.meta["custom_emoji"] = ""
        else:
            self.meta["custom_status"] = custom_status or ""
            self.meta["custom_emoji"] = custom_emoji or ""
        if presence in VALID_PRESENCES:
            self.meta["presence"] = presence
        self.meta["stay_247"] = bool(stay_247)
        await self._apply_saved_presence()

    def get_guilds_and_vcs(self) -> List[Dict[str, Any]]:
        client = self.client
        if not client or not client.is_ready():
            return []
        out = []
        for guild in client.guilds:
            vcs = [{"id": str(ch.id), "name": ch.name} for ch in guild.voice_channels]
            for st in guild.stage_channels:
                vcs.append({"id": str(st.id), "name": f"[Stage] {st.name}"})
            out.append({"id": str(guild.id), "name": guild.name, "voice_channels": vcs})
        return out

    async def vc_action(self, action: str, guild_id: Optional[str] = None, channel_id: Optional[str] = None) -> Dict[str, Any]:
        client = self.client
        if not client or not client.is_ready():
            return {"ok": False, "error": "Bot not ready."}

        async with self.vc_lock:
            if action == "join":
                if not guild_id or not channel_id:
                    return {"ok": False, "error": "guild_id and channel_id are required."}
                guild = client.get_guild(int(guild_id))
                if not guild:
                    return {"ok": False, "error": "Guild not found."}
                channel = guild.get_channel(int(channel_id))
                if not channel:
                    return {"ok": False, "error": "Voice channel not found."}

                self.manual_leave = False
                self.target_guild_id = guild.id
                self.target_channel_id = channel.id

                existing = discord.utils.get(client.voice_clients, guild=guild)
                if existing and existing.is_connected():
                    await existing.move_to(channel)
                    vc = existing
                else:
                    if existing:
                        await existing.disconnect(force=True)
                    vc = await channel.connect(timeout=30.0, reconnect=True, self_mute=self.self_mute)
                return {"ok": bool(vc and vc.is_connected()), "guild_id": str(guild.id), "channel_id": str(channel.id)}

            if action == "leave":
                self.manual_leave = True
                for vc in list(client.voice_clients):
                    if not guild_id or str(vc.guild.id) == str(guild_id):
                        await vc.disconnect(force=True)
                return {"ok": True}

            if action in ("mute", "unmute"):
                self.self_mute = action == "mute"
                for vc in list(client.voice_clients):
                    if not guild_id or str(vc.guild.id) == str(guild_id):
                        await vc.guild.change_voice_state(channel=vc.channel, self_mute=self.self_mute)
                return {"ok": True, "self_mute": self.self_mute}

            return {"ok": False, "error": f"Unsupported official bot VC action: {action}"}

    async def _vc_watchdog(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(6)
            if not self.meta.get("stay_247") or self.manual_leave or not self.target_guild_id or not self.target_channel_id:
                continue
            client = self.client
            if not client or not client.is_ready():
                continue
            guild = client.get_guild(self.target_guild_id)
            if not guild:
                continue
            vc = discord.utils.get(client.voice_clients, guild=guild)
            if vc is None or not vc.is_connected():
                async with self.vc_lock:
                    channel = guild.get_channel(self.target_channel_id)
                    if channel:
                        try:
                            await channel.connect(timeout=30.0, reconnect=True, self_mute=self.self_mute)
                            add_log("INFO", f"Watchdog reconnected {self.acc_id} to {channel.name}.", self.acc_id)
                        except Exception as exc:
                            self.last_error = f"Watchdog reconnect failed: {exc}"

    async def audio_control(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        client = self.client
        if not client or not client.is_ready():
            return {"ok": False, "error": "Bot not ready."}

        async with self.play_lock:
            vc = client.voice_clients[0] if client.voice_clients else None
            if payload.get("guild_id"):
                match = discord.utils.get(client.voice_clients, guild__id=int(payload["guild_id"]))
                if match:
                    vc = match

            if action == "stop":
                self.audio_state["loop"] = False
                self.audio_state["playing"] = False
                if vc and vc.is_playing():
                    vc.stop()
                return {"ok": True, "audio": dict(self.audio_state)}
            if action == "pause":
                if vc and vc.is_playing():
                    vc.pause()
                    self.audio_state["playing"] = False
                return {"ok": True, "audio": dict(self.audio_state)}
            if action == "resume":
                if vc and vc.is_paused():
                    vc.resume()
                    self.audio_state["playing"] = True
                return {"ok": True, "audio": dict(self.audio_state)}

            if "loop" in payload:
                self.audio_state["loop"] = bool(payload["loop"])
            if "volume" in payload:
                self.audio_state["volume"] = max(0.0, min(2.5, float(payload["volume"])))
            if "filter" in payload and payload["filter"] in VALID_FILTERS:
                self.audio_state["filter"] = payload["filter"]

            if action == "play":
                if not vc or not vc.is_connected():
                    return {"ok": False, "error": "Bot is not connected to a voice channel."}
                source = (payload.get("source") or self.audio_state.get("source") or "").strip()
                is_file = bool(payload.get("is_file", self.audio_state.get("is_file", False)))
                if not source:
                    return {"ok": False, "error": "No audio source specified."}
                if is_file:
                    stream_target, title, is_stream = source, payload.get("title") or source, False
                else:
                    stream_target, title = await asyncio.to_thread(resolve_ytdl_stream, source)
                    is_stream = True

                self.audio_state.update({"source": source, "title": title, "is_file": is_file})
                before_opts, ffmpeg_opts = build_ffmpeg_options(self.audio_state["filter"], self.audio_state["volume"], is_stream)

                def _after_play(err: Optional[Exception]) -> None:
                    if err:
                        self.last_error = f"Playback error: {err}"
                    self.audio_state["playing"] = False
                    if self.audio_state.get("loop") and not self.stop_event.is_set():
                        try:
                            asyncio.run_coroutine_threadsafe(self.audio_control("play", {"guild_id": str(vc.guild.id)}), self.loop)
                        except Exception:
                            pass

                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                vc.play(discord.FFmpegPCMAudio(stream_target, before_options=before_opts, options=ffmpeg_opts), after=_after_play)
                self.audio_state["playing"] = True
                return {"ok": True, "audio": dict(self.audio_state)}

            if action in ("configure", "filter", "volume") and vc and (vc.is_playing() or vc.is_paused()) and self.audio_state.get("source"):
                return await self.audio_control("play", {"guild_id": str(vc.guild.id)})

            return {"ok": True, "audio": dict(self.audio_state)}


WORKERS: Dict[str, OfficialBotWorker] = {}


def spawn_worker(acc_id: str, meta: Dict[str, Any]) -> OfficialBotWorker:
    worker = OfficialBotWorker(acc_id, meta)
    WORKERS[acc_id] = worker
    worker.start()
    return worker


# ---------------------------------------------------------------------------
# Quota & RBAC Helpers
# ---------------------------------------------------------------------------
def get_scoped_account_ids(user: Dict[str, Any]) -> List[str]:
    role, username = user["role"], user["username"]
    with STATE_LOCK:
        if role == "admin":
            return list(ACCOUNTS_META.keys())
        if role == "reseller":
            managed = {username} | {u for u, r in USERS.items() if r.get("owner") == username}
            return [aid for aid, m in ACCOUNTS_META.items() if m.get("owner") in managed]
        return [aid for aid, m in ACCOUNTS_META.items() if m.get("owner") == username]


def count_used_bots_by_owner(username: str) -> int:
    with STATE_LOCK:
        return sum(1 for m in ACCOUNTS_META.values() if m.get("owner") == username)


def total_assigned_quota_for_reseller(reseller_name: str) -> int:
    with STATE_LOCK:
        return sum(int(r.get("quota", 0)) for u, r in USERS.items() if u != reseller_name and r.get("owner") == reseller_name)


def can_access_account(user: Dict[str, Any], acc_id: str) -> bool:
    return acc_id in set(get_scoped_account_ids(user))


# ---------------------------------------------------------------------------
# Flask App & Routes
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def get_current_user() -> Optional[Dict[str, Any]]:
    auth = request.headers.get("Authorization", "")
    return verify_auth_token(auth[7:].strip()) if auth.startswith("Bearer ") else None


def require_auth(roles: Optional[List[str]] = None):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"ok": False, "error": "Unauthorized"}), 401
            if roles and user["role"] not in roles:
                return jsonify({"ok": False, "error": "Forbidden"}), 403
            request.current_user = user  # type: ignore[attr-defined]
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@app.get("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.get("/health")
def health():
    with STATE_LOCK:
        return jsonify({
            "ok": True,
            "status": "healthy",
            "total_bots": len(ACCOUNTS_META),
            "online_bots": sum(1 for w in WORKERS.values() if w.status == "online"),
            "max_total_bots": MAX_TOTAL_BOTS,
        })


@app.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    with STATE_LOCK:
        rec = USERS.get(username)
        if not rec or not check_password_hash(rec.get("password_hash", ""), password):
            return jsonify({"ok": False, "error": "Invalid username or password."}), 401
        role = rec.get("role", "user")
    return jsonify({"ok": True, "token": issue_auth_token(username, role), "user": {"username": username, "role": role}})


@app.get("/api/state")
@require_auth()
def api_state():
    user = request.current_user  # type: ignore[attr-defined]
    scoped_ids = get_scoped_account_ids(user)
    accounts_out, servers_out, audio_out = [], [], {}

    with STATE_LOCK:
        for aid in scoped_ids:
            meta = ACCOUNTS_META.get(aid, {})
            worker = WORKERS.get(aid)
            guilds = worker.get_guilds_and_vcs() if worker else []
            for g in guilds:
                servers_out.append({"account_id": aid, "account_label": meta.get("label", aid), **g})
            if not audio_out and worker:
                audio_out = dict(worker.audio_state)
            accounts_out.append({
                "id": aid,
                "label": meta.get("label", aid),
                "owner": meta.get("owner"),
                "presence": meta.get("presence", "online"),
                "custom_status": meta.get("custom_status", ""),
                "custom_emoji": meta.get("custom_emoji", ""),
                "stay_247": bool(meta.get("stay_247", False)),
                "status": worker.status if worker else "stopped",
                "last_error": worker.last_error if worker else None,
                "user": worker.user_info if worker else {},
                "invite_url": worker.invite_url() if worker else "",
                "guilds_count": len(guilds),
                "self_mute": worker.self_mute if worker else False,
                "audio": worker.audio_state if worker else {},
            })
        user_rec = USERS.get(user["username"], {})
        quota_info = {
            "role": user["role"],
            "quota": int(user_rec.get("quota", 0)),
            "used": count_used_bots_by_owner(user["username"]),
            "total_bots": len(ACCOUNTS_META),
            "max_total_bots": MAX_TOTAL_BOTS,
        }
        assignable_users = (
            list(USERS.keys())
            if user["role"] == "admin"
            else ([u for u, r in USERS.items() if u == user["username"] or r.get("owner") == user["username"]] if user["role"] == "reseller" else [user["username"]])
        )

    with LOGS_LOCK:
        logs_out = list(LOGS[-150:])

    return jsonify({
        "ok": True,
        "user": user,
        "quota": quota_info,
        "assignable_users": assignable_users,
        "accounts": accounts_out,
        "servers": servers_out,
        "audio": audio_out,
        "variables": dict(VARIABLES),
        "logs": logs_out,
    })


@app.post("/api/accounts")
@require_auth()
def api_accounts_add():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    lines = (data.get("tokens") or "").splitlines()
    owner = user["username"] if user["role"] == "user" else (data.get("owner") or user["username"]).strip()
    added, errors = [], []

    for line in lines:
        label, token = parse_label_and_token(line)
        if not token:
            continue
        with STATE_LOCK:
            if len(ACCOUNTS_META) >= MAX_TOTAL_BOTS:
                errors.append(f"Global MAX_TOTAL_BOTS ({MAX_TOTAL_BOTS}) reached.")
                break
            owner_rec = USERS.get(owner)
            if not owner_rec:
                errors.append(f"Owner '{owner}' does not exist.")
                break
            used, quota = count_used_bots_by_owner(owner), int(owner_rec.get("quota", 0))
            if user["role"] != "admin" and used >= quota:
                errors.append(f"Quota reached for '{owner}' ({used}/{quota}).")
                continue
            acc_id = f"bot_{uuid.uuid4().hex[:8]}"
            meta = {
                "id": acc_id,
                "label": label or acc_id,
                "token": token,
                "owner": owner,
                "presence": "online",
                "custom_status": "",
                "custom_emoji": "",
                "stay_247": False,
                "created_at": now_iso(),
            }
            ACCOUNTS_META[acc_id] = meta
            save_accounts_meta()
            spawn_worker(acc_id, meta)
            added.append(acc_id)
    return jsonify({"ok": True, "added": added, "errors": errors})


@app.delete("/api/accounts/<acc_id>")
@require_auth()
def api_accounts_delete(acc_id: str):
    user = request.current_user  # type: ignore[attr-defined]
    with STATE_LOCK:
        if acc_id not in ACCOUNTS_META:
            return jsonify({"ok": False, "error": "Account not found."}), 404
        if not can_access_account(user, acc_id):
            return jsonify({"ok": False, "error": "Forbidden."}), 403
        worker = WORKERS.pop(acc_id, None)
        ACCOUNTS_META.pop(acc_id, None)
        save_accounts_meta()
    if worker:
        worker.stop()
    return jsonify({"ok": True})


@app.post("/api/accounts/clear")
@require_auth()
def api_accounts_clear():
    user = request.current_user  # type: ignore[attr-defined]
    scoped_ids = get_scoped_account_ids(user)
    removed = []
    with STATE_LOCK:
        for aid in scoped_ids:
            ACCOUNTS_META.pop(aid, None)
            w = WORKERS.pop(aid, None)
            if w:
                removed.append(w)
        save_accounts_meta()
    for w in removed:
        w.stop()
    return jsonify({"ok": True, "removed": len(scoped_ids)})


@app.post("/api/invite/join")
@require_auth()
def api_invite_join():
    return jsonify({
        "ok": False,
        "error": "Official Discord bots cannot join via invite links. Use each bot's OAuth2 invite_url from /api/state."
    }), 400


@app.post("/api/status/update")
@require_auth()
def api_status_update():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    scoped_ids = get_scoped_account_ids(user)
    target_ids = scoped_ids if target == "ALL" else ([target] if target in scoped_ids else [])
    for aid in target_ids:
        with STATE_LOCK:
            meta = ACCOUNTS_META.get(aid)
            if not meta:
                continue
            meta["presence"] = (data.get("presence") or "online").strip()
            meta["custom_status"] = "" if data.get("clear_status") else (data.get("custom_status") or "")
            meta["custom_emoji"] = "" if data.get("clear_status") else (data.get("custom_emoji") or "")
            meta["stay_247"] = bool(data.get("stay_247", False))
            save_accounts_meta()
        worker = WORKERS.get(aid)
        if worker and worker.loop and not worker.loop.is_closed():
            worker.run_coro(
                worker.update_presence(meta["presence"], meta["custom_status"], meta["custom_emoji"], bool(data.get("clear_status")), meta["stay_247"]),
                timeout=15.0,
            )
    return jsonify({"ok": True, "updated": target_ids})


@app.post("/api/vc/action")
@require_auth()
def api_vc_action():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    action = (data.get("action") or "").strip()
    scoped_ids = get_scoped_account_ids(user)
    target_ids = scoped_ids if target == "ALL" else ([target] if target in scoped_ids else [])
    results = []
    for aid in target_ids:
        worker = WORKERS.get(aid)
        if not worker:
            results.append({"account_id": aid, "ok": False, "error": "Worker not running."})
            continue
        try:
            res = worker.run_coro(worker.vc_action(action, data.get("guild_id"), data.get("channel_id")), timeout=40.0)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        res["account_id"] = aid
        results.append(res)
    return jsonify({"ok": True, "results": results})


@app.post("/api/audio/upload")
@require_auth()
def api_audio_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "Empty filename."}), 400
    safe_name = f"{uuid.uuid4().hex[:8]}_{re.sub(r'[^A-Za-z0-9._-]', '_', f.filename)}"
    dest = UPLOAD_DIR / safe_name
    f.save(str(dest))
    return jsonify({"ok": True, "path": str(dest), "filename": safe_name})


@app.post("/api/audio/control")
@require_auth()
def api_audio_control():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    action = (data.get("action") or "play").strip()
    scoped_ids = get_scoped_account_ids(user)
    target_ids = scoped_ids if target == "ALL" else ([target] if target in scoped_ids else [])
    results = []
    for aid in target_ids:
        worker = WORKERS.get(aid)
        if not worker:
            results.append({"account_id": aid, "ok": False, "error": "Worker not running."})
            continue
        try:
            res = worker.run_coro(worker.audio_control(action, data), timeout=45.0)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        res["account_id"] = aid
        results.append(res)
    return jsonify({"ok": True, "results": results})


@app.post("/api/logs/clear")
@require_auth()
def api_logs_clear():
    with LOGS_LOCK:
        LOGS.clear()
    return jsonify({"ok": True})


def bootstrap_workers() -> None:
    with STATE_LOCK:
        for acc_id, meta in list(ACCOUNTS_META.items()):
            if meta.get("token") and acc_id not in WORKERS:
                spawn_worker(acc_id, meta)


bootstrap_workers()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
