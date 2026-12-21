import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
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

INVITE_REGEX = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord\.com/invite|discordapp\.com/invite|discord\.com/api/invites)/([A-Za-z0-9-]+)",
    re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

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
    clean_meta: Dict[str, Dict[str, Any]] = {}
    for acc_id, meta in ACCOUNTS_META.items():
        clean_meta[acc_id] = dict(meta)
    atomic_write_json(ACCOUNTS_FILE, clean_meta)


def save_variables() -> None:
    atomic_write_json(VARIABLES_FILE, VARIABLES)


# ---------------------------------------------------------------------------
# Token Sanitization, Parsing & User-Token Preflight
# ---------------------------------------------------------------------------
def clean_token(raw: str) -> str:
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
        rest_clean = rest.strip()
        looks_like_discord_token = bool(
            re.match(r"^[A-Za-z0-9_-]{18,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{10,}$", raw)
        )
        if not looks_like_discord_token and prefix_clean and rest_clean and "." in rest_clean and len(prefix_clean) <= 40:
            return prefix_clean, clean_token(rest_clean)
    return None, clean_token(raw)


def verify_self_token_rest(token: str) -> Tuple[bool, Dict[str, Any], str]:
    """Verify a Discord user account token directly against REST /users/@me."""
    if not token:
        return False, {}, "Empty token"
    headers = {
        "Authorization": token,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    try:
        resp = requests.get("https://discord.com/api/v9/users/@me", headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            info = {
                "id": str(data.get("id", "")),
                "username": str(data.get("username", "")),
                "discriminator": str(data.get("discriminator", "0")),
            }
            return True, info, ""
        if resp.status_code == 401:
            return False, {}, "401 Unauthorized (invalid/expired user token)"
        if resp.status_code == 403:
            return False, {}, f"403 Forbidden ({resp.text[:160]})"
        return False, {}, f"HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as exc:
        return False, {}, f"REST check failed: {exc}"


def extract_invite_code(invite_link_or_code: str) -> str:
    val = (invite_link_or_code or "").strip()
    if not val:
        return ""
    match = INVITE_REGEX.search(val)
    if match:
        return match.group(1).strip()
    parsed = urllib.parse.urlparse(val)
    if parsed.path:
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            return parts[-1].strip()
    return re.sub(r"[^A-Za-z0-9-]", "", val)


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
        parts = payload.decode("utf-8").split("|")
        if len(parts) != 3:
            return None
        username, role, exp_str = parts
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
# FFmpeg Filter Builder & yt-dlp Helper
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
    af_chain = ",".join(filters)
    options = f'-vn -af "{af_chain}"'
    return before_options, options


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
# Self-Bot Worker (User Account Token Login)
# ---------------------------------------------------------------------------
class SelfBotWorker:
    def __init__(self, acc_id: str, meta: Dict[str, Any]) -> None:
        self.acc_id = acc_id
        self.meta = meta
        self.token = clean_token(meta.get("token", ""))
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
        self.self_deaf = False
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
        self.thread = threading.Thread(target=self._run_thread, name=f"selfbot-{self.acc_id}", daemon=True)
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
        sig = inspect.signature(discord.Client.__init__)
        kwargs: Dict[str, Any] = {}
        if "chunk_guilds_at_startup" in sig.parameters:
            kwargs["chunk_guilds_at_startup"] = False
        if "max_messages" in sig.parameters:
            kwargs["max_messages"] = None
        return discord.Client(**kwargs)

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
        lib_ver = getattr(discord, "__version__", "unknown")

        # Preflight REST user-token verification
        ok, info, err = await asyncio.to_thread(verify_self_token_rest, self.token)
        if ok:
            self.user_info = info
            self.status = "verified"
            add_log("INFO", f"Self token verified via REST for {info.get('username')} ({self.acc_id}).", self.acc_id, owner)
        else:
            self.status = "auth_failed"
            self.last_error = f"REST auth failed: {err}"
            add_log("ERROR", f"Self token rejected for {self.acc_id}: {err}", self.acc_id, owner)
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
                add_log("INFO", f"Self-bot gateway ready as {self.user_info['username']} ({self.acc_id}).", self.acc_id, owner)
                await self._apply_saved_presence()
                if self._watchdog_task is None or self._watchdog_task.done():
                    self._watchdog_task = asyncio.create_task(self._vc_watchdog())

            try:
                await client.start(self.token)
                break
            except discord.LoginFailure as exc:
                self.status = "login_failed"
                self.last_error = f"LoginFailure (discord={lib_ver}): {exc}"
                add_log("ERROR", f"LoginFailure for {self.acc_id}: {exc}", self.acc_id, owner)
                break
            except TypeError as exc:
                self.status = "config_error"
                self.last_error = f"Client.start TypeError (discord={lib_ver}): {exc}"
                add_log("ERROR", f"Client.start mismatch for {self.acc_id}: {exc}", self.acc_id, owner)
                break
            except Exception as exc:
                msg = str(exc)
                self.last_error = f"{type(exc).__name__}: {msg}"
                if "401" in msg or "Unauthorized" in msg or "Improper token" in msg:
                    self.status = "unauthorized"
                    add_log("ERROR", f"401/Auth rejected for {self.acc_id}: {msg}", self.acc_id, owner)
                    break
                self.status = "reconnecting"
                add_log("WARN", f"Gateway retry in {backoff}s for {self.acc_id}: {self.last_error}", self.acc_id, owner)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)

    def run_coro(self, coro: Any, timeout: float = 45.0) -> Any:
        if not self.loop or self.loop.is_closed():
            raise RuntimeError("Bot event loop is not running.")
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout=timeout)

    async def _apply_saved_presence(self) -> None:
        if not self.client or not self.client.user:
            return
        presence_str = self.meta.get("presence", "online")
        status_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }
        status_enum = status_map.get(presence_str, discord.Status.online)
        custom_text = (self.meta.get("custom_status") or "").strip()
        emoji = (self.meta.get("custom_emoji") or "").strip()
        activity = None
        if custom_text or emoji:
            label = f"{emoji} {custom_text}".strip()
            try:
                activity = discord.CustomActivity(name=label)
            except Exception:
                activity = discord.Game(name=label)
        try:
            await self.client.change_presence(status=status_enum, activity=activity)
        except Exception as exc:
            self.last_error = f"Presence error: {exc}"

    async def update_presence(self, presence: str, custom_status: str, custom_emoji: str, clear_status: bool, stay_247: bool) -> None:
        if clear_status:
            self.meta["custom_status"] = ""
            self.meta["custom_emoji"] = ""
        else:
            if custom_status is not None:
                self.meta["custom_status"] = custom_status
            if custom_emoji is not None:
                self.meta["custom_emoji"] = custom_emoji
        if presence in VALID_PRESENCES:
            self.meta["presence"] = presence
        self.meta["stay_247"] = bool(stay_247)
        await self._apply_saved_presence()

    def get_guilds_and_vcs(self) -> List[Dict[str, Any]]:
        client = self.client
        if not client or not client.is_ready():
            return []
        result: List[Dict[str, Any]] = []
        for guild in getattr(client, "guilds", []):
            vcs = []
            for ch in getattr(guild, "voice_channels", []):
                vcs.append({"id": str(ch.id), "name": ch.name})
            for st in getattr(guild, "stage_channels", []):
                vcs.append({"id": str(st.id), "name": f"[Stage] {st.name}"})
            result.append({"id": str(guild.id), "name": guild.name, "voice_channels": vcs})
        return result

    async def join_invite(self, invite_code: str) -> Dict[str, Any]:
        code = extract_invite_code(invite_code)
        if not code:
            return {"ok": False, "error": "Invalid invite code."}
        client = self.client
        if not client or not client.is_ready():
            return {"ok": False, "error": f"Account {self.acc_id} is not ready (status={self.status})."}

        try:
            if hasattr(client, "fetch_invite"):
                inv = await client.fetch_invite(code)
                if hasattr(inv, "accept"):
                    await inv.accept()
                    guild = getattr(inv, "guild", None)
                    return {
                        "ok": True,
                        "guild_id": str(getattr(guild, "id", "")),
                        "guild_name": str(getattr(guild, "name", code)),
                    }
        except Exception:
            pass

        headers = {
            "Authorization": self.token,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        last_err = "Failed to join invite."
        for version in ("v9", "v10"):
            url = f"https://discord.com/api/{version}/invites/{urllib.parse.quote(code)}"
            try:
                resp = await asyncio.to_thread(requests.post, url, headers=headers, json={}, timeout=20)
                if resp.status_code in (200, 201):
                    data = resp.json() if resp.content else {}
                    guild = data.get("guild") or {}
                    g_id = str(guild.get("id", ""))
                    g_name = str(guild.get("name", code))
                    self.last_error = None
                    return {"ok": True, "guild_id": g_id, "guild_name": g_name}
                if resp.status_code == 429:
                    retry_after = 5.0
                    try:
                        retry_after = float(resp.json().get("retry_after", 5.0))
                    except Exception:
                        pass
                    last_err = f"Rate limited (429), retry after {retry_after}s"
                    await asyncio.sleep(min(retry_after, 10.0))
                    continue
                body_txt = resp.text[:240]
                last_err = f"HTTP {resp.status_code}: {body_txt}"
                if resp.status_code in (400, 403, 404):
                    break
            except Exception as exc:
                last_err = str(exc)
        self.last_error = last_err
        return {"ok": False, "error": last_err}

    async def vc_action(self, action: str, guild_id: Optional[str] = None, channel_id: Optional[str] = None) -> Dict[str, Any]:
        client = self.client
        if not client or not client.is_ready():
            return {"ok": False, "error": "Client not ready."}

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
                    vc = await channel.connect(
                        timeout=30.0,
                        reconnect=True,
                        self_deaf=False,
                        self_mute=self.self_mute,
                    )
                if not vc or not vc.is_connected():
                    return {"ok": False, "error": "Voice connection failed post-connect verification."}
                return {"ok": True, "guild_id": str(guild.id), "channel_id": str(channel.id)}

            if action == "leave":
                self.manual_leave = True
                for vc in list(client.voice_clients):
                    if not guild_id or str(vc.guild.id) == str(guild_id):
                        await vc.disconnect(force=True)
                return {"ok": True}

            if action in ("mute", "unmute", "deafen", "undeafen"):
                if action == "mute":
                    self.self_mute = True
                elif action == "unmute":
                    self.self_mute = False
                elif action == "deafen":
                    self.self_deaf = True
                    self.self_mute = True
                elif action == "undeafen":
                    self.self_deaf = False

                for vc in list(client.voice_clients):
                    if not guild_id or str(vc.guild.id) == str(guild_id):
                        try:
                            await vc.guild.change_voice_state(
                                channel=vc.channel,
                                self_mute=self.self_mute,
                                self_deaf=self.self_deaf,
                            )
                        except Exception:
                            pass
                return {"ok": True, "self_mute": self.self_mute, "self_deaf": self.self_deaf}

            return {"ok": False, "error": f"Unknown VC action: {action}"}

    async def _vc_watchdog(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(6)
            if not self.meta.get("stay_247") or self.manual_leave:
                continue
            if not self.target_guild_id or not self.target_channel_id:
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
                            await channel.connect(
                                timeout=30.0,
                                reconnect=True,
                                self_deaf=False,
                                self_mute=self.self_mute,
                            )
                            add_log("INFO", f"24/7 watchdog reconnected {self.acc_id} to VC {channel.name}.", self.acc_id)
                        except Exception as exc:
                            self.last_error = f"Watchdog reconnect failed: {exc}"

    async def audio_control(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        client = self.client
        if not client or not client.is_ready():
            return {"ok": False, "error": "Client not ready."}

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
                    return {"ok": False, "error": "Account is not connected to a voice channel."}
                source = (payload.get("source") or self.audio_state.get("source") or "").strip()
                is_file = bool(payload.get("is_file", self.audio_state.get("is_file", False)))
                if not source:
                    return {"ok": False, "error": "No audio source or uploaded file specified."}

                title = payload.get("title") or source
                if is_file:
                    stream_target = source
                    is_stream = False
                else:
                    stream_target, title = await asyncio.to_thread(resolve_ytdl_stream, source)
                    is_stream = True

                self.audio_state["source"] = source
                self.audio_state["title"] = title
                self.audio_state["is_file"] = is_file

                before_opts, ffmpeg_opts = build_ffmpeg_options(
                    self.audio_state["filter"],
                    self.audio_state["volume"],
                    is_stream=is_stream,
                )

                def _after_play(err: Optional[Exception]) -> None:
                    if err:
                        self.last_error = f"Playback error: {err}"
                    self.audio_state["playing"] = False
                    if self.audio_state.get("loop") and not self.stop_event.is_set():
                        try:
                            asyncio.run_coroutine_threadsafe(
                                self.audio_control("play", {"guild_id": str(vc.guild.id)}),
                                self.loop,
                            )
                        except Exception:
                            pass

                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                audio_src = discord.FFmpegPCMAudio(stream_target, before_options=before_opts, options=ffmpeg_opts)
                vc.play(audio_src, after=_after_play)
                self.audio_state["playing"] = True
                return {"ok": True, "audio": dict(self.audio_state)}

            if action in ("configure", "filter", "volume") and vc and (vc.is_playing() or vc.is_paused()) and self.audio_state.get("source"):
                return await self.audio_control("play", {"guild_id": str(vc.guild.id)})

            return {"ok": True, "audio": dict(self.audio_state)}


WORKERS: Dict[str, SelfBotWorker] = {}


def spawn_worker(acc_id: str, meta: Dict[str, Any]) -> SelfBotWorker:
    worker = SelfBotWorker(acc_id, meta)
    WORKERS[acc_id] = worker
    worker.start()
    return worker


# ---------------------------------------------------------------------------
# Quota & RBAC Helpers
# ---------------------------------------------------------------------------
def get_scoped_account_ids(user: Dict[str, Any]) -> List[str]:
    role = user["role"]
    username = user["username"]
    with STATE_LOCK:
        if role == "admin":
            return list(ACCOUNTS_META.keys())
        if role == "reseller":
            managed = {username}
            for uname, rec in USERS.items():
                if rec.get("owner") == username:
                    managed.add(uname)
            return [aid for aid, m in ACCOUNTS_META.items() if m.get("owner") in managed]
        return [aid for aid, m in ACCOUNTS_META.items() if m.get("owner") == username]


def count_used_bots_by_owner(username: str) -> int:
    with STATE_LOCK:
        return sum(1 for m in ACCOUNTS_META.values() if m.get("owner") == username)


def total_assigned_quota_for_reseller(reseller_name: str) -> int:
    with STATE_LOCK:
        total = 0
        for uname, rec in USERS.items():
            if uname != reseller_name and rec.get("owner") == reseller_name:
                total += int(rec.get("quota", 0))
        return total


def can_access_account(user: Dict[str, Any], acc_id: str) -> bool:
    return acc_id in set(get_scoped_account_ids(user))


# ---------------------------------------------------------------------------
# Flask App & Auth Middleware
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def get_current_user() -> Optional[Dict[str, Any]]:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return verify_auth_token(auth[7:].strip())
    return None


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
        total_bots = len(ACCOUNTS_META)
        online_bots = sum(1 for w in WORKERS.values() if w.status == "online")
    return jsonify({
        "ok": True,
        "status": "healthy",
        "total_bots": total_bots,
        "online_bots": online_bots,
        "max_total_bots": MAX_TOTAL_BOTS,
    })


@app.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    with STATE_LOCK:
        user_rec = USERS.get(username)
        if not user_rec or not check_password_hash(user_rec.get("password_hash", ""), password):
            add_log("WARN", f"Failed login attempt for '{username}'.")
            return jsonify({"ok": False, "error": "Invalid username or password."}), 401
        role = user_rec.get("role", "user")
    token = issue_auth_token(username, role)
    add_log("INFO", f"User '{username}' ({role}) logged in.")
    return jsonify({"ok": True, "token": token, "user": {"username": username, "role": role}})


@app.get("/api/state")
@require_auth()
def api_state():
    user = request.current_user  # type: ignore[attr-defined]
    scoped_ids = get_scoped_account_ids(user)
    accounts_out: List[Dict[str, Any]] = []
    servers_out: List[Dict[str, Any]] = []
    audio_out: Dict[str, Any] = {}

    with STATE_LOCK:
        for aid in scoped_ids:
            meta = ACCOUNTS_META.get(aid, {})
            worker = WORKERS.get(aid)
            guilds = worker.get_guilds_and_vcs() if worker else []
            for g in guilds:
                servers_out.append({"account_id": aid, "account_label": meta.get("label", aid), **g})
            if not audio_out and worker:
                audio_out = dict(worker.audio_state)
            accounts_out.append(
                {
                    "id": aid,
                    "label": meta.get("label", aid),
                    "owner": meta.get("owner"),
                    "presence": meta.get("presence", "online"),
                    "custom_status": meta.get("custom_status", ""),
                    "custom_emoji": meta.get("custom_emoji", ""),
                    "stay_247": bool(meta.get("stay_247", False)),
                    "status": worker.status if worker else "stopped",
                    "last_error": worker.last_error if worker else meta.get("last_error"),
                    "user": worker.user_info if worker else {},
                    "guilds_count": len(guilds),
                    "self_mute": worker.self_mute if worker else False,
                    "self_deaf": worker.self_deaf if worker else False,
                    "audio": worker.audio_state if worker else {},
                }
            )

        user_rec = USERS.get(user["username"], {})
        quota_info = {
            "role": user["role"],
            "quota": int(user_rec.get("quota", 0)),
            "used": count_used_bots_by_owner(user["username"]),
            "total_bots": len(ACCOUNTS_META),
            "max_total_bots": MAX_TOTAL_BOTS,
        }
        assignable_users = []
        if user["role"] == "admin":
            assignable_users = list(USERS.keys())
        elif user["role"] == "reseller":
            assignable_users = [u for u, r in USERS.items() if u == user["username"] or r.get("owner") == user["username"]]
        else:
            assignable_users = [user["username"]]

    with LOGS_LOCK:
        logs_out = list(LOGS[-150:])

    return jsonify(
        {
            "ok": True,
            "user": user,
            "quota": quota_info,
            "assignable_users": assignable_users,
            "accounts": accounts_out,
            "servers": servers_out,
            "audio": audio_out,
            "variables": dict(VARIABLES),
            "logs": logs_out,
        }
    )


@app.get("/api/users")
@require_auth(["admin", "reseller"])
def api_users_list():
    user = request.current_user  # type: ignore[attr-defined]
    with STATE_LOCK:
        out = []
        for uname, rec in USERS.items():
            if user["role"] == "reseller" and uname != user["username"] and rec.get("owner") != user["username"]:
                continue
            out.append(
                {
                    "username": uname,
                    "role": rec.get("role", "user"),
                    "quota": int(rec.get("quota", 0)),
                    "used": count_used_bots_by_owner(uname),
                    "owner": rec.get("owner"),
                    "created_at": rec.get("created_at"),
                }
            )
    return jsonify({"ok": True, "users": out})


@app.post("/api/users")
@require_auth(["admin", "reseller"])
def api_users_create():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    role = (data.get("role") or "user").strip()
    quota = int(data.get("quota", 1))

    if not username or len(password) < 6:
        return jsonify({"ok": False, "error": "Username required and password must be at least 6 chars."}), 400
    if role not in VALID_ROLES:
        return jsonify({"ok": False, "error": "Invalid role."}), 400
    if user["role"] == "reseller" and role != "user":
        return jsonify({"ok": False, "error": "Resellers can only create 'user' accounts."}), 403
    if quota < 0:
        return jsonify({"ok": False, "error": "Quota must be non-negative."}), 400

    with STATE_LOCK:
        if username in USERS:
            return jsonify({"ok": False, "error": "User already exists."}), 409
        if user["role"] == "reseller":
            reseller_rec = USERS[user["username"]]
            reseller_quota = int(reseller_rec.get("quota", 0))
            already_assigned = total_assigned_quota_for_reseller(user["username"])
            if already_assigned + quota > reseller_quota:
                return jsonify({"ok": False, "error": "Exceeds your reseller quota allocation."}), 400
            owner = user["username"]
        else:
            owner = data.get("owner") or None

        USERS[username] = {
            "username": username,
            "password_hash": generate_password_hash(password),
            "role": role,
            "quota": quota,
            "owner": owner,
            "created_at": now_iso(),
        }
        save_users()

    add_log("INFO", f"User '{username}' ({role}, quota={quota}) created by '{user['username']}'.")
    return jsonify({"ok": True, "username": username})


@app.delete("/api/users/<username>")
@require_auth(["admin", "reseller"])
def api_users_delete(username: str):
    user = request.current_user  # type: ignore[attr-defined]
    if username == DEFAULT_ADMIN_USER or username == user["username"]:
        return jsonify({"ok": False, "error": "Cannot delete this user."}), 400
    with STATE_LOCK:
        rec = USERS.get(username)
        if not rec:
            return jsonify({"ok": False, "error": "User not found."}), 404
        if user["role"] == "reseller" and rec.get("owner") != user["username"]:
            return jsonify({"ok": False, "error": "Forbidden."}), 403
        del USERS[username]
        save_users()
    add_log("INFO", f"User '{username}' deleted by '{user['username']}'.")
    return jsonify({"ok": True})


@app.post("/api/users/<username>/quota")
@require_auth(["admin", "reseller"])
def api_users_quota(username: str):
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    try:
        new_quota = int(data.get("quota"))
    except Exception:
        return jsonify({"ok": False, "error": "Invalid quota integer."}), 400
    if new_quota < 0:
        return jsonify({"ok": False, "error": "Quota cannot be negative."}), 400

    with STATE_LOCK:
        target = USERS.get(username)
        if not target:
            return jsonify({"ok": False, "error": "User not found."}), 404
        if user["role"] == "reseller" and target.get("owner") != user["username"]:
            return jsonify({"ok": False, "error": "Forbidden."}), 403

        used = count_used_bots_by_owner(username)
        if new_quota < used:
            return jsonify({"ok": False, "error": f"Quota ({new_quota}) cannot be less than currently used bots ({used})."}), 400

        if target.get("role") == "reseller":
            assigned = total_assigned_quota_for_reseller(username)
            if new_quota < assigned:
                return jsonify({"ok": False, "error": f"Reseller quota ({new_quota}) cannot be less than assigned child quotas ({assigned})."}), 400

        if user["role"] == "reseller":
            reseller_quota = int(USERS[user["username"]].get("quota", 0))
            old_quota = int(target.get("quota", 0))
            other_assigned = total_assigned_quota_for_reseller(user["username"]) - old_quota
            if other_assigned + new_quota > reseller_quota:
                return jsonify({"ok": False, "error": "Exceeds reseller quota cap."}), 400

        if new_quota > MAX_TOTAL_BOTS:
            return jsonify({"ok": False, "error": f"Exceeds global MAX_TOTAL_BOTS ({MAX_TOTAL_BOTS})."}), 400

        target["quota"] = new_quota
        save_users()

    add_log("INFO", f"Quota for '{username}' updated to {new_quota} by '{user['username']}'.")
    return jsonify({"ok": True, "username": username, "quota": new_quota})


@app.post("/api/accounts")
@require_auth()
def api_accounts_add():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    raw_tokens = (data.get("tokens") or "").splitlines()
    owner = (data.get("owner") or user["username"]).strip()
    if user["role"] == "user":
        owner = user["username"]

    added: List[str] = []
    errors: List[str] = []

    for line in raw_tokens:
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
            if user["role"] == "reseller" and owner != user["username"] and owner_rec.get("owner") != user["username"]:
                errors.append(f"Not allowed to assign to '{owner}'.")
                continue
            used = count_used_bots_by_owner(owner)
            quota = int(owner_rec.get("quota", 0))
            if user["role"] != "admin" and used >= quota:
                errors.append(f"Quota reached for '{owner}' ({used}/{quota}).")
                continue

            acc_id = f"acc_{uuid.uuid4().hex[:8]}"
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


@app.post("/api/accounts/<acc_id>/assign")
@require_auth(["admin", "reseller"])
def api_accounts_assign(acc_id: str):
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    new_owner = (data.get("owner") or "").strip()
    with STATE_LOCK:
        if acc_id not in ACCOUNTS_META:
            return jsonify({"ok": False, "error": "Account not found."}), 404
        if not can_access_account(user, acc_id):
            return jsonify({"ok": False, "error": "Forbidden."}), 403
        target_user = USERS.get(new_owner)
        if not target_user:
            return jsonify({"ok": False, "error": "Target user not found."}), 404
        if user["role"] != "admin":
            used = count_used_bots_by_owner(new_owner)
            if used >= int(target_user.get("quota", 0)):
                return jsonify({"ok": False, "error": "Target user quota full."}), 400
        ACCOUNTS_META[acc_id]["owner"] = new_owner
        if acc_id in WORKERS:
            WORKERS[acc_id].meta["owner"] = new_owner
        save_accounts_meta()
    add_log("INFO", f"Account {acc_id} assigned to '{new_owner}' by '{user['username']}'.")
    return jsonify({"ok": True})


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
    add_log("INFO", f"Account {acc_id} removed by '{user['username']}'.")
    return jsonify({"ok": True})


@app.post("/api/accounts/clear")
@require_auth()
def api_accounts_clear():
    user = request.current_user  # type: ignore[attr-defined]
    scoped_ids = get_scoped_account_ids(user)
    removed_workers: List[SelfBotWorker] = []
    with STATE_LOCK:
        for aid in scoped_ids:
            ACCOUNTS_META.pop(aid, None)
            w = WORKERS.pop(aid, None)
            if w:
                removed_workers.append(w)
        save_accounts_meta()
    for w in removed_workers:
        w.stop()
    add_log("INFO", f"Cleared {len(scoped_ids)} accounts for '{user['username']}'.")
    return jsonify({"ok": True, "removed": len(scoped_ids)})


@app.post("/api/invite/join")
@require_auth()
def api_invite_join():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    invite_raw = (data.get("invite_link") or data.get("invite_code") or "").strip()
    code = extract_invite_code(invite_raw)
    if not code:
        return jsonify({"ok": False, "error": "Invalid invite link or code."}), 400

    scoped_ids = get_scoped_account_ids(user)
    if target == "ALL":
        target_ids = scoped_ids
    else:
        if target not in scoped_ids:
            return jsonify({"ok": False, "error": "Account not in scope or not found."}), 403
        target_ids = [target]

    results: List[Dict[str, Any]] = []
    for idx, aid in enumerate(target_ids):
        if idx > 0:
            time.sleep(1.5)
        worker = WORKERS.get(aid)
        if not worker:
            results.append({"account_id": aid, "ok": False, "error": "Worker not running."})
            continue
        try:
            res = worker.run_coro(worker.join_invite(code), timeout=35.0)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        res["account_id"] = aid
        results.append(res)
        if res.get("ok"):
            add_log("INFO", f"Invite {code} joined by {aid} -> {res.get('guild_name')} ({res.get('guild_id')})", aid, user["username"])
        else:
            add_log("WARN", f"Invite {code} failed for {aid}: {res.get('error')}", aid, user["username"])

    return jsonify({"ok": True, "code": code, "results": results})


@app.post("/api/status/update")
@require_auth()
def api_status_update():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    presence = (data.get("presence") or "online").strip()
    custom_status = data.get("custom_status", "")
    custom_emoji = data.get("custom_emoji", "")
    clear_status = bool(data.get("clear_status", False))
    stay_247 = bool(data.get("stay_247", False))

    scoped_ids = get_scoped_account_ids(user)
    target_ids = scoped_ids if target == "ALL" else ([target] if target in scoped_ids else [])
    if not target_ids:
        return jsonify({"ok": False, "error": "No valid accounts in target scope."}), 400

    updated = []
    for aid in target_ids:
        with STATE_LOCK:
            meta = ACCOUNTS_META.get(aid)
            if not meta:
                continue
            meta["presence"] = presence
            if clear_status:
                meta["custom_status"] = ""
                meta["custom_emoji"] = ""
            else:
                meta["custom_status"] = custom_status
                meta["custom_emoji"] = custom_emoji
            meta["stay_247"] = stay_247
            save_accounts_meta()
        worker = WORKERS.get(aid)
        if worker and worker.loop and not worker.loop.is_closed():
            try:
                worker.run_coro(worker.update_presence(presence, custom_status, custom_emoji, clear_status, stay_247), timeout=15.0)
                updated.append(aid)
            except Exception as exc:
                add_log("WARN", f"Presence update failed for {aid}: {exc}", aid)
    return jsonify({"ok": True, "updated": updated})


@app.post("/api/vc/action")
@require_auth()
def api_vc_action():
    user = request.current_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    target = (data.get("target") or "ALL").strip()
    action = (data.get("action") or "").strip()
    guild_id = data.get("guild_id")
    channel_id = data.get("channel_id")

    scoped_ids = get_scoped_account_ids(user)
    target_ids = scoped_ids if target == "ALL" else ([target] if target in scoped_ids else [])
    if not target_ids:
        return jsonify({"ok": False, "error": "No valid target accounts."}), 400

    results = []
    for aid in target_ids:
        worker = WORKERS.get(aid)
        if not worker:
            results.append({"account_id": aid, "ok": False, "error": "Worker not running."})
            continue
        try:
            res = worker.run_coro(worker.vc_action(action, guild_id, channel_id), timeout=40.0)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        res["account_id"] = aid
        results.append(res)
    return jsonify({"ok": True, "results": results})


@app.post("/api/audio/upload")
@require_auth()
def api_audio_upload():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file provided."}), 400
    f = request.files["file"]
    if not f.filename:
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
    if not target_ids:
        return jsonify({"ok": False, "error": "No valid target accounts."}), 400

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


@app.post("/api/variables")
@require_auth(["admin"])
def api_variables_set():
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip()
    value = str(data.get("value", ""))
    if not key:
        return jsonify({"ok": False, "error": "Key is required."}), 400
    with STATE_LOCK:
        VARIABLES[key] = value
        save_variables()
    return jsonify({"ok": True, "variables": dict(VARIABLES)})


@app.delete("/api/variables/<key>")
@require_auth(["admin"])
def api_variables_delete(key: str):
    with STATE_LOCK:
        VARIABLES.pop(key, None)
        save_variables()
    return jsonify({"ok": True, "variables": dict(VARIABLES)})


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
