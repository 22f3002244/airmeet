import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime
from email.message import EmailMessage

import jwt

from flask import Flask, Response, abort, redirect, render_template, request, session, url_for
from flask_socketio import SocketIO, disconnect, emit, join_room
from werkzeug.middleware.proxy_fix import ProxyFix

from ai_blocker import (
    AI_DOMAINS,
    apply_local_firewall_if_enabled,
    block_room_ips,
    build_ip_block_rules,
    build_posix_script,
    build_windows_script,
    get_room_blocker_config,
    init_ai_blocker_tables,
    record_device_verification,
    room_blocker_token,
    set_room_blocker_config,
    sync_logged_ips,
)
from tasks import enqueue_meeting_emails, enqueue_meeting_log

app = Flask(__name__)
if os.environ.get("HTTPS") == "1" and len(os.environ.get("SECRET_KEY", "")) < 32:
    raise RuntimeError("Set SECRET_KEY to at least 32 characters")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1",
    MAX_CONTENT_LENGTH=16_384,
)
if os.environ.get("TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
socketio = SocketIO(app, async_mode="threading", max_http_buffer_size=100_000)

rooms, clients, hits, otps = {}, {}, defaultdict(deque), {}
live, sweeping = set(), []
livekit_retry_at, livekit_failures, livekit_unavailable = 0, 0, False
banned = defaultdict(set)
MAX_PEERS, MAX_WAITING, ROOM_TTL = int(os.environ.get("MAX_PEERS", 50)), 20, 12 * 3600
LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "ws://localhost:7880")
LIVEKIT_API = os.environ.get("LIVEKIT_API", "http://localhost:7880")
LIVEKIT_KEY = os.environ.get("LIVEKIT_KEY", "devkey")
LIVEKIT_SECRET = os.environ.get("LIVEKIT_SECRET", "secret")
if os.environ.get("HTTPS") == "1" and len(LIVEKIT_SECRET) < 32:
    raise RuntimeError("Set LIVEKIT_SECRET to at least 32 characters")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}")
CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
SIGNAL_TYPES = {"offer", "answer", "candidate", "state"}
REACTIONS = {"👍", "👏", "❤️", "😂", "🎉", "😮", "😢"}


def clean_text(value, limit):
    return CTRL_CHARS.sub("", str(value or "")).strip()[:limit]
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("Air")
db_path = os.environ.get("DATABASE", "Air.db")
db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
if db_path != ":memory:":
    db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA busy_timeout=5000")
db_lock = threading.RLock()
db.execute("CREATE TABLE IF NOT EXISTS rooms (code TEXT PRIMARY KEY, locked INTEGER, created REAL, passcode TEXT, scheduled_at REAL, timezone TEXT, attendees TEXT)")
columns = {row[1] for row in db.execute("PRAGMA table_info(rooms)").fetchall()}
if "passcode" not in columns:
    db.execute("ALTER TABLE rooms ADD COLUMN passcode TEXT")
if "scheduled_at" not in columns:
    db.execute("ALTER TABLE rooms ADD COLUMN scheduled_at REAL")
if "timezone" not in columns:
    db.execute("ALTER TABLE rooms ADD COLUMN timezone TEXT")
if "attendees" not in columns:
    db.execute("ALTER TABLE rooms ADD COLUMN attendees TEXT")
rooms.update({
    c: {
        "locked": bool(l),
        "created": t,
        "passcode": p or "",
        "scheduled_at": scheduled,
        "timezone": tz or "Asia/Kolkata",
        "attendees": json.loads(att) if att else [],
    }
    for c, l, t, p, scheduled, tz, att in db.execute("SELECT code, locked, created, passcode, scheduled_at, timezone, attendees FROM rooms")
})


db.execute("CREATE TABLE IF NOT EXISTS audit (at REAL, room TEXT, event TEXT, email TEXT)")
db.execute(
    "CREATE TABLE IF NOT EXISTS meeting_logs "
    "(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, room TEXT, event TEXT, sid TEXT, name TEXT, email TEXT, ip TEXT, user_agent TEXT)"
)
init_ai_blocker_tables(db, db_lock)
MEETING_LOG_DIR = os.environ.get(
    "MEETING_LOG_DIR",
    os.path.join(os.path.dirname(os.path.abspath(db_path)), "meeting_logs")
    if db_path != ":memory:"
    else os.path.join(os.environ.get("TMPDIR", "/tmp"), "huddle_meeting_logs"),
)


