import asyncio
import collections
import copy
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import discord
import requests
import yt_dlp
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = BASE_DIR / "uploads"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

USERS_FILE = DATA_DIR / "users.json"
ACCOUNTS_FILE = DATA_DIR / "accounts.json"
VARIABLES_FILE = DATA_DIR / "variables.json"
CONFIG_FILE = BASE_DIR / "config.json"

DEFAULT_DASHBOARD_NAME = "HUKUM DASHBORD"
DEFAULT_ADMIN_USER = "HUKUM"
DEFAULT_ADMIN_PASS = "HUKUM143"

ALLOWED_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus", ".webm"}
ROLE_HIERARCHY = {"user": 1, "reseller": 2, "admin": 3}

FILE_LOCK = threading.RLock()
STATE_LOCK = threading.RLock()
LOG_BUFFER: collections.deque = collections.deque(maxlen=500)


def utc_now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())


def add_log(level: str, message: str, account_id: Optional[str] = None) -> None:
    entry = {
        "ts": utc_now(),
        "level": level.upper(),
        "account_id": account_id or "swarm",
        "message": str(message),
    }
    with STATE_LOCK:
        LOG_BUFFER.append(entry)


def atomic_write_json(path: Path, payload: Any) -> None:
    with FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(f"{path.suffix}.tmp.{uuid.uuid4().hex}")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)


def read_json(path: Path, default: Any) -> Any:
    with FILE_LOCK:
        if not path.exists():
            atomic_write_json(path, default)
            return copy.deepcopy(default)
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            add_log("warn", f"Failed reading {path.name}, restoring default: {exc}")
            atomic_write_json(path, default)
            return copy.deepcopy(default)


def mask_token(token: str) -> str:
    t = (token or "").strip()
    if len(t) <= 12:
        return "*" * len(t)
    return f"{t[:6]}...{t[-6:]}"


def sync_config_branding(dashboard_name: str, bot_name: Optional[str] = None) -> Dict[str, Any]:
    cfg = read_json(
        CONFIG_FILE,
        {
            "dashboardName": DEFAULT_DASHBOARD_NAME,
            "botName": DEFAULT_DASHBOARD_NAME,
            "globalBotCap": 250,
        },
    )
    cfg["dashboardName"] = dashboard_name.strip() or DEFAULT_DASHBOARD_NAME
    if bot_name is not None and bot_name.strip():
        cfg["botName"] = bot_name.strip()
    elif not cfg.get("botName"):
        cfg["botName"] = cfg["dashboardName"]
    cfg.setdefault("globalBotCap", 250)
    atomic_write_json(CONFIG_FILE, cfg)
    return cfg


def migrate_user_identity(old_username: str, new_username: str, new_password: Optional[str] = None) -> None:
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    users = users_data.setdefault("users", {})
    sessions = users_data.setdefault("sessions", {})

    if old_username != new_username and old_username in users:
        migrated = copy.deepcopy(users[old_username])
        migrated["username"] = new_username
        users[new_username] = migrated
        del users[old_username]

        for _, u_obj in users.items():
            if u_obj.get("parent") == old_username:
                u_obj["parent"] = new_username

        for _, sess in sessions.items():
            if sess.get("username") == old_username:
                sess["username"] = new_username

        acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
        for acc in acc_data.get("accounts", []):
            if acc.get("owner") == old_username:
                acc["owner"] = new_username
            if acc.get("assigned_to") == old_username:
                acc["assigned_to"] = new_username
        atomic_write_json(ACCOUNTS_FILE, acc_data)

    if new_username not in users:
        users[new_username] = {
            "username": new_username,
            "role": "admin",
            "quota": 250,
            "parent": None,
            "dashboard_name": DEFAULT_DASHBOARD_NAME,
            "created_at": utc_now(),
        }
    if new_password:
        users[new_username]["password_hash"] = generate_password_hash(new_password)
    atomic_write_json(USERS_FILE, users_data)


def bootstrap_storage() -> None:
    cfg = sync_config_branding(
        os.environ.get("DASHBOARD_NAME", DEFAULT_DASHBOARD_NAME),
        os.environ.get("BOT_NAME", DEFAULT_DASHBOARD_NAME),
    )
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    users = users_data.setdefault("users", {})
    users_data.setdefault("sessions", {})

    env_user = (os.environ.get("DASHBOARD_USER") or DEFAULT_ADMIN_USER).strip()
    env_pass = (os.environ.get("DASHBOARD_PASS") or DEFAULT_ADMIN_PASS).strip()

    admins = [k for k, v in users.items() if v.get("role") == "admin"]
    if not admins:
        users[env_user] = {
            "username": env_user,
            "password_hash": generate_password_hash(env_pass),
            "role": "admin",
            "quota": 250,
            "parent": None,
            "dashboard_name": cfg["dashboardName"],
            "created_at": utc_now(),
        }
        atomic_write_json(USERS_FILE, users_data)
        add_log("info", f"Bootstrap admin initialized for '{env_user}'")
    elif os.environ.get("FORCE_ADMIN_SYNC", "0") == "1":
        old_admin = admins[0]
        migrate_user_identity(old_admin, env_user, env_pass)
        add_log("info", f"Synced admin '{old_admin}' -> '{env_user}'")

    read_json(ACCOUNTS_FILE, {"accounts": []})
    read_json(
        VARIABLES_FILE,
        {
            "audio": {
                "source": "",
                "source_type": "none",
                "title": "",
                "volume": 0.65,
                "loop": True,
                "filter": "none",
                "playing": False,
                "target_account_id": None,
            },
            "screen_share": {
                "active": False,
                "guild_id": "",
                "channel_id": "",
                "stream_key": "",
                "label": "Go-Live Feed",
                "updated_by": None,
            },
            "presence": {
                "status": "online",
                "activity_type": "custom",
                "activity_text": "",
                "stay_24_7": True,
            },
        },
    )


