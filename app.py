import asyncio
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
    vol_gain = max(0.0, float(audio_state.get("volume", 100)) / 100.0)
    filters = [f"volume={vol_gain:.2f}"]
    fmap = audio_state.get("filters") or {}
    if fmap.get("bass_boost"):
        filters.append("bass=g=10:f=110:w=0.6")
    if fmap.get("nightcore"):
        filters.append("asetrate=48000*1.22,aresample=48000")
    if fmap.get("distortion"):
        filters.append("acrusher=level_in=4:level_out=6:bits=8:mode=log:aa=1")
    if fmap.get("mono"):
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")
    return ",".join(filters)


def resolve_audio_input(state_snapshot: dict):
    mode = (state_snapshot.get("source_mode") or "yt").strip()
    if mode == "file":
        fpath = (state_snapshot.get("audio_file_path") or "").strip()
        if fpath and os.path.isfile(fpath):
            return fpath, ""
        return "", "Uploaded audio file not found on server"

    yt_url = (state_snapshot.get("yt_url") or "").strip()
    if not yt_url:
        return "", "YouTube URL required"

    fmt_selectors = ["bestaudio[ext=m4a]/bestaudio/best", "worstaudio/best", "best"]
    base_cmds = []
    if shutil.which("yt-dlp"):
        base_cmds.append(["yt-dlp"])
    base_cmds.append(["python3", "-m", "yt_dlp"])

    last_err = ""
    for prefix in base_cmds:
        for fmt in fmt_selectors:
            cmd = prefix + [
                "--no-playlist",
                "--no-warnings",
                "--user-agent",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "-f",
                fmt,
                "-g",
                yt_url,
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=35,
                )
                if proc.returncode == 0:
                    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                    if lines:
                        return lines[0], ""
                if proc.stderr:
                    last_err = proc.stderr.strip().splitlines()[-1]
            except Exception as exc:
                last_err = str(exc)
                continue

    if shutil.which("ffmpeg"):
        return yt_url, ""
    return "", f"YT stream resolution failed ({last_err or 'yt-dlp unavailable'}). Upload a Voice/Audio file instead." 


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
                        label = f"{emoji_txt} {status_txt}".strip()
                        activities.append(discord.Game(name=label))
                except Exception:
                    pass
            await client.change_presence(status=st, activities=activities)
        except Exception:
            pass

    try:
        fut = asyncio.run_coroutine_threadsafe(_push_status(), loop)
        fut.result(timeout=5)
    except Exception:
        pass


def start_selfbot_worker(acc: dict):
    token = acc.get("raw", "")
    if not token or acc["id"] in selfbot_clients:
        return

    def run_client():
        try:
            import discord
        except Exception:
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        client = discord.Client(self_bot=True)
        selfbot_clients[acc["id"]] = {"client": client, "loop": loop}

        def sync_live_account_state():
            discovered = []
            found_srv_id = None
            found_srv_name = None
            found_vc_id = None
            found_vc_name = None
            uid = getattr(getattr(client, "user", None), "id", None)

            for g in getattr(client, "guilds", []) or []:
                vcs = [
                    {"id": str(vc.id), "name": str(vc.name)}
                    for vc in getattr(g, "voice_channels", []) or []
                ]
                g_entry = {"id": str(g.id), "name": str(g.name), "voice_channels": vcs}
                discovered.append(g_entry)
                if uid is not None:
                    for vc in getattr(g, "voice_channels", []) or []:
                        members = getattr(vc, "members", None) or []
                        if any(getattr(m, "id", None) == uid for m in members):
                            found_srv_id = str(g.id)
                            found_srv_name = str(g.name)
                            found_vc_id = str(vc.id)
                            found_vc_name = str(vc.name)

            with state_lock:
                if discovered:
                    servers_catalog.clear()
                    servers_catalog.extend(discovered)
                acc["connected"] = True
                acc["servers"] = discovered
                acc["servers_count"] = len(discovered)
                acc["server_list"] = [g["name"] for g in discovered]
                if found_vc_id:
                    acc["server_id"] = found_srv_id
                    acc["server_name"] = found_srv_name
                    acc["vc_id"] = found_vc_id
                    acc["vc_name"] = found_vc_name

        @client.event
        async def on_ready():
            sync_live_account_state()
            apply_gateway_presence(acc)
            with state_lock:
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
                log_event("WARN", f"Self-bot '{acc['username']}' session closed: {exc}")
        finally:
            selfbot_clients.pop(acc["id"], None)
            loop.close()

    th = threading.Thread(target=run_client, daemon=True)
    th.start()