def get_client_ip():
    if os.environ.get("TRUST_PROXY") == "1":
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if forwarded:
            return clean_text(forwarded, 64)
    return clean_text(request.remote_addr or "", 64)


def log_meeting_event(code, event, sid="", name="", email="", ip=None, user_agent=None):
    if event != "admitted" and not members(code):
        return
    now = time.time()
    client_ip = clean_text(ip if ip is not None else get_client_ip(), 64)
    ua = clean_text(user_agent if user_agent is not None else request.headers.get("User-Agent", ""), 200)
    with db_lock:
        db.execute(
            "INSERT INTO meeting_logs (at, room, event, sid, name, email, ip, user_agent) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, code, event, sid, name, email, client_ip, ua),
        )
    if client_ip:
        blocker_cfg = get_room_blocker_config(db, db_lock, code)
        if blocker_cfg["enabled"]:
            sync_logged_ips(db, db_lock, code, auto_block=True)
            apply_local_firewall_if_enabled([client_ip])
    if not app.testing:
        enqueue_meeting_log(MEETING_LOG_DIR, {
            "at": now,
            "room": code,
            "event": event,
            "sid": sid,
            "name": name,
            "email": email,
            "ip": client_ip,
            "user_agent": ua,
        })


def audit(code, event, email=""):
    with db_lock:
        db.execute("DELETE FROM audit WHERE at < ?", (time.time() - 30 * 86400,))
        db.execute("INSERT INTO audit VALUES (?, ?, ?, ?)", (time.time(), code[:6], event, email))


def save(code):
    r = rooms[code]
    with db_lock:
        db.execute(
            "REPLACE INTO rooms VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                code,
                r["locked"],
                r["created"],
                r.get("passcode", ""),
                r.get("scheduled_at"),
                r.get("timezone", "Asia/Kolkata"),
                json.dumps(r.get("attendees", [])),
            ),
        )
CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval' https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/; "
    f"connect-src 'self' {LIVEKIT_URL} {LIVEKIT_URL.replace('ws', 'http', 1)} https://cdn.jsdelivr.net https://storage.googleapis.com; "
    "style-src 'self' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "media-src 'self' blob:; worker-src 'self' blob:; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def limited(key, count, seconds):
    now = time.time()
    if len(hits) > 1000:
        for k in [k for k, v in list(hits.items()) if not v or v[-1] < now - 60]:
            hits.pop(k, None)
    q = hits[key]
    while q and q[0] < now - seconds:
        q.popleft()
    if len(q) >= count:
        return True
    q.append(now)
    return False


@app.after_request
def secure_headers(response):
    response.headers.update({
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Permissions-Policy": "camera=(self), microphone=(self), display-capture=(self), geolocation=()",
        "Cache-Control": "no-store",
    })
    if request.is_secure:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.get("/")
def home():
    code = request.args.get("code", "").strip()
    if code:
        if "/r/" in code:
            code = code.rstrip("/").rsplit("/r/", 1)[-1].split("?")[0].strip()
        if not re.fullmatch(r"(?:[a-z]{3}-[a-z]{4}-[a-z]{3}|[\w-]{16})", code):
            abort(404)
        return redirect(url_for("room", code=code))
    session.setdefault("csrf", secrets.token_urlsafe(32))
    return render_template("index.html", code=None)


def generate_code():
    alphabet = "abcdefghjkmnpqrstuvwxyz"
    part = lambda n: "".join(secrets.choice(alphabet) for _ in range(n))
    for _ in range(10):
        candidate = f"{part(3)}-{part(4)}-{part(3)}"
        if candidate not in rooms:
            return candidate
    return secrets.token_urlsafe(12)