def build_ffmpeg_options(volume: float, audio_filter: str) -> Tuple[str, str]:
    vol = max(0.0, min(2.5, float(volume)))
    filters: List[str] = [f"volume={vol:.2f}"]
    flt = (audio_filter or "none").lower()
    if flt == "bass_boost":
        filters.append("bass=g=10:f=110:w=0.6")
    elif flt == "nightcore":
        filters.append("asetrate=48000*1.25,aresample=48000")
    elif flt == "distortion":
        filters.append("acrusher=level_in=8:level_out=16:bits=6:mode=log:aa=1")
    elif flt == "mono":
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")
    before_opts = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
    opts = f"-vn -af \"{' ,'.join(filters).replace(' ,', ',')}\""
    return before_opts, opts


def resolve_audio_source(source: str) -> Tuple[str, str, str]:
    src = (source or "").strip()
    if not src:
        raise ValueError("Audio source is empty")

    if src.startswith("upload:"):
        fname = secure_filename(src.split(":", 1)[1])
        path = UPLOADS_DIR / fname
        if not path.exists() or not path.is_file():
            raise FileNotFoundError("Uploaded audio file not found")
        return str(path), "upload", fname

    if src.startswith(("http://", "https://")):
        ydl_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(src, download=False)
            url = info.get("url")
            title = info.get("title") or src
            if not url:
                raise RuntimeError("yt-dlp did not return a playable stream URL")
            return url, "yt-dlp", title

    candidate = UPLOADS_DIR / secure_filename(src)
    if candidate.exists():
        return str(candidate), "upload", candidate.name
    raise ValueError("Unsupported audio source")