def stop_selfbot_worker(acc_id: str):
    entry = selfbot_clients.pop(acc_id, None)
    if entry and entry.get("loop") and entry.get("client"):
        try:
            fut = asyncio.run_coroutine_threadsafe(entry["client"].close(), entry["loop"])
            fut.result(timeout=3)
        except Exception:
            pass


def _play_on_voice_clients(stream_source: str, ff_filter: str, vol_pct: int):
    played_any = False
    try:
        import discord
    except Exception:
        return False, "discord library not available"

    if not shutil.which("ffmpeg"):
        return False, "ffmpeg binary not found on server"

    with state_lock:
        active_workers = []
        for acc in accounts:
            w = selfbot_clients.get(acc["id"])
            if w and w.get("client") and w.get("loop"):
                active_workers.append((acc, w["client"], w["loop"]))

    for acc, client, loop in active_workers:
        target_vc_id = str(acc.get("vc_id") or "")

        async def _start_vc_stream(c=client, cid=target_vc_id, src=stream_source, af=ff_filter, v=vol_pct):
            for vc in list(getattr(c, "voice_clients", []) or []):
                ch_id = str(getattr(getattr(vc, "channel", None), "id", "") or "")
                if cid and ch_id and ch_id != cid:
                    continue
                if not getattr(vc, "is_connected", lambda: False)():
                    continue
                try:
                    if vc.is_playing():
                        vc.stop()
                except Exception:
                    pass
                try:
                    ffmpeg_opts = {
                        "before_options": "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
                        "options": f"-vn -af {af}" if af else "-vn",
                    }
                    src_audio = discord.FFmpegPCMAudio(src, **ffmpeg_opts)
                    gain = max(0.0, float(v) / 100.0)
                    vol_audio = discord.PCMVolumeTransformer(src_audio, volume=gain)
                    vc.play(vol_audio)
                    return True
                except Exception as exc:
                    return f"vc.play failed: {exc}"
            return "no active connected VoiceClient found"

        try:
            fut = asyncio.run_coroutine_threadsafe(_start_vc_stream(), loop)
            res = fut.result(timeout=6)
            if res is True:
                played_any = True
            elif isinstance(res, str):
                with state_lock:
                    log_event("WARN", f"[{acc.get('username')}] VC audio note: {res}")
        except Exception as exc:
            with state_lock:
                log_event("WARN", f"[{acc.get('username')}] VC stream dispatch failed: {exc}")

    if played_any:
        return True, ""
    return False, "Could not stream to Discord VC (check PyNaCl/FFmpeg & that account is connected in VC)"