@app.post("/new")
def new():
    token = session.get("csrf", "")
    if not token or not secrets.compare_digest(token.encode(), request.form.get("csrf", "").encode()):
        abort(403)
    if limited(("new", request.remote_addr), 5, 60):
        abort(429)
    scheduled_at = None
    if request.form.get("action") == "schedule":
        try:
            scheduled_time = datetime.fromisoformat(request.form.get("scheduled_for", ""))
        except ValueError:
            abort(400)
        if scheduled_time.tzinfo is None:
            abort(400)
        scheduled_at = scheduled_time.timestamp()
        if not time.time() + 60 <= scheduled_at <= time.time() + 90 * 86400:
            abort(400)
    busy = {c["code"] for c in clients.values()}
    for old in [
        k for k, r in rooms.items()
        if k not in busy and (r.get("scheduled_at") or r["created"]) < time.time() - ROOM_TTL
    ]:
        del rooms[old]
        with db_lock:
            db.execute("DELETE FROM rooms WHERE code = ?", (old,))
    code = generate_code()
    passcode = ""
    if request.form.get("protected") == "1":
        requested = re.sub(r"[^A-Za-z0-9]", "", request.form.get("passcode", ""))[:12]
        passcode = requested or f"{secrets.randbelow(900000) + 100000}"
    tz_name = clean_text(request.form.get("timezone", "Asia/Kolkata"), 64) or "Asia/Kolkata"
    raw_attendees = request.form.get("attendees", "")
    attendees = []
    for part in re.split(r"[\s,;]+", raw_attendees):
        addr = clean_text(part, 254).lower()
        if addr and EMAIL.fullmatch(addr) and addr not in attendees:
            attendees.append(addr)
        if len(attendees) >= 50:
            break
    rooms[code] = {
        "locked": False,
        "created": time.time(),
        "passcode": passcode,
        "scheduled_at": scheduled_at,
        "timezone": tz_name,
        "attendees": attendees,
    }
    save(code)
    session["hosting"] = (session.get("hosting", []) + [code])[-10:]
    if attendees:
        join_url = url_for("room", code=code, _external=True) + (f"?passcode={passcode}" if passcode else "")
        res = enqueue_meeting_emails(code, join_url, passcode, scheduled_at, tz_name, attendees)
        if isinstance(res, dict) and res.get("reminder_task_id"):
            rooms[code]["reminder_task_id"] = res["reminder_task_id"]
    return redirect(url_for("room", code=code))


@app.post("/r/<code>/invite")
def invite_attendees(code):
    if code not in rooms or code not in session.get("hosting", []):
        abort(403)
    token = session.get("csrf", "")
    supplied = request.headers.get("X-CSRF")
    if not token or not supplied or not secrets.compare_digest(token.encode(), supplied.encode()):
        abort(403)
    if limited(("invite", request.remote_addr), 10, 60):
        abort(429)
    data = request.get_json(silent=True) or {}
    raw = str(data.get("attendees", ""))
    added = []
    meeting = rooms[code]
    for part in re.split(r"[\s,;]+", raw):
        addr = clean_text(part, 254).lower()
        if addr and EMAIL.fullmatch(addr) and addr not in meeting["attendees"]:
            meeting["attendees"].append(addr)
            added.append(addr)
        if len(meeting["attendees"]) >= 50:
            break
    if added:
        save(code)
        passcode = meeting["passcode"]
        join_url = url_for("room", code=code, _external=True) + (f"?passcode={passcode}" if passcode else "")
        enqueue_meeting_emails(code, join_url, passcode, meeting.get("scheduled_at"), meeting.get("timezone", "Asia/Kolkata"), added)
    return {"added": added, "total": len(meeting["attendees"])}


@app.get("/r/<code>/logs")
def get_meeting_logs(code):
    token = os.environ.get("METRICS_TOKEN")
    auth_ok = bool(token and secrets.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()))
    host_ok = code in session.get("hosting", [])
    if not (auth_ok or host_ok):
        abort(403)
    with db_lock:
        rows = db.execute(
            "SELECT at, event, sid, name, email, ip, user_agent FROM meeting_logs WHERE room = ? ORDER BY at ASC",
            (code,),
        ).fetchall()
    return {
        "room": code,
        "active_users": len(members(code)),
        "logs": [
            {"at": at, "event": ev, "sid": sid, "name": name, "email": email, "ip": ip, "user_agent": ua}
            for at, ev, sid, name, email, ip, ua in rows
        ],
    }


def _blocker_payload(code):
    cfg = get_room_blocker_config(db, db_lock, code)
    devices = sync_logged_ips(db, db_lock, code, auto_block=cfg["enabled"])
    return {
        "room": code,
        "enabled": cfg["enabled"],
        "require_verified": cfg["require_verified"],
        "blocked_domains_count": len(AI_DOMAINS),
        "devices": devices,
        "ip_rules": build_ip_block_rules([d["ip"] for d in devices]),
        "verify_token": room_blocker_token(app.config["SECRET_KEY"], code),
    }