class SelfBotWorker:
    """Runs a dedicated asyncio event loop and discord.py-self client per account."""

    def __init__(self, account_id: str, token: str, manager: "SwarmManager"):
        self.account_id = account_id
        self.token = token
        self.manager = manager
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.client: Optional[discord.Client] = None
        self.voice_client: Optional[discord.VoiceClient] = None
        self.running = False
        self.connected = False
        self.stop_requested = False
        self.user_info: Dict[str, Any] = {}
        self.voice_state: Dict[str, Any] = {
            "guild_id": None,
            "channel_id": None,
            "self_mute": False,
            "self_deaf": False,
        }
        self.last_error: Optional[str] = None

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_requested = False
        self.thread = threading.Thread(
            target=self._run_loop,
            name=f"worker-{self.account_id[:8]}",
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_requested = True
        self.running = False
        self.connected = False
        if self.loop and not self.loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
            try:
                fut.result(timeout=8)
            except Exception:
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)

    async def _shutdown(self) -> None:
        try:
            if self.voice_client and self.voice_client.is_connected():
                await self.voice_client.disconnect(force=True)
        except Exception:
            pass
        try:
            if self.client and not self.client.is_closed():
                await self.client.close()
        except Exception:
            pass

    def _run_loop(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.running = True
        try:
            self.loop.run_until_complete(self._watchdog())
        finally:
            self.running = False
            self.connected = False
            if not self.loop.is_closed():
                self.loop.close()

    async def _watchdog(self) -> None:
        backoff = 5
        while not self.stop_requested:
            vars_data = read_json(VARIABLES_FILE, {})
            stay_24_7 = bool(vars_data.get("presence", {}).get("stay_24_7", True))

            client = discord.Client()
            self.client = client

            @client.event
            async def on_ready() -> None:
                self.connected = True
                self.last_error = None
                self.user_info = {
                    "id": str(getattr(client.user, "id", "")),
                    "username": str(getattr(client.user, "name", "unknown")),
                    "guilds": len(getattr(client, "guilds", [])),
                }
                self.manager.update_account_runtime(
                    self.account_id,
                    status="online",
                    username=self.user_info["username"],
                    discord_id=self.user_info["id"],
                    guilds_count=self.user_info["guilds"],
                    error=None,
                )
                add_log("info", f"Connected as {self.user_info['username']}", self.account_id)
                await self._apply_presence(vars_data.get("presence", {}))

                acc = self.manager.get_account(self.account_id) or {}
                vc = acc.get("voice") or {}
                if vc.get("guild_id") and vc.get("channel_id"):
                    try:
                        await self._join_vc(
                            str(vc["guild_id"]),
                            str(vc["channel_id"]),
                            bool(vc.get("self_mute", False)),
                            bool(vc.get("self_deaf", False)),
                        )
                    except Exception as exc:
                        add_log("warn", f"VC restore failed: {exc}", self.account_id)

            try:
                await client.start(self.token)
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                err_low = self.last_error.lower()
                is_bad_token = any(
                    k in err_low
                    for k in ("improper token", "401", "unauthorized", "invalid token")
                )
                self.manager.update_account_runtime(
                    self.account_id,
                    status="invalid_token" if is_bad_token else "error",
                    error=self.last_error,
                )
                add_log("error", f"Worker error: {exc}", self.account_id)
                if is_bad_token:
                    add_log(
                        "warn",
                        "Quarantining worker for invalid token; remove and re-add after rotation",
                        self.account_id,
                    )
                    self.stop_requested = True
                    break

            if self.stop_requested:
                break
            if not stay_24_7:
                self.manager.update_account_runtime(self.account_id, status="offline")
                break

            self.manager.update_account_runtime(self.account_id, status="reconnecting")
            add_log("warn", f"Reconnect watchdog sleeping {backoff}s", self.account_id)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _apply_presence(self, presence: Dict[str, Any]) -> None:
        if not self.client or not self.connected:
            return
        status_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }
        status = status_map.get((presence.get("status") or "online").lower(), discord.Status.online)
        text = (presence.get("activity_text") or "").strip()
        activity = discord.CustomActivity(name=text) if text else None
        await self.client.change_presence(status=status, activity=activity)

    async def _join_vc(
        self,
        guild_id: str,
        channel_id: str,
        self_mute: bool = False,
        self_deaf: bool = False,
    ) -> None:
        if not self.client or not self.connected:
            raise RuntimeError("Client not connected")
        guild = self.client.get_guild(int(guild_id))
        if not guild:
            raise RuntimeError(f"Guild {guild_id} not found")
        channel = guild.get_channel(int(channel_id))
        if not channel:
            raise RuntimeError(f"Channel {channel_id} not found")

        if self.voice_client and self.voice_client.is_connected():
            await self.voice_client.move_to(channel)
        else:
            self.voice_client = await channel.connect(
                reconnect=True,
                self_mute=self_mute,
                self_deaf=self_deaf,
            )

        await guild.change_voice_state(
            channel=channel,
            self_mute=self_mute,
            self_deaf=self_deaf,
        )
        self.voice_state = {
            "guild_id": str(guild_id),
            "channel_id": str(channel_id),
            "self_mute": self_mute,
            "self_deaf": self_deaf,
        }
        self.manager.update_account_runtime(self.account_id, voice=self.voice_state)

    async def _leave_vc(self) -> None:
        if self.voice_client and self.voice_client.is_connected():
            await self.voice_client.disconnect(force=True)
        self.voice_client = None
        self.voice_state = {
            "guild_id": None,
            "channel_id": None,
            "self_mute": False,
            "self_deaf": False,
        }
        self.manager.update_account_runtime(self.account_id, voice=self.voice_state)

    async def _set_voice_flags(self, self_mute: Optional[bool] = None, self_deaf: Optional[bool] = None) -> None:
        if self_mute is not None:
            self.voice_state["self_mute"] = bool(self_mute)
        if self_deaf is not None:
            self.voice_state["self_deaf"] = bool(self_deaf)
        guild_id = self.voice_state.get("guild_id")
        channel_id = self.voice_state.get("channel_id")
        if self.client and guild_id and channel_id:
            guild = self.client.get_guild(int(guild_id))
            channel = guild.get_channel(int(channel_id)) if guild else None
            if guild and channel:
                await guild.change_voice_state(
                    channel=channel,
                    self_mute=self.voice_state["self_mute"],
                    self_deaf=self.voice_state["self_deaf"],
                )
        self.manager.update_account_runtime(self.account_id, voice=self.voice_state)

    async def _play_audio(
        self,
        playable_url: str,
        volume: float,
        loop_audio: bool,
        audio_filter: str,
    ) -> None:
        if not self.voice_client or not self.voice_client.is_connected():
            raise RuntimeError("Account is not connected to a voice channel")
        if self.voice_client.is_playing():
            self.voice_client.stop()

        before_opts, opts = build_ffmpeg_options(volume, audio_filter)
        source = discord.FFmpegPCMAudio(
            playable_url,
            before_options=before_opts,
            options=opts,
        )

        def after_play(err: Optional[Exception]) -> None:
            if err:
                add_log("error", f"Audio playback error: {err}", self.account_id)
            if loop_audio and not self.stop_requested:
                vars_now = read_json(VARIABLES_FILE, {}).get("audio", {})
                if vars_now.get("playing") and vars_now.get("target_account_id") == self.account_id:
                    try:
                        fut = asyncio.run_coroutine_threadsafe(
                            self._play_audio(
                                playable_url,
                                float(vars_now.get("volume", volume)),
                                True,
                                str(vars_now.get("filter", audio_filter)),
                            ),
                            self.loop,
                        )
                        fut.result(timeout=10)
                    except Exception:
                        pass

        self.voice_client.play(source, after=after_play)

    def run_coro(self, coro: Any, timeout: float = 20.0) -> Any:
        if not self.loop or self.loop.is_closed():
            raise RuntimeError("Worker event loop is not running")
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout)