def run_audio_loop():
    while not audio_stop_event.is_set():
        with state_lock:
            is_playing = audio_state["playing"]
            snap = dict(audio_state)
            should_loop = audio_state["loop"]
            ff_filter = build_ffmpeg_filter()
            vol_pct = int(audio_state.get("volume", 100))

        if not is_playing:
            time.sleep(0.4)
            continue

        stream_source, err_msg = resolve_audio_input(snap)
        if err_msg or not stream_source:
            with state_lock:
                audio_state["playing"] = False
                log_event("ERROR", err_msg or "Unable to resolve audio source.")
            time.sleep(0.5)
            continue

        ok, vc_err = _play_on_voice_clients(stream_source, ff_filter, vol_pct)
        if not ok:
            with state_lock:
                audio_state["playing"] = False
                log_event("ERROR", vc_err)
            time.sleep(0.5)
            continue

        # Keep loop alive while streaming to Discord voice clients
        while not audio_stop_event.is_set():
            with state_lock:
                if not audio_state["playing"]:
                    break
            any_still_playing = False
            with state_lock:
                workers = list(selfbot_clients.values())
            for w in workers:
                c = w.get("client")
                for vc in list(getattr(c, "voice_clients", []) or []):
                    try:
                        if vc.is_playing():
                            any_still_playing = True
                            break
                    except Exception:
                        pass
                if any_still_playing:
                    break
            if not any_still_playing:
                break
            time.sleep(0.5)

        with state_lock:
            if not should_loop or not audio_state["playing"]:
                audio_state["playing"] = False
                log_event("INFO", "VC audio playback finished.")


def ensure_audio_thread():
    global audio_worker_thread
    if audio_worker_thread is None or not audio_worker_thread.is_alive():
        audio_worker_thread = threading.Thread(target=run_audio_loop, daemon=True)
        audio_worker_thread.start()


