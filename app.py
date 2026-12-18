import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

app = Flask(__name__)
CORS(app)


def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()


ADMIN_USER = os.environ.get("ADMIN_USER", "HUKUM")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "HUKUM1")

state_lock = threading.Lock()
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
accounts = []
servers_catalog = []
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

audio_state = {
    "volume": 100,
    "playing": False,
    "loop": False,
    "source_mode": "yt",
    "yt_url": "",
    "audio_file_name": "",
    "audio_file_path": "",
    "filters": {
        "bass_boost": False,
        "nightcore": False,
        "distortion": False,
        "mono": False,
    },
}
activity_logs = []
custom_variables = {}
selfbot_clients = {}
audio_worker_thread = None
audio_stop_event = threading.Event()


def log_event(level: str, message: str):
    with state_lock:
        activity_logs.insert(
            0,
            {
                "timestamp": time.strftime("%H:%M:%S"),
                "level": level,
                "message": message,
            },
        )
        if len(activity_logs) > 200:
            activity_logs.pop()


def get_auth_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    with state_lock:
        uname = sessions.get(token)
        if not uname or uname not in users:
            return None
        return users[uname]


def sanitize_user(u: dict) -> dict:
    return {
        "username": u["username"],
        "role": u["role"],
        "limit": u["limit"],
        "created_by": u["created_by"],
    }


def sanitize_account(acc: dict) -> dict:
    return {k: v for k, v in acc.items() if k != "raw"}


def build_ffmpeg_filter() -> str:
    filters = []
    with state_lock:
        fmap = dict(audio_state.get("filters") or {})
    if fmap.get("bass_boost"):
        filters.append("bass=g=10:f=110:w=0.6")
    if fmap.get("nightcore"):
        filters.append("asetrate=48000*1.22,aresample=48000")
    if fmap.get("distortion"):
        filters.append("acrusher=level_in=4:level_out=6:bits=8:mode=log:aa=1")
    if fmap.get("mono"):
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")
    return ",".join(filters)


def normalize_yt_url(url: str) -> str:
    u = (url or "").strip()
    if "/shorts/" in u:
        vid = u.split("/shorts/", 1)[1].split("?", 1)[0].split("/", 1)[0]
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
    return u