def _notify_candidates_blocker(code, target_ip=None, target_sid=None):
    payload = _blocker_payload(code)
    by_ip = {d["ip"]: d for d in payload["devices"]}
    scripts = {
        "windows": f"/r/{code}/ai-blocker/script/windows",
        "macos": f"/r/{code}/ai-blocker/script/macos",
        "linux": f"/r/{code}/ai-blocker/script/linux",
    }
    for sid, c in list(clients.items()):
        if c["code"] != code or c["host"]:
            continue
        if target_sid and sid != target_sid:
            continue
        if target_ip and c.get("ip") != target_ip:
            continue
        dev = by_ip.get(c.get("ip"), {})
        status = dev.get("status", "unverified")
        verified = status == "verified"
        if payload["require_verified"] and not verified and c.get("admitted"):
            socketio.emit(
                "denied",
                "AI Blocker verification is required to stay in this interview. Run the AirBind blocker script and rejoin.",
                to=sid,
            )
            disconnect(sid, namespace="/")
            continue
        socketio.emit(
            "ai_blocker_enforce",
            {
                "enabled": payload["enabled"],
                "require_verified": payload["require_verified"],
                "verified": verified,
                "status": status,
                "ip": c.get("ip", ""),
                "blocked_domains_count": payload["blocked_domains_count"],
                "scripts": scripts,
            },
            to=sid,
        )


@app.get("/r/<code>/ai-blocker")
def get_ai_blocker(code):
    if code not in rooms:
        abort(404)
    token = os.environ.get("METRICS_TOKEN")
    auth_ok = bool(token and secrets.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()))
    host_ok = code in session.get("hosting", [])
    if not (auth_ok or host_ok):
        abort(403)
    return _blocker_payload(code)


@app.post("/r/<code>/ai-blocker")
def update_ai_blocker(code):
    if code not in rooms or code not in session.get("hosting", []):
        abort(403)
    token = session.get("csrf", "")
    supplied = request.headers.get("X-CSRF")
    if not token or not supplied or not secrets.compare_digest(token.encode(), supplied.encode()):
        abort(403)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    if "enabled" in data or "require_verified" in data:
        set_room_blocker_config(
            db,
            db_lock,
            code,
            enabled=data.get("enabled"),
            require_verified=data.get("require_verified"),
        )
    action = data.get("action")
    if action == "block_all":
        set_room_blocker_config(db, db_lock, code, enabled=True)
        block_room_ips(db, db_lock, code)
        audit(code, "ai_blocker_all", session.get("email", ""))
    elif action == "block_ip":
        target_ip = clean_text(data.get("ip", ""), 64)
        if not target_ip:
            abort(400)
        block_room_ips(db, db_lock, code, target_ip=target_ip)
        audit(code, "ai_blocker_ip", target_ip)
    payload = _blocker_payload(code)
    to_hosts(code, "ai_blocker_status", payload)
    _notify_candidates_blocker(code, target_ip=target_ip if action == "block_ip" else None)
    return payload


@app.get("/r/<code>/ai-blocker/script/<platform>")
def download_ai_blocker_script(code, platform):
    if code not in rooms:
        abort(404)
    verify_url = url_for("verify_ai_blocker", code=code, _external=True)
    token = room_blocker_token(app.config["SECRET_KEY"], code)
    plat = platform.lower()
    if plat == "windows":
        content = build_windows_script(verify_url=verify_url, token=token, room_code=code)
        return Response(
            content,
            mimetype="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="airbind-block-{code}.ps1"'},
        )
    if plat in ("linux", "macos"):
        content = build_posix_script(os_kind=plat, verify_url=verify_url, token=token, room_code=code)
        return Response(
            content,
            mimetype="text/x-shellscript; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="airbind-block-{code}.sh"'},
        )
    abort(404)


@app.post("/r/<code>/ai-blocker/verify")
def verify_ai_blocker(code):
    if code not in rooms:
        abort(404)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    expected = room_blocker_token(app.config["SECRET_KEY"], code)
    supplied_token = str(data.get("token", ""))
    if not supplied_token or not secrets.compare_digest(expected.encode(), supplied_token.encode()):
        abort(403)
    client_ip = clean_text(data.get("ip") or get_client_ip(), 64)
    os_name = clean_text(data.get("os_name", ""), 32)
    hostname = clean_text(data.get("hostname", ""), 64)
    method = clean_text(data.get("method", "airbind-device"), 48) or "airbind-device"
    count = data.get("blocked_domains_count")
    try:
        count_int = int(count) if count is not None else len(AI_DOMAINS)
    except (TypeError, ValueError):
        count_int = len(AI_DOMAINS)
    record_device_verification(
        db,
        db_lock,
        code,
        client_ip,
        os_name=os_name,
        hostname=hostname,
        method=method,
        blocked_domains_count=count_int,
    )
    audit(code, "ai_blocker_verified", client_ip)
    payload = _blocker_payload(code)
    to_hosts(code, "ai_blocker_status", payload)
    _notify_candidates_blocker(code, target_ip=client_ip)
    return {"verified": True, "ip": client_ip, "status": "verified"}