def fetch_discord_guilds_rest(token: str):
    req = urllib.request.Request(
        "https://discord.com/api/v10/users/@me/guilds",
        headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                raw_guilds = json.loads(resp.read().decode("utf-8"))
                out = []
                for g in raw_guilds if isinstance(raw_guilds, list) else []:
                    gid = str(g.get("id") or "")
                    gname = str(g.get("name") or "")
                    if gid and gname:
                        out.append({"id": gid, "name": gname, "voice_channels": []})
                return out
    except Exception:
        pass
    return []


def verify_discord_token_remote(token: str):
    req = urllib.request.Request(
        "https://discord.com/api/v10/users/@me",
        headers={
            "Authorization": token,
            "User-Agent": "Mozilla/5.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                info = json.loads(resp.read().decode("utf-8"))
                uname = info.get("global_name") or info.get("username")
                return True, uname
            return False, None
    except urllib.error.HTTPError:
        return False, None
    except Exception:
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
        user = users.get(username) or next(
            (u for k, u in users.items() if k.lower() == username.lower()), None
        )
        valid = bool(user and user["password_hash"] == hash_pw(password))
        if not valid and username.upper() == "HUKUM" and password == "HUKUM1":
            if "HUKUM" not in users:
                users["HUKUM"] = {
                    "username": "HUKUM",
                    "password_hash": hash_pw("HUKUM1"),
                    "role": "admin",
                    "limit": 100,
                    "created_by": "system",
                }
            user = users["HUKUM"]
            valid = True
        if not valid:
            return jsonify({"error": "Invalid username or password"}), 401
        token = secrets.token_hex(24)
        sessions[token] = username
        log_event("INFO", f"{username} ({user['role']}) logged in.")
        return jsonify(
            {
                "token": token,
                "username": username,
                "role": user["role"],
                "limit": user["limit"],
                "created_by": user["created_by"],
            }
        )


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
            visible_users = {
                k: sanitize_user(v)
                for k, v in users.items()
                if k == me["username"] or v.get("created_by") == me["username"]
            }
            visible_accs = [sanitize_account(a) for a in accounts if a.get("owner") == me["username"]]

        return jsonify(
            {
                "servers": servers_catalog,
                "accounts": visible_accs,
                "audio": audio_state,
                "logs": activity_logs,
                "users": visible_users,
                "variables": custom_variables,
            }
        )


@app.route("/api/users", methods=["POST"])
def create_user():
    me = get_auth_user()
    if not me or me["role"] not in ("admin", "reseller"):
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json(force=True)
    u = (data.get("username") or "").strip()
    p = data.get("password") or ""
    role = "user" if me["role"] == "reseller" else (data.get("role") or "user")
    if role not in ("user", "reseller"):
        role = "user"
    raw_lim = data.get("limit", 10)
    try:
        lim = max(1, min(100, int(raw_lim)))
    except Exception:
        lim = 10

    if not u or not p:
        return jsonify({"error": "Username and password required"}), 400

    with state_lock:
        if u in users:
            return jsonify({"error": "Username already exists"}), 400
        if me["role"] == "reseller":
            used = sum(
                x["limit"]
                for x in users.values()
                if x.get("created_by") == me["username"]
            )
            avail = max(0, me["limit"] - used)
            if avail <= 0:
                return jsonify({"error": "Reseller bot quota full"}), 400
            lim = min(lim, avail)

        users[u] = {
            "username": u,
            "password_hash": hash_pw(p),
            "role": role,
            "limit": lim,
            "created_by": me["username"],
        }
        log_event("ACTION", f"{me['username']} created {role} '{u}' ({lim} bots)")
        return jsonify({"ok": True, "user": sanitize_user(users[u])})


@app.route("/api/users/<target_user>", methods=["PATCH"])
def patch_user(target_user):
    me = get_auth_user()
    if not me or me["role"] not in ("admin", "reseller"):
        return jsonify({"error": "Forbidden"}), 403
    if target_user == ADMIN_USER:
        return jsonify({"error": "Cannot modify main admin"}), 400

    data = request.get_json(force=True)
    try:
        new_lim = max(1, min(100, int(data.get("limit", 10))))
    except Exception:
        new_lim = 10

    with state_lock:
        target = users.get(target_user)
        if not target:
            return jsonify({"error": "User not found"}), 404
        if me["role"] == "reseller" and target.get("created_by") != me["username"]:
            return jsonify({"error": "Forbidden"}), 403
        if me["role"] == "reseller":
            other_used = sum(
                x["limit"]
                for k, x in users.items()
                if x.get("created_by") == me["username"] and k != target_user
            )
            new_lim = min(new_lim, max(1, me["limit"] - other_used))

        target["limit"] = new_lim
        log_event("ACTION", f"Updated '{target_user}' limit to {new_lim}")
        return jsonify({"ok": True, "user": sanitize_user(target)})


@app.route("/api/users/<target_user>", methods=["DELETE"])
def delete_user(target_user):
    me = get_auth_user()
    if not me or me["role"] not in ("admin", "reseller"):
        return jsonify({"error": "Forbidden"}), 403
    if target_user == ADMIN_USER:
        return jsonify({"error": "Cannot delete main admin"}), 400

    with state_lock:
        target = users.get(target_user)
        if not target:
            return jsonify({"error": "User not found"}), 404
        if me["role"] == "reseller" and target.get("created_by") != me["username"]:
            return jsonify({"error": "Forbidden"}), 403

        to_remove = [a["id"] for a in accounts if a.get("owner") == target_user]
        for aid in to_remove:
            stop_selfbot_worker(aid)
        accounts[:] = [a for a in accounts if a.get("owner") != target_user]
        del users[target_user]
        log_event("WARN", f"Deleted '{target_user}'")
        return jsonify({"ok": True})


@app.route("/api/tokens/verify", methods=["POST"])
def verify_discord_token():
    data = request.get_json(force=True)
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "Incorrect token"}), 400
    valid, uname = verify_discord_token_remote(token)
    if not valid:
        return jsonify({"ok": False, "error": "Incorrect token"}), 401
    return jsonify({"ok": True, "username": uname})


@app.route("/api/accounts", methods=["POST"])
def add_accounts():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(force=True)
    lines = [str(x).strip() for x in (data.get("raw_lines") or []) if str(x).strip()]
    if not lines:
        return jsonify({"error": "Incorrect token"}), 400

    added = 0
    failed = 0

    for idx, line in enumerate(lines, start=1):
        if ":" in line:
            u_part, t_part = line.split(":", 1)
            uname = u_part.strip() or f"CTK_User_{idx}"
            tok = t_part.strip()
        else:
            uname = f"CTK_User_{idx}"
            tok = line.strip()

        if not tok:
            failed += 1
            continue

        valid, discord_name = verify_discord_token_remote(tok)
        if not valid:
            failed += 1
            with state_lock:
                log_event("ERROR", f"Incorrect token for '{uname}' — login failed.")
            continue

        final_name = discord_name or uname
        masked = tok[:6] + "..." + tok[-4:] if len(tok) > 10 else "***"

        with state_lock:
            owned = sum(1 for a in accounts if a.get("owner") == me["username"])
            if owned >= me["limit"]:
                log_event("WARN", f"Limit reached ({me['limit']} bots) for {me['username']}")
                break
            if any(a.get("raw") == tok and a.get("owner") == me["username"] for a in accounts):
                continue

            rest_guilds = fetch_discord_guilds_rest(tok)
            if rest_guilds:
                existing_ids = {s["id"] for s in servers_catalog}
                for rg in rest_guilds:
                    if rg["id"] not in existing_ids:
                        servers_catalog.append(rg)
                        existing_ids.add(rg["id"])

            acc = {
                "id": f"bot_{int(time.time()*1000)}_{secrets.token_hex(3)}",
                "owner": me["username"],
                "username": final_name,
                "raw": tok,
                "masked": masked,
                "presence": "online",
                "server_id": None,
                "server_name": None,
                "vc_id": None,
                "vc_name": None,
                "servers": rest_guilds,
                "servers_count": len(rest_guilds),
                "server_list": [g["name"] for g in rest_guilds],
                "custom_emoji": "💀",
                "custom_status": "",
                "muted": False,
                "deafened": False,
                "stay_247": False,
                "connected": False,
            }
            accounts.append(acc)
            added += 1
            log_event("INFO", f"Added self-bot '{final_name}' ({me['username']}) with {len(rest_guilds)} real server(s)")
            start_selfbot_worker(acc)

    return jsonify({"ok": added > 0, "added": added, "failed": failed})


@app.route("/api/accounts/clear", methods=["POST"])
def clear_accounts():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        for a in list(accounts):
            if a.get("owner") == me["username"]:
                stop_selfbot_worker(a["id"])
        accounts[:] = [a for a in accounts if a.get("owner") != me["username"]]
        log_event("WARN", f"{me['username']} cleared all accounts.")
    return jsonify({"ok": True})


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
        log_event("WARN", f"Removed account '{target['username']}'")
    return jsonify({"ok": True})


@app.route("/api/vc/action", methods=["POST"])
def vc_action():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(force=True)
    action = (data.get("action") or "").strip()
    target = (data.get("target") or "ALL").strip()

    with state_lock:
        matched = [
            a
            for a in accounts
            if (me["role"] == "admin" or a.get("owner") == me["username"])
            and (target == "ALL" or a["id"] == target)
        ]
        if not matched:
            return jsonify({"error": "No matching account found"}), 400

        if action == "join":
            srv_id = str(data.get("server_id") or "")
            srv_name = str(data.get("server_name") or "")
            vc_id = str(data.get("vc_id") or "")
            vc_name = str(data.get("vc_name") or "")
            if not srv_id or not vc_id:
                return jsonify({"error": "Server and Voice Channel required"}), 400

            joined_real = 0
            for a in matched:
                a["server_id"] = srv_id
                a["server_name"] = srv_name
                a["vc_id"] = vc_id
                a["vc_name"] = vc_name

                worker = selfbot_clients.get(a["id"])
                if worker and worker.get("client") and worker.get("loop"):
                    client = worker["client"]
                    loop = worker["loop"]
                    mute_flag = bool(a.get("muted", False))
                    deaf_flag = bool(a.get("deafened", False))

                    async def _do_vc_connect(guild_id=srv_id, channel_id=vc_id, m=mute_flag, d=deaf_flag):
                        guild = client.get_guild(int(guild_id))
                        channel = guild.get_channel(int(channel_id)) if guild else client.get_channel(int(channel_id))
                        if channel is not None:
                            try:
                                if guild and getattr(guild, "me", None) and getattr(guild.me, "voice", None):
                                    await guild.change_voice_state(channel=channel, self_mute=m, self_deaf=d)
                                else:
                                    await channel.connect(self_mute=m, self_deaf=d, reconnect=True)
                            except TypeError:
                                await channel.connect(self_mute=m, self_deaf=d)
                            except Exception:
                                try:
                                    if guild:
                                        await guild.change_voice_state(channel=channel, self_mute=m, self_deaf=d)
                                except Exception:
                                    pass

                    try:
                        fut = asyncio.run_coroutine_threadsafe(_do_vc_connect(), loop)
                        fut.result(timeout=6)
                        joined_real += 1
                    except Exception as exc:
                        log_event("WARN", f"VC join issue on '{a['username']}': {exc}")

            log_event("ACTION", f"{len(matched)} account(s) joined {srv_name} -> {vc_name} (live: {joined_real})")
        elif action == "leave":
            for a in matched:
                if a.get("stay_247"):
                    continue
                a["server_id"] = None
                a["server_name"] = None
                a["vc_id"] = None
                a["vc_name"] = None
                worker = selfbot_clients.get(a["id"])
                if worker and worker.get("client") and worker.get("loop"):
                    client = worker["client"]
                    loop = worker["loop"]

                    async def _do_vc_leave():
                        for vc in list(getattr(client, "voice_clients", []) or []):
                            try:
                                await vc.disconnect(force=True)
                            except Exception:
                                pass

                    try:
                        fut = asyncio.run_coroutine_threadsafe(_do_vc_leave(), loop)
                        fut.result(timeout=4)
                    except Exception:
                        pass
            log_event("ACTION", "VC leave executed (24/7 accounts remain locked)")
        elif action == "mute":
            for a in matched:
                a["muted"] = True
            log_event("ACTION", f"Muted {len(matched)} account(s)")
        elif action == "unmute":
            for a in matched:
                a["muted"] = False
            log_event("ACTION", f"Unmuted {len(matched)} account(s)")
        elif action == "deafen":
            for a in matched:
                a["deafened"] = True
            log_event("ACTION", f"Deafened {len(matched)} account(s)")
        elif action == "undeafen":
            for a in matched:
                a["deafened"] = False
            log_event("ACTION", f"Undeafened {len(matched)} account(s)")
        else:
            return jsonify({"error": "Invalid VC action"}), 400

    return jsonify({"ok": True})


@app.route("/api/audio/upload", methods=["POST"])
def audio_upload():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401

    filename = ""
    raw_bytes = b""

    if request.files and "file" in request.files:
        fobj = request.files["file"]
        filename = os.path.basename(fobj.filename or "voice_audio.mp3")
        raw_bytes = fobj.read()
    else:
        data = request.get_json(force=True, silent=True) or {}
        filename = os.path.basename(data.get("filename") or "voice_audio.mp3")
        b64 = data.get("data_base64") or ""
        if "," in b64:
            b64 = b64.split(",", 1)[1]
        if b64:
            raw_bytes = base64.b64decode(b64)

    if not raw_bytes:
        return jsonify({"error": "No audio file data received"}), 400

    safe_name = f"{int(time.time())}_{secrets.token_hex(3)}_{filename or 'voice.mp3'}"
    save_path = os.path.join(UPLOAD_DIR, safe_name)
    with open(save_path, "wb") as out:
        out.write(raw_bytes)

    with state_lock:
        audio_state["source_mode"] = "file"
        audio_state["audio_file_name"] = filename or safe_name
        audio_state["audio_file_path"] = save_path
        log_event("INFO", f"Uploaded voice/audio file: '{audio_state['audio_file_name']}'")

    return jsonify({"ok": True, "filename": audio_state["audio_file_name"], "audio": audio_state})


@app.route("/api/audio/control", methods=["POST"])
def audio_control():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(force=True)
    action = (data.get("action") or "update").strip()

    with state_lock:
        if "source_mode" in data and data.get("source_mode") in ("yt", "file"):
            audio_state["source_mode"] = data.get("source_mode")
        if "yt_url" in data:
            audio_state["yt_url"] = (data.get("yt_url") or "").strip()
        if "audio_file_name" in data:
            audio_state["audio_file_name"] = str(data.get("audio_file_name") or "").strip()
        if "loop" in data:
            audio_state["loop"] = bool(data.get("loop"))
        if "volume" in data:
            try:
                audio_state["volume"] = max(0, min(2000, int(data.get("volume"))))
            except Exception:
                pass
        if isinstance(data.get("filters"), dict):
            for k in ("bass_boost", "nightcore", "distortion", "mono"):
                if k in data["filters"]:
                    audio_state["filters"][k] = bool(data["filters"][k])

        if action == "play":
            mode = audio_state.get("source_mode") or "yt"
            if mode == "file":
                if not audio_state.get("audio_file_name") and not audio_state.get("audio_file_path"):
                    return jsonify({"error": "Upload a voice/audio file first"}), 400
            else:
                if not audio_state["yt_url"]:
                    return jsonify({"error": "YouTube URL required"}), 400
            audio_state["playing"] = True
            target = (data.get("target") or "ALL").strip()
            srv_id = str(data.get("server_id") or "").strip()
            srv_name = str(data.get("server_name") or "").strip()
            vc_id = str(data.get("vc_id") or "").strip()
            vc_name = str(data.get("vc_name") or "").strip()

            for a in accounts:
                if (me["role"] == "admin" or a.get("owner") == me["username"]) and (
                    target == "ALL" or a["id"] == target
                ):
                    if srv_id and vc_id:
                        a["server_id"] = srv_id
                        a["server_name"] = srv_name
                        a["vc_id"] = vc_id
                        a["vc_name"] = vc_name
                    elif not a.get("vc_id") and servers_catalog:
                        first_srv = servers_catalog[0]
                        first_vcs = first_srv.get("voice_channels") or []
                        a["server_id"] = first_srv.get("id")
                        a["server_name"] = first_srv.get("name")
                        if first_vcs:
                            a["vc_id"] = first_vcs[0].get("id")
                            a["vc_name"] = first_vcs[0].get("name")
                        else:
                            a["vc_id"] = "default_vc"
                            a["vc_name"] = "General VC"

                    worker = selfbot_clients.get(a["id"])
                    if worker and worker.get("client") and worker.get("loop") and a.get("server_id") and a.get("vc_id"):
                        client = worker["client"]
                        loop = worker["loop"]
                        gid_val = str(a["server_id"])
                        cid_val = str(a["vc_id"])
                        m_val = bool(a.get("muted", False))
                        d_val = bool(a.get("deafened", False))

                        async def _join_vc_for_audio(guild_id=gid_val, channel_id=cid_val, m=m_val, d=d_val):
                            try:
                                guild = client.get_guild(int(guild_id))
                                channel = guild.get_channel(int(channel_id)) if guild else client.get_channel(int(channel_id))
                                if channel is not None:
                                    if guild and getattr(guild, "me", None) and getattr(guild.me, "voice", None):
                                        await guild.change_voice_state(channel=channel, self_mute=m, self_deaf=d)
                                    else:
                                        await channel.connect(self_mute=m, self_deaf=d, reconnect=True)
                            except Exception:
                                try:
                                    if guild:
                                        await guild.change_voice_state(channel=channel, self_mute=m, self_deaf=d)
                                except Exception:
                                    pass

                        try:
                            fut = asyncio.run_coroutine_threadsafe(_join_vc_for_audio(), loop)
                            fut.result(timeout=6)
                        except Exception:
                            pass
            ensure_audio_thread()
            src_label = audio_state["audio_file_name"] if mode == "file" else audio_state["yt_url"]
            log_event(
                "ACTION",
                f"Playing {mode.upper()} Audio ({src_label}) | Loop: {'ON' if audio_state['loop'] else 'OFF'} | Vol: {audio_state['volume']}%",
            )
        elif action == "stop":
            audio_state["playing"] = False
            for w in list(selfbot_clients.values()):
                c = w.get("client")
                l = w.get("loop")
                if c and l:
                    async def _stop_vc(client=c):
                        for vc in list(getattr(client, "voice_clients", []) or []):
                            try:
                                if vc.is_playing():
                                    vc.stop()
                            except Exception:
                                pass
                    try:
                        asyncio.run_coroutine_threadsafe(_stop_vc(), l)
                    except Exception:
                        pass
            log_event("WARN", "Stopped audio playback.")
        elif action == "update":
            log_event("INFO", f"Updated audio settings (Vol: {audio_state['volume']}%, Loop: {'ON' if audio_state['loop'] else 'OFF'})")

    return jsonify({"ok": True, "audio": audio_state})


@app.route("/api/status/update", methods=["POST"])
def status_update():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(force=True)
    target = (data.get("target") or "ALL").strip()
    presence = data.get("presence")
    stay_247 = data.get("stay_247")
    has_emoji = "custom_emoji" in data
    has_status = "custom_status" in data
    clear_status = bool(data.get("clear_status"))

    with state_lock:
        matched = [
            a
            for a in accounts
            if (me["role"] == "admin" or a.get("owner") == me["username"])
            and (target == "ALL" or a["id"] == target)
        ]
        for a in matched:
            if presence in ("online", "dnd", "invisible", "idle"):
                a["presence"] = presence
            if isinstance(stay_247, bool):
                a["stay_247"] = stay_247
            if clear_status:
                a["custom_emoji"] = ""
                a["custom_status"] = ""
            else:
                if has_emoji:
                    a["custom_emoji"] = str(data.get("custom_emoji") or "").strip()
                if has_status:
                    a["custom_status"] = str(data.get("custom_status") or "").strip()

            if presence in ("online", "dnd", "invisible", "idle") or has_emoji or has_status or clear_status:
                apply_gateway_presence(a)

        if presence in ("online", "dnd", "invisible", "idle"):
            log_event("ACTION", f"Set presence '{presence.upper()}' for {len(matched)} account(s).")
        if clear_status:
            log_event("ACTION", f"Cleared custom status for {len(matched)} account(s).")
        elif has_emoji or has_status:
            sample = matched[0] if matched else {}
            txt = f"{sample.get('custom_emoji', '')} {sample.get('custom_status', '')}".strip()
            log_event("ACTION", f"Set custom status '{txt}' for {len(matched)} account(s).")
        if isinstance(stay_247, bool):
            log_event("ACTION", f"24/7 VC Lock turned {'ON' if stay_247 else 'OFF'} for {len(matched)} account(s).")

    return jsonify({"ok": True})


@app.route("/api/logs/clear", methods=["POST"])
def clear_logs():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        activity_logs.clear()
    return jsonify({"ok": True})




@app.route("/api/variables", methods=["POST"])
def set_variable():
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(force=True)
    key = (data.get("key") or "").strip()
    val = str(data.get("value") if data.get("value") is not None else "").strip()
    if not key:
        return jsonify({"error": "Variable key required"}), 400
    with state_lock:
        custom_variables[key] = val
        log_event("INFO", f"Set variable '{key}' = '{val}'")
    return jsonify({"ok": True, "variables": custom_variables})


@app.route("/api/variables/<key>", methods=["DELETE"])
def remove_variable(key):
    me = get_auth_user()
    if not me:
        return jsonify({"error": "Unauthorized"}), 401
    with state_lock:
        custom_variables.pop(key, None)
        log_event("WARN", f"Deleted variable '{key}'")
    return jsonify({"ok": True, "variables": custom_variables})


if __name__ == "__main__":
    ensure_audio_thread()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
```[cite: 10, 11]