class SwarmManager:
    def __init__(self) -> None:
        self.workers: Dict[str, SelfBotWorker] = {}
        self.lock = threading.RLock()

    def validate_token(self, token: str) -> Tuple[bool, str, Dict[str, Any]]:
        clean = (token or "").strip()
        if len(clean) < 24 or "." not in clean:
            return False, "Malformed token format", {}
        try:
            resp = requests.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": clean, "User-Agent": "Mozilla/5.0"},
                timeout=8,
            )
            if resp.status_code == 200:
                data = resp.json()
                return True, "Valid", {
                    "id": str(data.get("id", "")),
                    "username": str(data.get("username", "")),
                }
            return False, f"Discord rejected token (HTTP {resp.status_code})", {}
        except Exception as exc:
            return False, f"Token validation error: {exc}", {}

    def get_account(self, account_id: str) -> Optional[Dict[str, Any]]:
        data = read_json(ACCOUNTS_FILE, {"accounts": []})
        for acc in data.get("accounts", []):
            if acc.get("id") == account_id:
                return acc
        return None

    def update_account_runtime(self, account_id: str, **updates: Any) -> None:
        with self.lock:
            data = read_json(ACCOUNTS_FILE, {"accounts": []})
            changed = False
            for acc in data.get("accounts", []):
                if acc.get("id") == account_id:
                    acc.update(updates)
                    acc["updated_at"] = utc_now()
                    changed = True
                    break
            if changed:
                atomic_write_json(ACCOUNTS_FILE, data)

    def start_workers_from_disk(self) -> None:
        data = read_json(ACCOUNTS_FILE, {"accounts": []})
        for acc in data.get("accounts", []):
            if acc.get("token") and acc.get("status") != "invalid_token":
                self.ensure_worker(acc["id"], acc["token"])

    def ensure_worker(self, account_id: str, token: str) -> SelfBotWorker:
        with self.lock:
            existing = self.workers.get(account_id)
            if existing and existing.thread and existing.thread.is_alive():
                return existing
            worker = SelfBotWorker(account_id, token, self)
            self.workers[account_id] = worker
            worker.start()
            return worker

    def stop_worker(self, account_id: str) -> None:
        with self.lock:
            worker = self.workers.pop(account_id, None)
            if worker:
                worker.stop()

    def join_invites_paced(self, account_ids: List[str], invites: List[str], delay_sec: float = 4.0) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        delay = max(1.5, min(30.0, float(delay_sec)))
        for acc_id in account_ids:
            acc = self.get_account(acc_id)
            if not acc or not acc.get("token"):
                results.append({"account_id": acc_id, "ok": False, "error": "Account missing"})
                continue
            for raw_inv in invites:
                code = raw_inv.strip().rstrip("/").split("/")[-1]
                if not code:
                    continue
                try:
                    resp = requests.post(
                        f"https://discord.com/api/v10/invites/{code}",
                        headers={"Authorization": acc["token"], "Content-Type": "application/json"},
                        json={},
                        timeout=12,
                    )
                    ok = resp.status_code in (200, 201)
                    results.append({
                        "account_id": acc_id,
                        "invite": code,
                        "status": resp.status_code,
                        "ok": ok,
                    })
                    add_log("info" if ok else "warn", f"Invite {code} -> HTTP {resp.status_code}", acc_id)
                except Exception as exc:
                    results.append({"account_id": acc_id, "invite": code, "ok": False, "error": str(exc)})
                    add_log("error", f"Invite {code} failed: {exc}", acc_id)
                time.sleep(delay)
        return results


swarm = SwarmManager()
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def get_auth_context() -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None, None
    token = auth.split(" ", 1)[1].strip()
    if not token:
        return None, None
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    session = users_data.get("sessions", {}).get(token)
    if not session:
        return None, None
    username = session.get("username")
    user = users_data.get("users", {}).get(username)
    if not user:
        return None, None
    return username, user


def require_auth(min_role: str = "user"):
    def decorator(fn):
        def wrapper(*args, **kwargs):
            username, user = get_auth_context()
            if not username or not user:
                return jsonify({"error": "Unauthorized"}), 401
            if ROLE_HIERARCHY.get(user.get("role", "user"), 0) < ROLE_HIERARCHY.get(min_role, 1):
                return jsonify({"error": "Forbidden"}), 403
            request.current_username = username  # type: ignore[attr-defined]
            request.current_user = user  # type: ignore[attr-defined]
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper
    return decorator