@app.get("/r/<code>")
def room(code):
    if code not in rooms:
        abort(404)
    session.setdefault("csrf", secrets.token_urlsafe(32))
    host = code in session.get("hosting", [])
    meeting = rooms[code]
    linked_passcode = str(request.args.get("passcode", "")).strip()
    passcode = meeting["passcode"] if host else linked_passcode
    return render_template(
        "index.html",
        code=code,
        verify=bool(os.environ.get("SMTP_HOST")),
        passcode=passcode,
        protected=bool(meeting["passcode"]),
        scheduled_at=meeting.get("scheduled_at"),
        timezone=meeting.get("timezone", "Asia/Kolkata"),
        attendees=meeting.get("attendees", []) if host else [],
    )


def posted():
    token = session.get("csrf", "")
    supplied = request.headers.get("X-CSRF")
    if not token or not supplied or not secrets.compare_digest(token.encode(), supplied.encode()):
        abort(403)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        abort(400)
    address = str(data.get("email", "")).strip().lower()
    if len(address) > 254 or not EMAIL.fullmatch(address):
        abort(400)
    return address, str(data.get("otp", ""))


def send_mail(address, otp):
    required = ("SMTP_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD")
    if any(not os.environ.get(key) for key in required):
        raise smtplib.SMTPException("SMTP is not configured")
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = "Your Air code", os.environ["SMTP_FROM"], address
    message.set_content(f"Your code is {otp}. It expires in 10 minutes.")
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587)), timeout=10) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(message)


@app.post("/code")
def send_code():
    address, _ = posted()
    if session.get("email") == address:
        return {"verified": True}
    if limited(("otp-ip", request.remote_addr), 5, 60) or limited(("otp", address), 3, 600):
        abort(429)
    for key in [k for k, v in list(otps.items()) if v[1] < time.time()]:
        otps.pop(key, None)
    otp = f"{secrets.randbelow(10**6):06}"
    otps[address] = [otp, time.time() + 600, 0]
    try:
        send_mail(address, otp)
    except (OSError, smtplib.SMTPException):
        log.exception("mail failed")
        abort(503)
    return {"verified": False}


@app.post("/verify")
def verify():
    address, otp = posted()
    entry = otps.get(address)
    if not entry or entry[1] < time.time() or entry[2] >= 5:
        abort(403)
    entry[2] += 1
    if not secrets.compare_digest(entry[0].encode(), otp.encode()):
        abort(403)
    del otps[address]
    session["email"] = address
    return {"verified": True}


@app.get("/health")
def health():
    with db_lock:
        db.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/metrics")
def metrics():
    token = os.environ.get("METRICS_TOKEN")
    if not token or not secrets.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
        abort(404)
    return {"rooms": len(rooms), "connections": len(clients), "participants": sum(c["admitted"] for c in clients.values())}


def members(code, admitted=True):
    return {s: c for s, c in clients.items() if c["code"] == code and c["admitted"] == admitted}


def to_hosts(code, event, data):
    for sid, c in members(code).items():
        if c["host"]:
            socketio.emit(event, data, to=sid)


def send_state(sid):
    c = clients[sid]
    socketio.emit("state", {
        "host": c["host"],
        "locked": rooms[c["code"]]["locked"],
        "passcode": rooms[c["code"]]["passcode"] if c["host"] else "",
        "protected": bool(rooms[c["code"]]["passcode"]),
    }, to=sid)
    if c["host"]:
        for s, w in members(c["code"], False).items():
            socketio.emit("knock", {"id": s, "name": w["name"], "email": w["email"]}, to=sid)
        socketio.emit("ai_blocker_status", _blocker_payload(c["code"]), to=sid)


def livekit_token(grant, identity="server", name=""):
    now = int(time.time())
    claims = {"iss": LIVEKIT_KEY, "sub": identity, "name": name, "nbf": now - 5, "exp": now + 60, "video": grant}
    return jwt.encode(claims, LIVEKIT_SECRET, algorithm="HS256")