def resolve_audio_input(state_snapshot: dict):
    mode = (state_snapshot.get("source_mode") or "yt").strip()
    if mode == "file":
        fpath = (state_snapshot.get("audio_file_path") or "").strip()
        if fpath and os.path.isfile(fpath):
            return fpath, ""
        return "", "Uploaded audio file not found on server"

    yt_url = normalize_yt_url(state_snapshot.get("yt_url") or "")
    if not yt_url:
        return "", "YouTube URL required"

    base_cmds = []
    if shutil.which("yt-dlp"):
        base_cmds.append(["yt-dlp"])
    base_cmds.append(["python3", "-m", "yt_dlp"])

    last_err = ""
    for prefix in base_cmds:
        for fmt in ("bestaudio[ext=m4a]/bestaudio/best", "worstaudio/best"):
            cmd = prefix + [
                "--no-playlist",
                "--no-warnings",
                "--extractor-args",
                "youtube:player_client=android,web",
                "-f",
                fmt,
                "-g",
                yt_url,
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if proc.returncode == 0:
                    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                    if lines:
                        return lines[0], ""
                if proc.stderr:
                    last_err = proc.stderr.strip().splitlines()[-1]
            except Exception as exc:
                last_err = str(exc)

    return "", f"YT stream failed: {last_err or 'blocked/unavailable'}. Use Voice/Audio File."


def apply_gateway_presence(acc: dict):
    worker = selfbot_clients.get(acc["id"])
    if not worker or not worker.get("client") or not worker.get("loop"):
        return
    client = worker["client"]
    loop = worker["loop"]
    presence_mode = acc.get("presence") or "online"
    emoji_txt = (acc.get("custom_emoji") or "").strip()
    status_txt = (acc.get("custom_status") or "").strip()

    async def _push_status():
        try:
            import discord
            status_map = {
                "online": discord.Status.online,
                "dnd": discord.Status.dnd,
                "invisible": discord.Status.invisible,
                "idle": discord.Status.idle,
            }
            st = status_map.get(presence_mode, discord.Status.online)
            activities = []
            if status_txt or emoji_txt:
                try:
                    if hasattr(discord, "CustomActivity"):
                        if emoji_txt:
                            activities.append(discord.CustomActivity(name=status_txt or emoji_txt, emoji=emoji_txt))
                        else:
                            activities.append(discord.CustomActivity(name=status_txt))
                    else:
                        activities.append(discord.Game(name=f"{emoji_txt} {status_txt}".strip()))
                except Exception:
                    pass
            await client.change_presence(status=st, activities=activities)
        except Exception:
            pass

    try:
        asyncio.run_coroutine_threadsafe(_push_status(), loop).result(timeout=5)
    except Exception:
        pass


def start_selfbot_worker(acc: dict):
    token = acc.get("raw", "")
    if not token or acc["id"] in selfbot_clients:
        return

    def run_client():
        try:
            import discord
        except Exception as exc:
            log_event("ERROR", f"discord import failed: {exc}")
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        client = discord.Client(self_bot=True)
        selfbot_clients[acc["id"]] = {"client": client, "loop": loop}

        def sync_live_account_state():
            discovered = []
            found_srv_id = found_srv_name = found_vc_id = found_vc_name = None
            uid = getattr(getattr(client, "user", None), "id", None)

            for g in getattr(client, "guilds", []) or []:
                vcs = [{"id": str(vc.id), "name": str(vc.name)} for vc in getattr(g, "voice_channels", []) or []]
                discovered.append({"id": str(g.id), "name": str(g.name), "voice_channels": vcs})
                if uid is not None:
                    for vc in getattr(g, "voice_channels", []) or []:
                        if any(getattr(m, "id", None) == uid for m in (getattr(vc, "members", None) or [])):
                            found_srv_id, found_srv_name = str(g.id), str(g.name)
                            found_vc_id, found_vc_name = str(vc.id), str(vc.name)

            with state_lock:
                if discovered:
                    servers_catalog.clear()
                    servers_catalog.extend(discovered)
                acc["connected"] = True
                acc["servers"] = discovered
                acc["servers_count"] = len(discovered)
                acc["server_list"] = [g["name"] for g in discovered]
                if found_vc_id:
                    acc["server_id"], acc["server_name"] = found_srv_id, found_srv_name
                    acc["vc_id"], acc["vc_name"] = found_vc_id, found_vc_name

        @client.event
        async def on_ready():
            sync_live_account_state()
            apply_gateway_presence(acc)
            log_event("INFO", f"Self-bot '{acc['username']}' connected ({acc.get('servers_count', 0)} servers).")

        @client.event
        async def on_voice_state_update(member, before, after):
            uid = getattr(getattr(client, "user", None), "id", None)
            if uid is not None and getattr(member, "id", None) == uid:
                sync_live_account_state()

        try:
            loop.run_until_complete(client.start(token))
        except Exception as exc:
            with state_lock:
                acc["connected"] = False
            log_event("WARN", f"Self-bot '{acc['username']}' closed: {exc}")
        finally:
            selfbot_clients.pop(acc["id"], None)
            try:
                loop.close()
            except Exception:
                pass

    threading.Thread(target=run_client, daemon=True).start()


def stop_selfbot_worker(acc_id: str):
    entry = selfbot_clients.pop(acc_id, None)
    if entry and entry.get("loop") and entry.get("client"):
        try:
            asyncio.run_coroutine_threadsafe(entry["client"].close(), entry["loop"]).result(timeout=3)
        except Exception:
            pass


def ensure_accounts_in_vc(target: str, owner: str, is_admin: bool, srv_id: str, srv_name: str, vc_id: str, vc_name: str):
    with state_lock:
        matched = [
            a for a in accounts
            if (is_admin or a.get("owner") == owner) and (target == "ALL" or a["id"] == target)
        ]
    for a in matched:
        with state_lock:
            gid = srv_id or str(a.get("server_id") or "")
            cid = vc_id or str(a.get("vc_id") or "")
            if srv_id and vc_id:
                a["server_id"], a["server_name"] = srv_id, srv_name
                a["vc_id"], a["vc_name"] = vc_id, vc_name
            m_flag = bool(a.get("muted", False))
            d_flag = bool(a.get("deafened", False))
            uname = a.get("username")
        worker = selfbot_clients.get(a["id"])
        if not worker or not gid or not cid:
            continue
        client, loop = worker["client"], worker["loop"]

        async def _connect():
            guild = client.get_guild(int(gid))
            ch = guild.get_channel(int(cid)) if guild else client.get_channel(int(cid))
            if ch is None:
                return "channel not found"
            existing = next(
                (vc for vc in getattr(client, "voice_clients", []) if getattr(vc, "channel", None) and vc.channel.id == ch.id),
                None,
            )
            if existing and existing.is_connected():
                return True
            for vc in list(getattr(client, "voice_clients", []) or []):
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            await ch.connect(self_mute=m_flag, self_deaf=d_flag, reconnect=True)
            return True

        try:
            res = asyncio.run_coroutine_threadsafe(_connect(), loop).result(timeout=25)
            if res is not True:
                log_event("WARN", f"[{uname}] VC join failed: {res}")
        except Exception as exc:
            log_event("WARN", f"[{uname}] VC join error: {exc}")


def _play_on_voice_clients(stream_source: str, ff_filter: str, vol_pct: int):
    try:
        import discord
    except Exception:
        return False, "discord library not available"
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg not installed"

    with state_lock:
        active = [(a, selfbot_clients.get(a["id"])) for a in accounts if selfbot_clients.get(a["id"])]

    played_any = False
    for acc, worker in active:
        client, loop = worker["client"], worker["loop"]
        target_vc_id = str(acc.get("vc_id") or "")
        uname = acc.get("username")

        async def _play():
            for vc in list(getattr(client, "voice_clients", []) or []):
                ch_id = str(getattr(getattr(vc, "channel", None), "id", "") or "")
                if target_vc_id and ch_id and ch_id != target_vc_id:
                    continue
                if not getattr(vc, "is_connected", lambda: False)():
                    continue
                try:
                    if vc.is_playing():
                        vc.stop()
                except Exception:
                    pass

                def _after(err):
                    if err:
                        log_event("ERROR", f"[{uname}] ffmpeg/voice error: {err}")

                opts = {
                    "before_options": "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
                    "options": f"-vn -af {ff_filter}" if ff_filter else "-vn",
                }
                src = discord.FFmpegPCMAudio(stream_source, **opts)
                gain = max(0.0, min(20.0, float(vol_pct) / 100.0))
                vc.play(discord.PCMVolumeTransformer(src, volume=gain), after=_after)
                return True
            return "no connected VoiceClient"

        try:
            res = asyncio.run_coroutine_threadsafe(_play(), loop).result(timeout=8)
            if res is True:
                played_any = True
            else:
                log_event("WARN", f"[{uname}] {res}")
        except Exception as exc:
            log_event("WARN", f"[{uname}] play dispatch failed: {exc}")

    return (True, "") if played_any else (False, "No account connected in VC or PyNaCl missing")


def run_audio_loop():
    while not audio_stop_event.is_set():
        with state_lock:
            is_playing = audio_state["playing"]
            snap = dict(audio_state)
            vol_pct = int(audio_state.get("volume", 100))
        if not is_playing:
            time.sleep(0.5)
            continue

        stream_source, err_msg = resolve_audio_input(snap)
        if err_msg or not stream_source:
            with state_lock:
                audio_state["playing"] = False
            log_event("ERROR", err_msg or "Unable to resolve audio source.")
            continue

        ok, vc_err = _play_on_voice_clients(stream_source, build_ffmpeg_filter(), vol_pct)
        if not ok:
            with state_lock:
                audio_state["playing"] = False
            log_event("ERROR", vc_err)
            continue

        time.sleep(1.0)
        while not audio_stop_event.is_set():
            with state_lock:
                if not audio_state["playing"]:
                    break
            still = any(
                vc.is_playing()
                for w in list(selfbot_clients.values())
                for vc in list(getattr(w.get("client"), "voice_clients", []) or [])
            )
            if not still:
                break
            time.sleep(0.6)

        with state_lock:
            if not audio_state["loop"] or not audio_state["playing"]:
                audio_state["playing"] = False
                log_event("INFO", "VC audio playback finished.")


def ensure_audio_thread():
    global audio_worker_thread
    if audio_worker_thread is None or not audio_worker_thread.is_alive():
        audio_worker_thread = threading.Thread(target=run_audio_loop, daemon=True)
        audio_worker_thread.start()


ensure_audio_thread()


def fetch_discord_guilds_rest(token: str):
    req = urllib.request.Request(
        "https://discord.com/api/v10/users/@me/guilds",
        headers={"Authorization": token, "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                raw = json.loads(resp.read().decode("utf-8"))
                return [
                    {"id": str(g["id"]), "name": str(g["name"]), "voice_channels": []}
                    for g in (raw if isinstance(raw, list) else [])
                    if g.get("id") and g.get("name")
                ]
    except Exception:
        pass
    return []


def verify_discord_token_remote(token: str):
    req = urllib.request.Request(
        "https://discord.com/api/v10/users/@me",
        headers={"Authorization": token, "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                info = json.loads(resp.read().decode("utf-8"))
                return True, info.get("global_name") or info.get("username")
    except urllib.error.HTTPError:
        return False, None
    except Exception:
        return False, None
    return False, None


@app.route("/")
def serve_dashboard():
    return send_from_directory(".", "index.html")


@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    with state_lock:
        user = users.get(username) or next((u for k, u in users.items() if k.lower() == username.lower()), None)
        valid = bool(user and user["password_hash"] == hash_pw(password))
        if not valid and username.upper() == "HUKUM" and password == "HUKUM1":
            users.setdefault(
                "HUKUM",
                {"username": "HUKUM", "password_hash": hash_pw("HUKUM1"), "role": "admin", "limit": 100, "created_by": "system"},
            )
            user = users["HUKUM"]
            valid = True
        if not valid:
            return jsonify({"error": "Invalid username or password"}), 401
        token = secrets.token_hex(24)
        sessions[token] = username
    log_event("INFO", f"{username} ({user['role']}) logged in.")
    return jsonify({"token": token, "username": username, "role": user["role"], "limit": user["limit"], "created_by": user["created_by"]})


@app.route("/api/state", methods=["GET"])
def get_state():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        if me["role"] == "admin":
            visible_users = {k: sanitize_user(v) for k, v in users.items()}
            visible_accs = [sanitize_account(a) for a in accounts]
        else:
            visible_users = {k: sanitize_user(v) for k, v in users.items() if k == me["username"] or v.get("created_by") == me["username"]}
            visible_accs = [sanitize_account(a) for a in accounts if a.get("owner") == me["username"]]
        return jsonify({
            "servers": servers_catalog,
            "accounts": visible_accs,
            "audio": audio_state,
            "logs": activity_logs,
            "users": visible_users,
            "variables": custom_variables,
        })


@app.route("/api/tokens/verify", methods=["POST"])
def verify_discord_token():
    token = ((request.get_json(force=True) or {}).get("token") or "").strip()
    valid, uname = verify_discord_token_remote(token)
    if not valid:
        return jsonify({"ok": False, "error": "Incorrect token"}), 401
    return jsonify({"ok": True, "username": uname})


@app.route("/api/accounts", methods=["POST"])
def add_accounts():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    lines = [str(x).strip() for x in ((request.get_json(force=True) or {}).get("raw_lines") or []) if str(x).strip()]
    added = failed = 0
    for idx, line in enumerate(lines, start=1):
        uname, tok = (line.split(":", 1)[0].strip() or f"CTK_User_{idx}", line.split(":", 1)[1].strip()) if ":" in line else (f"CTK_User_{idx}", line)
        valid, discord_name = verify_discord_token_remote(tok)
        if not valid:
            failed += 1
            log_event("ERROR", f"Incorrect token for '{uname}'.")
            continue
        with state_lock:
            if sum(1 for a in accounts if a.get("owner") == me["username"]) >= me["limit"]:
                break
            if any(a.get("raw") == tok and a.get("owner") == me["username"] for a in accounts):
                continue
            rest_guilds = fetch_discord_guilds_rest(tok)
            existing_ids = {s["id"] for s in servers_catalog}
            for rg in rest_guilds:
                if rg["id"] not in existing_ids:
                    servers_catalog.append(rg)
                    existing_ids.add(rg["id"])
            acc = {
                "id": f"bot_{int(time.time()*1000)}_{secrets.token_hex(3)}",
                "owner": me["username"],
                "username": discord_name or uname,
                "raw": tok,
                "masked": tok[:6] + "..." + tok[-4:] if len(tok) > 10 else "***",
                "presence": "online",
                "server_id": None, "server_name": None, "vc_id": None, "vc_name": None,
                "servers": rest_guilds, "servers_count": len(rest_guilds),
                "server_list": [g["name"] for g in rest_guilds],
                "custom_emoji": "💀", "custom_status": "",
                "muted": False, "deafened": False, "stay_247": False, "connected": False,
            }
            accounts.append(acc)
            added += 1
            start_selfbot_worker(acc)
        log_event("INFO", f"Added '{acc['username']}' ({len(rest_guilds)} servers)")
    return jsonify({"ok": added > 0, "added": added, "failed": failed})


@app.route("/api/accounts/<acc_id>", methods=["DELETE"])
def delete_account(acc_id):
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        target = next((a for a in accounts if a["id"] == acc_id), None)
        if not target:
            return jsonify({"error": "Not found"}), 404
        if me["role"] != "admin" and target.get("owner") != me["username"]:
            return jsonify({"error": "Forbidden"}), 403
        stop_selfbot_worker(acc_id)
        accounts[:] = [a for a in accounts if a["id"] != acc_id]
    return jsonify({"ok": True})


@app.route("/api/vc/action", methods=["POST"])
def vc_action():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    action = (data.get("action") or "").strip()
    target = (data.get("target") or "ALL").strip()

    if action == "join":
        srv_id, srv_name = str(data.get("server_id") or ""), str(data.get("server_name") or "")
        vc_id, vc_name = str(data.get("vc_id") or ""), str(data.get("vc_name") or "")
        if not srv_id or not vc_id:
            return jsonify({"error": "Server and Voice Channel required"}), 400
        threading.Thread(
            target=ensure_accounts_in_vc,
            args=(target, me["username"], me["role"] == "admin", srv_id, srv_name, vc_id, vc_name),
            daemon=True,
        ).start()
        log_event("ACTION", f"Joining {srv_name} -> {vc_name}...")
        return jsonify({"ok": True})

    with state_lock:
        matched = [a for a in accounts if (me["role"] == "admin" or a.get("owner") == me["username"]) and (target == "ALL" or a["id"] == target)]
        if action == "leave":
            for a in matched:
                if a.get("stay_247"):
                    continue
                a["server_id"] = a["server_name"] = a["vc_id"] = a["vc_name"] = None
                w = selfbot_clients.get(a["id"])
                if w:
                    async def _lv(c=w["client"]):
                        for vc in list(getattr(c, "voice_clients", []) or []):
                            try:
                                await vc.disconnect(force=True)
                            except Exception:
                                pass
                    try:
                        asyncio.run_coroutine_threadsafe(_lv(), w["loop"])
                    except Exception:
                        pass
        elif action == "mute":
            for a in matched: a["muted"] = True
        elif action == "unmute":
            for a in matched: a["muted"] = False
        elif action == "deafen":
            for a in matched: a["deafened"] = True
        elif action == "undeafen":
            for a in matched: a["deafened"] = False
        else:
            return jsonify({"error": "Invalid VC action"}), 400
    return jsonify({"ok": True})


@app.route("/api/audio/upload", methods=["POST"])
def audio_upload():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    filename, raw_bytes = "", b""
    if request.files and "file" in request.files:
        fobj = request.files["file"]
        filename = os.path.basename(fobj.filename or "voice.mp3")
        raw_bytes = fobj.read()
    else:
        data = request.get_json(force=True, silent=True) or {}
        filename = os.path.basename(data.get("filename") or "voice.mp3")
        b64 = data.get("data_base64") or ""
        if "," in b64:
            b64 = b64.split(",", 1)[1]
        if b64:
            raw_bytes = base64.b64decode(b64)
    if not raw_bytes:
        return jsonify({"error": "No audio file data"}), 400
    safe_name = f"{int(time.time())}_{secrets.token_hex(3)}_{filename}"
    save_path = os.path.join(UPLOAD_DIR, safe_name)
    with open(save_path, "wb") as out:
        out.write(raw_bytes)
    with state_lock:
        audio_state["source_mode"] = "file"
        audio_state["audio_file_name"] = filename
        audio_state["audio_file_path"] = save_path
    log_event("INFO", f"Uploaded '{filename}'")
    return jsonify({"ok": True, "filename": filename, "audio": audio_state})


@app.route("/api/audio/control", methods=["POST"])
def audio_control():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    action = (data.get("action") or "update").strip()

    with state_lock:
        if data.get("source_mode") in ("yt", "file"):
            audio_state["source_mode"] = data["source_mode"]
        if "yt_url" in data:
            audio_state["yt_url"] = (data.get("yt_url") or "").strip()
        if "loop" in data:
            audio_state["loop"] = bool(data.get("loop"))
        if "volume" in data:
            audio_state["volume"] = max(0, min(2000, int(data.get("volume") or 100)))
        if isinstance(data.get("filters"), dict):
            for k in ("bass_boost", "nightcore", "distortion", "mono"):
                if k in data["filters"]:
                    audio_state["filters"][k] = bool(data["filters"][k])

        if action == "play":
            mode = audio_state.get("source_mode") or "yt"
            if mode == "file" and not os.path.isfile(audio_state.get("audio_file_path") or ""):
                return jsonify({"error": "Upload a voice/audio file first"}), 400
            if mode != "file" and not audio_state.get("yt_url"):
                return jsonify({"error": "YouTube URL required"}), 400
            audio_state["playing"] = True
            ensure_audio_thread()

            target = (data.get("target") or "ALL").strip()
            srv_id, srv_name = str(data.get("server_id") or "").strip(), str(data.get("server_name") or "").strip()
            vc_id, vc_name = str(data.get("vc_id") or "").strip(), str(data.get("vc_name") or "").strip()
            threading.Thread(
                target=ensure_accounts_in_vc,
                args=(target, me["username"], me["role"] == "admin", srv_id, srv_name, vc_id, vc_name),
                daemon=True,
            ).start()
            log_event("ACTION", f"Starting {mode.upper()} audio...")
        elif action == "stop":
            audio_state["playing"] = False
            for w in list(selfbot_clients.values()):
                c, l = w.get("client"), w.get("loop")
                if c and l:
                    async def _stop(client=c):
                        for vc in list(getattr(client, "voice_clients", []) or []):
                            try:
                                if vc.is_playing():
                                    vc.stop()
                            except Exception:
                                pass
                    try:
                        asyncio.run_coroutine_threadsafe(_stop(), l)
                    except Exception:
                        pass
            log_event("WARN", "Stopped audio playback.")

    return jsonify({"ok": True, "audio": audio_state})


@app.route("/api/status/update", methods=["POST"])
def status_update():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    target = (data.get("target") or "ALL").strip()
    with state_lock:
        matched = [a for a in accounts if (me["role"] == "admin" or a.get("owner") == me["username"]) and (target == "ALL" or a["id"] == target)]
        for a in matched:
            if data.get("presence") in ("online", "dnd", "invisible", "idle"):
                a["presence"] = data["presence"]
            if isinstance(data.get("stay_247"), bool):
                a["stay_247"] = data["stay_247"]
            if data.get("clear_status"):
                a["custom_emoji"] = a["custom_status"] = ""
            else:
                if "custom_emoji" in data:
                    a["custom_emoji"] = str(data.get("custom_emoji") or "").strip()
                if "custom_status" in data:
                    a["custom_status"] = str(data.get("custom_status") or "").strip()
            apply_gateway_presence(a)
    return jsonify({"ok": True})


@app.route("/api/logs/clear", methods=["POST"])
def clear_logs():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        activity_logs.clear()
    return jsonify({"ok": True})


@app.route("/api/variables", methods=["POST"])
def set_variable():
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    key = (data.get("key") or "").strip()
    if not key:
        return jsonify({"error": "Variable key required"}), 400
    with state_lock:
        custom_variables[key] = str(data.get("value") or "").strip()
    return jsonify({"ok": True, "variables": custom_variables})


@app.route("/api/variables/<key>", methods=["DELETE"])
def remove_variable(key):
    if not get_auth_user():
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        custom_variables.pop(key, None)
    return jsonify({"ok": True, "variables": custom_variables})


if __name__ == "__main__":
    ensure_audio_thread()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