def compute_quota_summary(username: str, user: Dict[str, Any]) -> Dict[str, Any]:
    cfg = read_json(CONFIG_FILE, {"globalBotCap": 250})
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    all_users = users_data.get("users", {})
    accounts = read_json(ACCOUNTS_FILE, {"accounts": []}).get("accounts", [])

    role = user.get("role", "user")
    if role == "admin":
        used = len(accounts)
        cap = int(cfg.get("globalBotCap", 250))
    elif role == "reseller":
        managed = {username} | {
            u_name for u_name, u_obj in all_users.items() if u_obj.get("parent") == username
        }
        used = sum(
            1 for a in accounts
            if a.get("owner") in managed or a.get("assigned_to") in managed
        )
        cap = int(user.get("quota", 0))
    else:
        used = sum(
            1 for a in accounts
            if a.get("owner") == username or a.get("assigned_to") == username
        )
        cap = int(user.get("quota", 0))

    return {"used": used, "limit": cap, "remaining": max(0, cap - used)}


def sanitize_account(acc: Dict[str, Any]) -> Dict[str, Any]:
    item = {k: v for k, v in acc.items() if k != "token"}
    item["token_masked"] = mask_token(acc.get("token", ""))
    return item


@app.route("/")
def index():
    return send_from_directory(str(STATIC_DIR), "index.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok", "ts": utc_now()})


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    payload = request.get_json(silent=True) or {}
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""

    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    user = users_data.get("users", {}).get(username)
    if not user or not check_password_hash(user.get("password_hash", ""), password):
        return jsonify({"error": "Invalid credentials"}), 401

    token = secrets.token_urlsafe(32)
    users_data.setdefault("sessions", {})[token] = {
        "username": username,
        "created_at": utc_now(),
    }
    atomic_write_json(USERS_FILE, users_data)
    add_log("info", f"User '{username}' logged in")
    return jsonify({
        "token": token,
        "username": username,
        "role": user.get("role", "user"),
    })


@app.route("/api/auth/profile", methods=["POST"])
@require_auth("user")
def api_update_profile():
    payload = request.get_json(silent=True) or {}
    current_username: str = request.current_username  # type: ignore[attr-defined]
    dashboard_name = (payload.get("dashboard_name") or "").strip()
    new_username = (payload.get("new_username") or "").strip()
    new_password = payload.get("new_password") or ""

    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    users = users_data.get("users", {})
    user = users.get(current_username)
    if not user:
        return jsonify({"error": "User not found"}), 404

    if dashboard_name:
        user["dashboard_name"] = dashboard_name
        if user.get("role") == "admin":
            sync_config_branding(dashboard_name)

    if new_password:
        if len(new_password) < 6:
            return jsonify({"error": "Password must be at least 6 characters"}), 400
        user["password_hash"] = generate_password_hash(new_password)

    active_username = current_username
    if new_username and new_username != current_username:
        if new_username in users:
            return jsonify({"error": "Username already exists"}), 409
        atomic_write_json(USERS_FILE, users_data)
        migrate_user_identity(current_username, new_username, None)
        active_username = new_username
        users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
        users = users_data.get("users", {})
    else:
        atomic_write_json(USERS_FILE, users_data)

    add_log("info", f"Profile updated for '{active_username}'")
    return jsonify({
        "ok": True,
        "username": active_username,
        "dashboard_name": users[active_username].get("dashboard_name"),
    })


@app.route("/api/users", methods=["GET", "POST"])
@require_auth("reseller")
def api_users():
    actor_name: str = request.current_username  # type: ignore[attr-defined]
    actor: Dict[str, Any] = request.current_user  # type: ignore[attr-defined]
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    users = users_data.get("users", {})

    if request.method == "GET":
        out = []
        for uname, u in users.items():
            if actor.get("role") == "admin" or u.get("parent") == actor_name or uname == actor_name:
                out.append({
                    "username": uname,
                    "role": u.get("role", "user"),
                    "quota": int(u.get("quota", 0)),
                    "parent": u.get("parent"),
                })
        return jsonify({"users": out})

    payload = request.get_json(silent=True) or {}
    uname = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    role = (payload.get("role") or "user").lower()
    quota = max(0, int(payload.get("quota", 5)))

    if not uname or len(password) < 6:
        return jsonify({"error": "Username and password (min 6 chars) required"}), 400
    if uname in users:
        return jsonify({"error": "User already exists"}), 409
    if actor.get("role") != "admin" and role != "user":
        return jsonify({"error": "Resellers can only create user accounts"}), 403

    users[uname] = {
        "username": uname,
        "password_hash": generate_password_hash(password),
        "role": role if role in ROLE_HIERARCHY else "user",
        "quota": quota,
        "parent": actor_name,
        "dashboard_name": actor.get("dashboard_name", DEFAULT_DASHBOARD_NAME),
        "created_at": utc_now(),
    }
    atomic_write_json(USERS_FILE, users_data)
    add_log("info", f"Created {role} '{uname}' (quota={quota}) by '{actor_name}'")
    return jsonify({"ok": True, "username": uname, "role": role, "quota": quota}), 201