def livekit_call(method, room, **body):
    req = urllib.request.Request(
        f"{LIVEKIT_API}/twirp/livekit.RoomService/{method}",
        data=json.dumps({"room": room, **body}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + livekit_token({"roomAdmin": True, "room": room})},
    )
    with urllib.request.urlopen(req, timeout=5) as response:
        result = json.load(response)
        return result if isinstance(result, dict) else {}


def livekit_remove(room, identity):
    try:
        livekit_call("RemoveParticipant", room, identity=identity)
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        log.info("livekit remove failed: %s", error)


def sweep():
    global livekit_retry_at, livekit_failures, livekit_unavailable
    now = time.monotonic()
    if now < livekit_retry_at:
        return
    for code in list(live):
        try:
            found = livekit_call("ListParticipants", code).get("participants", [])
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
            livekit_failures += 1
            delay = min(60, 5 * 2 ** min(livekit_failures - 1, 4))
            livekit_retry_at = now + delay
            if not livekit_unavailable:
                log.warning("LiveKit API unavailable at %s; retrying in %s seconds: %s", LIVEKIT_API, delay, error)
            livekit_unavailable = True
            return
        allowed = set(members(code))
        for p in found:
            if isinstance(p, dict) and p.get("identity") and p["identity"] not in allowed:
                livekit_remove(code, p["identity"])
        if not found and not allowed:
            live.discard(code)
    if livekit_unavailable:
        log.info("LiveKit API connection restored")
    livekit_unavailable = False
    livekit_failures = 0
    livekit_retry_at = 0


def sweeper():
    while True:
        socketio.sleep(5)
        try:
            sweep()
        except Exception:
            log.exception("sweep failed")


def admit(sid):
    me = clients[sid]
    if len(members(me["code"])) >= MAX_PEERS:
        socketio.emit("denied", "This meeting is full.", to=sid)
        return
    me["admitted"] = True
    audit(me["code"], "admitted", me["email"])
    log_meeting_event(me["code"], "admitted", sid=sid, name=me["name"], email=me["email"], ip=me.get("ip"), user_agent=me.get("user_agent"))
    live.add(me["code"])
    if not sweeping and not app.testing:
        sweeping.append(socketio.start_background_task(sweeper))
    join_room(me["code"], sid=sid, namespace="/")
    grant = {"roomJoin": True, "room": me["code"], "canPublish": True, "canSubscribe": True, "canPublishData": False}
    hands = [s for s, c in members(me["code"]).items() if c.get("hand")]
    peers = [{"id": s, "name": c["name"], "host": c["host"]} for s, c in members(me["code"]).items() if s != sid]
    socketio.emit("peers", {"url": LIVEKIT_URL, "token": livekit_token(grant, sid, me["name"]), "hands": hands, "peers": peers}, to=sid)
    socketio.emit("peer_joined", {"id": sid, "name": me["name"], "host": me["host"]}, to=me["code"], include_self=False)
    send_state(sid)
    if not me["host"]:
        to_hosts(me["code"], "ai_blocker_status", _blocker_payload(me["code"]))
        _notify_candidates_blocker(me["code"], target_sid=sid)
    log.info("admitted room=%s sid=%s", me["code"][:6], sid)


@socketio.on("connect")
def on_connect():
    origin = request.headers.get("Origin", "")
    if origin:
        origin_host = origin.split("://", 1)[-1].split("/", 1)[0]
        if origin_host != request.host:
            return False
    if limited(("connect", request.remote_addr), 60, 60):
        return False