@app.route("/api/users/<target_username>", methods=["PATCH", "DELETE"])
@require_auth("reseller")
def api_user_detail(target_username: str):
    actor_name: str = request.current_username  # type: ignore[attr-defined]
    actor: Dict[str, Any] = request.current_user  # type: ignore[attr-defined]
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    users = users_data.get("users", {})
    target = users.get(target_username)
    if not target:
        return jsonify({"error": "User not found"}), 404
    if actor.get("role") != "admin" and target.get("parent") != actor_name:
        return jsonify({"error": "Forbidden"}), 403

    if request.method == "DELETE":
        if target_username == actor_name:
            return jsonify({"error": "Cannot delete self"}), 400
        del users[target_username]
        atomic_write_json(USERS_FILE, users_data)
        return jsonify({"ok": True})

    payload = request.get_json(silent=True) or {}
    if "quota" in payload:
        target["quota"] = max(0, int(payload["quota"]))
    if actor.get("role") == "admin" and "role" in payload and payload["role"] in ROLE_HIERARCHY:
        target["role"] = payload["role"]
    atomic_write_json(USERS_FILE, users_data)
    return jsonify({"ok": True, "username": target_username, "quota": target["quota"]})


@app.route("/api/state")
@require_auth("user")
def api_state():
    username: str = request.current_username  # type: ignore[attr-defined]
    user: Dict[str, Any] = request.current_user  # type: ignore[attr-defined]
    role = user.get("role", "user")

    cfg = read_json(
        CONFIG_FILE,
        {"dashboardName": DEFAULT_DASHBOARD_NAME, "botName": DEFAULT_DASHBOARD_NAME, "globalBotCap": 250},
    )
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    all_users = users_data.get("users", {})
    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    vars_data = read_json(VARIABLES_FILE, {})

    accounts = acc_data.get("accounts", [])
    if role == "admin":
        visible_accounts = accounts
    elif role == "reseller":
        managed = {username} | {u for u, obj in all_users.items() if obj.get("parent") == username}
        visible_accounts = [a for a in accounts if a.get("owner") in managed or a.get("assigned_to") in managed]
    else:
        visible_accounts = [a for a in accounts if a.get("owner") == username or a.get("assigned_to") == username]

    servers: List[Dict[str, Any]] = []
    seen_guilds = set()
    for acc_id, worker in swarm.workers.items():
        if not worker.client or not worker.connected:
            continue
        for g in getattr(worker.client, "guilds", []):
            gid = str(g.id)
            if gid not in seen_guilds:
                seen_guilds.add(gid)
                servers.append({
                    "id": gid,
                    "name": g.name,
                    "channels": [
                        {"id": str(c.id), "name": c.name, "type": str(c.type)}
                        for c in getattr(g, "voice_channels", [])
                    ],
                })

    assignment_users = (
        sorted(all_users.keys())
        if role == "admin"
        else sorted([u for u, obj in all_users.items() if obj.get("parent") == username or u == username])
    )

    with STATE_LOCK:
        logs = list(LOG_BUFFER)[-120:]

    dash_name = user.get("dashboard_name") or cfg.get("dashboardName") or DEFAULT_DASHBOARD_NAME
    return jsonify({
        "dashboard": {
            "name": dash_name,
            "bot_name": cfg.get("botName", DEFAULT_DASHBOARD_NAME),
            "global_bot_cap": int(cfg.get("globalBotCap", 250)),
        },
        "role": role,
        "username": username,
        "quota": compute_quota_summary(username, user),
        "servers": servers,
        "accounts": [sanitize_account(a) for a in visible_accounts],
        "assignment_users": assignment_users,
        "audio": vars_data.get("audio", {}),
        "screen_share": vars_data.get("screen_share", {}),
        "presence": vars_data.get("presence", {}),
        "variables": vars_data,
        "logs": logs,
    })


@app.route("/api/accounts", methods=["POST"])
@require_auth("user")
def api_add_account():
    username: str = request.current_username  # type: ignore[attr-defined]
    user: Dict[str, Any] = request.current_user  # type: ignore[attr-defined]
    payload = request.get_json(silent=True) or {}

    raw_tokens = payload.get("tokens") or []
    if isinstance(raw_tokens, str):
        raw_tokens = [line.strip() for line in raw_tokens.splitlines() if line.strip()]
    assign_to = (payload.get("assigned_to") or username).strip()
    skip_verify = bool(payload.get("skip_verify", False))

    if not raw_tokens:
        return jsonify({"error": "No tokens provided"}), 400

    quota = compute_quota_summary(username, user)
    if quota["remaining"] < len(raw_tokens):
        return jsonify({"error": f"Quota exceeded ({quota['remaining']} slots remaining)"}), 400

    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    accounts = acc_data.setdefault("accounts", [])
    created = []
    errors = []

    for tok in raw_tokens:
        meta = {}
        if not skip_verify:
            ok, reason, meta = swarm.validate_token(tok)
            if not ok:
                errors.append({"token": mask_token(tok), "error": reason})
                continue
        acc_id = uuid.uuid4().hex[:12]
        record = {
            "id": acc_id,
            "token": tok,
            "owner": username,
            "assigned_to": assign_to,
            "status": "starting",
            "username": meta.get("username", "pending"),
            "discord_id": meta.get("id", ""),
            "guilds_count": 0,
            "voice": {"guild_id": None, "channel_id": None, "self_mute": False, "self_deaf": False},
            "created_at": utc_now(),
        }
        accounts.append(record)
        created.append(sanitize_account(record))
        swarm.ensure_worker(acc_id, tok)

    atomic_write_json(ACCOUNTS_FILE, acc_data)
    return jsonify({"added": created, "errors": errors}), 201


@app.route("/api/accounts/<account_id>/assign", methods=["POST"])
@require_auth("reseller")
def api_assign_account(account_id: str):
    payload = request.get_json(silent=True) or {}
    assignee = (payload.get("assigned_to") or "").strip()
    users_data = read_json(USERS_FILE, {"users": {}, "sessions": {}})
    if assignee not in users_data.get("users", {}):
        return jsonify({"error": "Target user not found"}), 404
    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    for acc in acc_data.get("accounts", []):
        if acc.get("id") == account_id:
            acc["assigned_to"] = assignee
            atomic_write_json(ACCOUNTS_FILE, acc_data)
            return jsonify({"ok": True, "account": sanitize_account(acc)})
    return jsonify({"error": "Account not found"}), 404


@app.route("/api/accounts/<account_id>", methods=["DELETE"])
@require_auth("user")
def api_delete_account(account_id: str):
    username: str = request.current_username  # type: ignore[attr-defined]
    role = request.current_user.get("role", "user")  # type: ignore[attr-defined]
    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    accounts = acc_data.get("accounts", [])
    target = next((a for a in accounts if a.get("id") == account_id), None)
    if not target:
        return jsonify({"error": "Account not found"}), 404
    if role != "admin" and username not in (target.get("owner"), target.get("assigned_to")):
        return jsonify({"error": "Forbidden"}), 403

    swarm.stop_worker(account_id)
    acc_data["accounts"] = [a for a in accounts if a.get("id") != account_id]
    atomic_write_json(ACCOUNTS_FILE, acc_data)
    return jsonify({"ok": True})


@app.route("/api/accounts/clear", methods=["POST"])
@require_auth("admin")
def api_clear_accounts():
    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    for acc in acc_data.get("accounts", []):
        swarm.stop_worker(acc["id"])
    acc_data["accounts"] = []
    atomic_write_json(ACCOUNTS_FILE, acc_data)
    add_log("warn", "All accounts cleared by admin")
    return jsonify({"ok": True})


@app.route("/api/vc/<action>", methods=["POST"])
@require_auth("user")
def api_vc_control(action: str):
    payload = request.get_json(silent=True) or {}
    account_ids = payload.get("account_ids") or []
    guild_id = str(payload.get("guild_id") or "")
    channel_id = str(payload.get("channel_id") or "")

    acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
    targets = [a for a in acc_data.get("accounts", []) if not account_ids or a["id"] in account_ids]

    results = []
    for acc in targets:
        acc_id = acc["id"]
        worker = swarm.workers.get(acc_id)
        if not worker or not worker.connected:
            results.append({"account_id": acc_id, "ok": False, "error": "Worker offline"})
            continue
        try:
            if action == "join":
                worker.run_coro(worker._join_vc(guild_id, channel_id))
            elif action == "leave":
                worker.run_coro(worker._leave_vc())
            elif action == "mute":
                worker.run_coro(worker._set_voice_flags(self_mute=True))
            elif action == "unmute":
                worker.run_coro(worker._set_voice_flags(self_mute=False))
            elif action == "deafen":
                worker.run_coro(worker._set_voice_flags(self_deaf=True))
            elif action == "undeafen":
                worker.run_coro(worker._set_voice_flags(self_deaf=False))
            else:
                return jsonify({"error": "Unknown VC action"}), 400
            results.append({"account_id": acc_id, "ok": True})
        except Exception as exc:
            results.append({"account_id": acc_id, "ok": False, "error": str(exc)})
    return jsonify({"action": action, "results": results})