@socketio.on("join")
def on_join(data):
    if request.sid in clients or not isinstance(data, dict):
        return
    if limited(("join", request.remote_addr), 20, 60):
        return emit("denied", "Too many attempts. Wait a minute.")
    code = str(data.get("code", ""))
    meeting = rooms.get(code)
    if not meeting:
        return emit("denied", "This meeting does not exist.")
    host = code in session.get("hosting", [])
    if not host and (meeting["locked"] or len(members(code, False)) >= MAX_WAITING):
        return emit("denied", "This meeting is not accepting new people.")
    if not host and meeting["passcode"]:
        passcode = clean_text(data.get("passcode", ""), 12)
        if limited(("passcode", request.sid), 5, 300) or limited(("passcode-ip", request.remote_addr, code), 10, 300):
            return emit("denied", "Too many incorrect passcode attempts.")
        if not passcode or not secrets.compare_digest(passcode.encode(), meeting["passcode"].encode()):
            audit(code, "passcode_fail", str(request.remote_addr or ""))
            return emit("denied", "Incorrect meeting passcode.")
    name = clean_text(data.get("name", ""), 40) or "Guest"
    email = clean_text(data.get("email", ""), 254)
    if len(email) > 254 or not EMAIL.fullmatch(email):
        return emit("denied", "Enter a valid email address.")
    if os.environ.get("SMTP_HOST") and session.get("email") != email.lower():
        return emit("denied", "Verify your email first.")
    if not host and email.lower() in banned[code]:
        audit(code, "blocked", email)
        return emit("denied", "The host removed you from this meeting.")
    client_ip = get_client_ip()
    user_agent = clean_text(request.headers.get("User-Agent", ""), 200)
    blocker_cfg = get_room_blocker_config(db, db_lock, code)
    if not host and blocker_cfg["require_verified"]:
        devices = sync_logged_ips(db, db_lock, code, auto_block=blocker_cfg["enabled"])
        verified = any(d["ip"] == client_ip and d["status"] == "verified" for d in devices)
        if not verified:
            log_meeting_event(code, "ai_blocker_denied", sid=request.sid, name=name, email=email, ip=client_ip, user_agent=user_agent)
            to_hosts(code, "ai_blocker_status", _blocker_payload(code))
            return emit("denied", "AI Blocker verification is required before joining this interview. Run the AirBind blocker script first.")
    clients[request.sid] = {
        "code": code,
        "name": name,
        "email": email,
        "host": host,
        "admitted": False,
        "ip": client_ip,
        "user_agent": user_agent,
    }
    if host:
        admit(request.sid)
    else:
        log_meeting_event(code, "waiting", sid=request.sid, name=name, email=email, ip=clients[request.sid]["ip"], user_agent=clients[request.sid]["user_agent"])
        emit("waiting")
        to_hosts(code, "knock", {"id": request.sid, "name": name, "email": email})
        to_hosts(code, "ai_blocker_status", _blocker_payload(code))


@socketio.on("decide")
def on_decide(data):
    me = clients.get(request.sid)
    if not me or not me["host"] or not isinstance(data, dict):
        return
    sid = str(data.get("id"))
    other = clients.get(sid)
    if not other or other["code"] != me["code"] or other["host"]:
        return
    if data.get("allow") and not other["admitted"]:
        admit(sid)
    elif not data.get("allow"):
        socketio.emit("denied", "The host removed or declined you.", to=sid)
        if other["admitted"]:
            banned[me["code"]].add(other["email"].lower())
        audit(me["code"], "removed" if other["admitted"] else "declined", other["email"])
        disconnect(sid, namespace="/")


@socketio.on("lock")
def on_lock(value):
    me = clients.get(request.sid)
    if me and me["host"]:
        rooms[me["code"]]["locked"] = bool(value)
        save(me["code"])
        audit(me["code"], "locked" if value else "unlocked", me["email"])
        for sid in members(me["code"]):
            send_state(sid)


@socketio.on("promote")
def on_promote(sid):
    me, other = clients.get(request.sid), clients.get(str(sid))
    if me and other and me["host"] and other["admitted"] and me["code"] == other["code"]:
        other["host"] = True
        audit(me["code"], "promoted", other["email"])
        send_state(str(sid))


@socketio.on("schedule")
def on_schedule(start):
    me = clients.get(request.sid)
    if me and me["host"] and isinstance(start, (int, float)) and time.time() + 60 <= start <= time.time() + 90 * 86400:
        rooms[me["code"]]["scheduled_at"] = start
        save(me["code"])
        emit("scheduled", start)


@socketio.on("caption")
def on_caption(text):
    me = clients.get(request.sid)
    if me and me["admitted"] and not limited(("caption", request.sid), 30, 10):
        cleaned = clean_text(text, 300)
        if cleaned:
            emit("caption", {"name": me["name"], "text": cleaned}, to=me["code"])