@app.route("/api/presence", methods=["POST"])
@require_auth("user")
def api_presence():
    payload = request.get_json(silent=True) or {}
    vars_data = read_json(VARIABLES_FILE, {})
    presence = vars_data.setdefault("presence", {})
    for key in ("status", "activity_type", "activity_text"):
        if key in payload:
            presence[key] = payload[key]
    if "stay_24_7" in payload:
        presence["stay_24_7"] = bool(payload["stay_24_7"])
    atomic_write_json(VARIABLES_FILE, vars_data)

    for acc_id, worker in list(swarm.workers.items()):
        if worker.connected and worker.loop:
            try:
                worker.run_coro(worker._apply_presence(presence), timeout=8)
            except Exception:
                pass
    add_log("info", f"Presence updated: {presence.get('status')} | {presence.get('activity_text', '')}")
    return jsonify({"ok": True, "presence": presence})


@app.route("/api/invites/join", methods=["POST"])
@require_auth("user")
def api_join_invites():
    payload = request.get_json(silent=True) or {}
    account_ids = payload.get("account_ids") or []
    invites = payload.get("invites") or []
    if isinstance(invites, str):
        invites = [x.strip() for x in invites.splitlines() if x.strip()]
    delay_sec = float(payload.get("delay_sec", 4.0))

    if not invites:
        return jsonify({"error": "No invite codes provided"}), 400
    if not account_ids:
        acc_data = read_json(ACCOUNTS_FILE, {"accounts": []})
        account_ids = [a["id"] for a in acc_data.get("accounts", [])]

    threading.Thread(
        target=swarm.join_invites_paced,
        args=(account_ids, invites, delay_sec),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "queued_accounts": len(account_ids), "invites": len(invites)})


@app.route("/api/audio/upload", methods=["POST"])
@require_auth("user")
def api_audio_upload():
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "No file provided"}), 400
    safe_name = secure_filename(file.filename)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTS:
        return jsonify({"error": "Unsupported audio format"}), 400
    dest = UPLOADS_DIR / safe_name
    file.save(str(dest))
    add_log("info", f"Uploaded audio file: {safe_name}")
    return jsonify({"ok": True, "filename": safe_name, "source": f"upload:{safe_name}"})


@app.route("/api/audio/control", methods=["POST"])
@require_auth("user")
def api_audio_control():
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or "play").lower()
    vars_data = read_json(VARIABLES_FILE, {})
    audio = vars_data.setdefault("audio", {})

    if "volume" in payload:
        audio["volume"] = max(0.0, min(2.5, float(payload["volume"])))
    if "loop" in payload:
        audio["loop"] = bool(payload["loop"])
    if "filter" in payload:
        audio["filter"] = str(payload["filter"])
    if "target_account_id" in payload:
        audio["target_account_id"] = payload["target_account_id"]
    if "source" in payload and payload["source"]:
        audio["source"] = str(payload["source"])

    if action == "stop":
        audio["playing"] = False
        atomic_write_json(VARIABLES_FILE, vars_data)
        for worker in swarm.workers.values():
            if worker.voice_client and worker.voice_client.is_playing():
                worker.voice_client.stop()
        return jsonify({"ok": True, "audio": audio})

    target_id = audio.get("target_account_id")
    worker = swarm.workers.get(target_id) if target_id else next(
        (w for w in swarm.workers.values() if w.voice_client and w.voice_client.is_connected()),
        None,
    )
    if not worker:
        return jsonify({"error": "No voice-connected worker available"}), 400

    try:
        playable_url, src_type, title = resolve_audio_source(audio.get("source", ""))
        audio["source_type"] = src_type
        audio["title"] = title
        audio["playing"] = True
        audio["target_account_id"] = worker.account_id
        atomic_write_json(VARIABLES_FILE, vars_data)

        worker.run_coro(
            worker._play_audio(
                playable_url,
                float(audio.get("volume", 0.65)),
                bool(audio.get("loop", True)),
                str(audio.get("filter", "none")),
            )
        )
        add_log("info", f"Playing '{title}' ({audio.get('filter', 'none')})", worker.account_id)
        return jsonify({"ok": True, "audio": audio})
    except Exception as exc:
        audio["playing"] = False
        atomic_write_json(VARIABLES_FILE, vars_data)
        add_log("error", f"Audio control failed: {exc}", worker.account_id)
        return jsonify({"error": str(exc)}), 400


@app.route("/api/screen-share", methods=["POST"])
@require_auth("user")
def api_screen_share():
    username: str = request.current_username  # type: ignore[attr-defined]
    payload = request.get_json(silent=True) or {}
    vars_data = read_json(VARIABLES_FILE, {})
    ss = vars_data.setdefault("screen_share", {})

    for k in ("active", "guild_id", "channel_id", "stream_key", "label"):
        if k in payload:
            ss[k] = bool(payload[k]) if k == "active" else str(payload[k])
    ss["updated_by"] = username
    atomic_write_json(VARIABLES_FILE, vars_data)
    add_log("info", f"Go-Live state -> active={ss.get('active')} ({ss.get('label', 'Go-Live Feed')})")
    return jsonify({"ok": True, "screen_share": ss})


bootstrap_storage()
if os.environ.get("DISABLE_AUTO_WORKERS", "0") != "1":
    threading.Thread(target=swarm.start_workers_from_disk, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)