@socketio.on("end")
def on_end():
    me = clients.get(request.sid)
    if not me or not me["host"]:
        return
    code = me["code"]
    rooms[code]["locked"] = True
    audit(code, "ended", me["email"])
    everyone = [s for s, c in clients.items() if c["code"] == code]
    for sid in sorted(everyone, key=lambda s: clients[s]["host"]):
        socketio.emit("denied", "The host ended the meeting.", to=sid)
        disconnect(sid, namespace="/")
    room_data = rooms.pop(code, None)
    if room_data and room_data.get("reminder_task_id"):
        try:
            from tasks import celery_app
            celery_app.control.revoke(room_data["reminder_task_id"], terminate=False)
        except Exception:
            pass
    banned.pop(code, None)
    with db_lock:
        db.execute("DELETE FROM rooms WHERE code = ?", (code,))


@socketio.on("muteall")
def on_muteall():
    me = clients.get(request.sid)
    if me and me["host"]:
        for sid, c in members(me["code"]).items():
            if not c["host"]:
                socketio.emit("mute", to=sid)


@socketio.on("hand")
def on_hand(up):
    me = clients.get(request.sid)
    if me and me["admitted"] and not limited(("chat", request.sid), 10, 10):
        me["hand"] = bool(up)
        emit("hand", {"id": request.sid, "up": me["hand"]}, to=me["code"])


@socketio.on("react")
def on_react(value):
    me = clients.get(request.sid)
    if me and me["admitted"] and value in REACTIONS and not limited(("chat", request.sid), 10, 10):
        emit("react", {"id": request.sid, "value": value}, to=me["code"])


@socketio.on("chat")
def on_chat(text):
    me = clients.get(request.sid)
    if me and me["admitted"] and not limited(("chat", request.sid), 10, 10):
        cleaned = clean_text(text, 500)
        if cleaned:
            emit("chat", {"id": request.sid, "name": me["name"], "text": cleaned, "ts": int(time.time())}, to=me["code"])


ERROR_TITLES = {
    400: "Invalid request",
    403: "Access denied",
    404: "Check your meeting code",
    429: "Slow down",
    500: "Something went wrong",
    503: "Service temporarily unavailable",
}


def render_error(status_code):
    title = ERROR_TITLES.get(status_code, "Error")
    if request.is_json or request.path in ("/code", "/verify", "/metrics") or request.path.endswith("/invite"):
        return {"error": title, "code": status_code}, status_code
    return render_template(f"errors/{status_code}.html", title=title, code=status_code), status_code


for _err_code in ERROR_TITLES:
    app.register_error_handler(_err_code, lambda _e, c=_err_code: render_error(c))


@socketio.on("lower_all")
def on_lower_all():
    me = clients.get(request.sid)
    if me and me["host"]:
        for sid, c in members(me["code"]).items():
            if c.get("hand"):
                c["hand"] = False
        emit("lower_all", to=me["code"])


@socketio.on("signal")
def on_signal(data):
    me = clients.get(request.sid)
    if not me or not me["admitted"] or not isinstance(data, dict):
        return
    if limited(("signal", request.sid), 120, 10):
        return
    sig_type = data.get("type")
    if sig_type not in SIGNAL_TYPES:
        return
    target = str(data.get("to", ""))
    other = clients.get(target)
    if not other or not other["admitted"] or other["code"] != me["code"]:
        return
    sdp = data.get("sdp")
    candidate = data.get("candidate")
    if sdp is not None and (not isinstance(sdp, dict) or len(json.dumps(sdp)) > 32_768):
        return
    if candidate is not None and (not isinstance(candidate, dict) or len(json.dumps(candidate)) > 4_096):
        return
    socketio.emit("signal", {
        "from": request.sid,
        "name": me["name"],
        "host": me["host"],
        "type": sig_type,
        "sdp": sdp,
        "candidate": candidate,
    }, to=target)


@socketio.on("disconnect")
def on_disconnect(reason=None):
    hits.pop(("chat", request.sid), None)
    hits.pop(("caption", request.sid), None)
    hits.pop(("signal", request.sid), None)
    me = clients.pop(request.sid, None)
    if me:
        if me["admitted"]:
            log_meeting_event(me["code"], "left", sid=request.sid, name=me["name"], email=me["email"], ip=me.get("ip"), user_agent=me.get("user_agent"))
            emit("left", request.sid, to=me["code"])
            threading.Thread(target=livekit_remove, args=(me["code"], request.sid), daemon=True).start()
            rest = members(me["code"])
            if rest and not any(c["host"] for c in rest.values()):
                sid = next(iter(rest))
                rest[sid]["host"] = True
                send_state(sid)
        else:
            to_hosts(me["code"], "unknock", request.sid)


if __name__ == "__main__":
    socketio.run(app, port=5000, allow_unsafe_werkzeug=True)
