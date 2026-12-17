import os
import re
import sys
from datetime import datetime, timedelta

os.environ["DATABASE"] = ":memory:"
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest

import app as Air


@pytest.fixture(autouse=True)
def reset():
    Air.app.testing = True
    Air.live.clear()
    Air.banned.clear()
    Air.hits.clear()
    Air.clients.clear()
    Air.livekit_retry_at = 0
    Air.livekit_failures = 0
    Air.livekit_unavailable = False
    Air.livekit_remove = lambda *args: None


def create(protected=False, passcode=""):
    http = Air.app.test_client()
    token = re.search(r'name="csrf" value="([^"]+)"', http.get("/").text)[1]
    data = {"csrf": token}
    if protected:
        data.update({"protected": "1", "passcode": passcode})
    location = http.post("/new", data=data).headers["Location"]
    return http, location.rsplit("/", 1)[1]


def join(code, http=None, email="a@example.com", passcode=""):
    client = Air.socketio.test_client(Air.app, flask_test_client=http or Air.app.test_client())
    client.emit("join", {"code": code, "name": "A", "email": email, "passcode": passcode})
    return client


def got(client):
    return {m["name"]: m["args"][0] if m["args"] else None for m in client.get_received()}


def test_csrf_required():
    assert Air.app.test_client().post("/new").status_code == 403


def test_homepage_loads_csp_allowed_controller():
    http = Air.app.test_client()
    response = http.get("/")
    assert b'<script src="/static/home.js"></script>' in response.data
    assert b"<script>" not in response.data
    assert http.get("/static/home.js").status_code == 200


@pytest.mark.parametrize("email", ["", "a", "a@b", "a b@c.com", "a@-b.com"])
def test_bad_email(email):
    http, code = create()
    assert "denied" in got(join(code, http, email))


def test_verification_rejects_malformed_requests():
    http, code = create()
    assert http.post("/code", json=[]).status_code == 403
    with http.session_transaction() as session:
        headers = {"X-CSRF": session["csrf"]}
    assert http.post("/code", json=[], headers=headers).status_code == 400
    assert http.post("/verify", json={"email": "a@example.com"}, headers={}).status_code == 403


def test_passcode_meeting_requires_matching_passcode():
    http, code = create(protected=True, passcode="ABC123")
    host = join(code, http)
    assert got(host)["state"]["passcode"] == "ABC123"
    wrong = join(code, passcode="WRONG1")
    assert "denied" in got(wrong)
    guest = join(code, passcode="ABC123")
    assert "waiting" in got(guest)


def test_scheduled_meeting_is_saved_and_shown_to_host():
    http = Air.app.test_client()
    token = re.search(r'name="csrf" value="([^"]+)"', http.get("/").text)[1]
    scheduled_for = (datetime.now().astimezone() + timedelta(days=1)).replace(second=0, microsecond=0)
    scheduled_input = scheduled_for.isoformat(timespec="seconds")
    response = http.post("/new", data={
        "csrf": token,
        "action": "schedule",
        "scheduled_for": scheduled_input,
    })
    code = response.headers["Location"].rsplit("/", 1)[1]

    meeting = Air.rooms[code]
    expected = datetime.fromisoformat(scheduled_input).timestamp()
    assert abs(meeting["scheduled_at"] - expected) < 1
    assert abs(meeting["created"] - Air.time.time()) < 2
    assert "Scheduled for" in http.get(response.headers["Location"]).text


def test_scheduled_meeting_rejects_invalid_time():
    http = Air.app.test_client()
    token = re.search(r'name="csrf" value="([^"]+)"', http.get("/").text)[1]
    response = http.post("/new", data={
        "csrf": token,
        "action": "schedule",
        "scheduled_for": "2000-01-01T10:00",
    })
    assert response.status_code == 400


def test_admission_lock_and_host_handover():
    http, code = create()
    host = join(code, http)
    host_state = got(host)["state"]
    assert host_state["host"] is True and host_state["locked"] is False
    guest = join(code)
    assert "waiting" in got(guest)
    knock = got(host)["knock"]
    guest.emit("decide", {"id": knock["id"], "allow": True})
    assert "peers" not in got(guest)
    host.emit("decide", {"id": knock["id"], "allow": True})
    assert "peers" in got(guest)
    host.emit("lock", True)
    assert "denied" in got(join(code))
    host.disconnect()
    guest_state = got(guest)["state"]
    assert guest_state["host"] is True and guest_state["locked"] is True


def test_cohost_and_schedule():
    http, code = create()
    host, guest = join(code, http), join(code)
    sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": sid, "allow": True})
    got(guest)
    guest.emit("promote", sid)
    assert "state" not in got(guest)
    host.emit("promote", sid)
    assert got(guest)["state"]["host"]
    start = Air.time.time() + 86400
    host.emit("schedule", start)
    assert Air.rooms[code]["scheduled_at"] == start


def test_email_verification(monkeypatch):
    sent = []
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setattr(Air, "send_mail", lambda address, otp: sent.append(otp))
    http, code = create()
    assert "denied" in got(join(code, http))
    with http.session_transaction() as session:
        headers = {"X-CSRF": session["csrf"]}
    http.post("/code", json={"email": "a@example.com"}, headers=headers)
    assert http.post("/verify", json={"email": "a@example.com", "otp": "x"}, headers=headers).status_code == 403
    assert http.post("/verify", json={"email": "a@example.com", "otp": sent[0]}, headers=headers).status_code == 200
    assert "state" in got(join(code, http))


def test_metrics_need_token(monkeypatch):
    http = Air.app.test_client()
    assert http.get("/health").status_code == 200
    assert http.get("/metrics").status_code == 404
    monkeypatch.setenv("METRICS_TOKEN", "t")
    assert http.get("/metrics", headers={"Authorization": "Bearer t"}).status_code == 200


def test_media_token_is_scoped_to_room():
    http, code = create()
    payload = got(join(code, http))["peers"]
    claims = Air.jwt.decode(payload["token"], Air.LIVEKIT_SECRET, algorithms=["HS256"])
    assert claims["video"]["room"] == code


def test_sweep_removes_unadmitted_identity(monkeypatch):
    http, code = create()
    host = join(code, http)
    allowed = next(iter(Air.members(code)))
    removed = []
    found = {"participants": [{"identity": allowed}, {"identity": "stale"}]}
    monkeypatch.setattr(Air, "livekit_call", lambda *args, **kwargs: found)
    monkeypatch.setattr(Air, "livekit_remove", lambda room, identity: removed.append(identity))
    Air.sweep()
    assert removed == ["stale"]


def test_sweep_backs_off_until_livekit_recovers(monkeypatch):
    http, code = create()
    join(code, http)
    clock = [100.0]
    calls = []
    monkeypatch.setattr(Air.time, "monotonic", lambda: clock[0])

    def unavailable(*args, **kwargs):
        calls.append(True)
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(Air, "livekit_call", unavailable)
    Air.sweep()
    Air.sweep()
    assert len(calls) == 1
    assert Air.livekit_unavailable
    assert Air.livekit_retry_at == 105.0

    monkeypatch.setattr(Air, "livekit_call", lambda *args, **kwargs: {"participants": []})
    clock[0] = 105.0
    Air.sweep()
    assert not Air.livekit_unavailable
    assert Air.livekit_failures == 0


def test_only_host_ends_meeting():
    http, code = create()
    host, guest = join(code, http), join(code)
    guest.emit("end")
    assert code in Air.rooms
    host.emit("end")
    assert code not in Air.rooms
    assert not host.is_connected() and not guest.is_connected()


def test_removed_guest_cannot_return():
    http, code = create()
    host, guest = join(code, http), join(code, email="b@example.com")
    sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": sid, "allow": True})
    host.emit("decide", {"id": sid, "allow": False})
    assert "denied" in got(join(code, email="B@example.com"))
    events = [e for (e,) in Air.db.execute("SELECT event FROM audit WHERE room = ?", (code[:6],))]
    assert "removed" in events and "blocked" in events


def test_meet_code_format_and_url_join():
    http, code = create()
    assert re.fullmatch(r"[a-z]{3}-[a-z]{4}-[a-z]{3}", code)
    res = http.get(f"/?code=http://localhost:5000/r/{code}")
    assert res.status_code == 302
    assert res.headers["Location"].endswith(f"/r/{code}")


def test_webrtc_signal_relay_between_admitted_peers():
    http, code = create()
    host, guest = join(code, http), join(code, email="g@example.com")
    guest_sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": guest_sid, "allow": True})
    peers_payload = got(guest)["peers"]
    host_sid = peers_payload["peers"][0]["id"]
    guest.emit("signal", {"to": host_sid, "type": "offer", "sdp": {"type": "offer", "sdp": "v=0"}})
    relayed = got(host)["signal"]
    assert relayed["from"] == guest_sid
    assert relayed["type"] == "offer"


def test_404_renders_custom_error_page():
    res = Air.app.test_client().get("/r/aaa-bbbb-ccc")
    assert res.status_code == 404
    assert b"Check your meeting code" in res.data


def test_host_can_lower_all_hands():
    http, code = create()
    host, guest = join(code, http), join(code, email="g@example.com")
    guest_sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": guest_sid, "allow": True})
    got(guest)
    guest.emit("hand", True)
    assert got(host)["hand"]["up"] is True
    guest.emit("lower_all")
    assert "lower_all" not in got(host)
    host.emit("lower_all")
    assert "lower_all" in got(guest)


def test_security_headers_present():
    res = Air.app.test_client().get("/")
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert res.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "object-src 'none'" in res.headers["Content-Security-Policy"]


def test_passcode_bruteforce_rate_limit_across_connections():
    http, code = create(protected=True, passcode="SECRET")
    for _ in range(10):
        msg = got(join(code, passcode="WRONG1"))["denied"]
        assert "Incorrect" in msg
    locked_msg = got(join(code, passcode="SECRET"))["denied"]
    assert "Too many" in locked_msg


def test_signal_rejects_invalid_type_and_control_chars_stripped():
    http, code = create()
    host, guest = join(code, http), join(code, email="g@example.com")
    guest_sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": guest_sid, "allow": True})
    host_sid = got(guest)["peers"]["peers"][0]["id"]
    guest.emit("signal", {"to": host_sid, "type": "evil_type", "sdp": {"a": 1}})
    assert "signal" not in got(host)
    guest.emit("chat", "hi\x00\x07there")
    assert got(host)["chat"]["text"] == "hithere"


def test_scheduled_meeting_stores_timezone_and_enqueues_celery_invites(monkeypatch):
    queued = []
    monkeypatch.setattr(Air, "enqueue_meeting_emails", lambda *args: queued.append(args))
    http = Air.app.test_client()
    token = re.search(r'name="csrf" value="([^"]+)"', http.get("/").text)[1]
    scheduled_for = (datetime.now().astimezone() + timedelta(days=1)).replace(second=0, microsecond=0)
    res = http.post("/new", data={
        "csrf": token,
        "action": "schedule",
        "scheduled_for": scheduled_for.isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "attendees": "alice@example.com, not-an-email, bob@example.com, alice@example.com",
    })
    code = res.headers["Location"].rsplit("/", 1)[1]
    assert Air.rooms[code]["timezone"] == "Asia/Kolkata"
    assert Air.rooms[code]["attendees"] == ["alice@example.com", "bob@example.com"]
    assert len(queued) == 1
    assert queued[0][0] == code and queued[0][4] == "Asia/Kolkata" and queued[0][5] == ["alice@example.com", "bob@example.com"]


def test_midcall_invite_attendees_endpoint(monkeypatch):
    queued = []
    monkeypatch.setattr(Air, "enqueue_meeting_emails", lambda *args: queued.append(args))
    http, code = create()
    with http.session_transaction() as sess:
        headers = {"X-CSRF": sess["csrf"]}
    res = http.post(f"/r/{code}/invite", json={"attendees": "carol@example.com"}, headers=headers)
    assert res.status_code == 200
    assert res.get_json()["added"] == ["carol@example.com"]
    assert len(queued) == 1
    assert Air.app.test_client().post(f"/r/{code}/invite", json={"attendees": "x@example.com"}).status_code == 403


def test_tasks_format_12h_ist():
    import tasks
    formatted = tasks.format_12h(1766041200, "Asia/Kolkata")
    assert ("AM" in formatted or "PM" in formatted) and "IST" in formatted


@pytest.mark.parametrize("status_code,expected", [
    (400, b"Invalid request"),
    (403, b"Access denied"),
    (404, b"Check your meeting code"),
    (429, b"Slow down"),
    (500, b"Something went wrong"),
    (503, b"Service temporarily unavailable"),
])
def test_all_error_pages_render(status_code, expected):
    with Air.app.test_request_context("/nonexistent"):
        body, code = Air.render_error(status_code)
        assert code == status_code
        assert expected in body.encode("utf-8")


def test_active_meeting_logs_device_ips_and_host_access():
    http, code = create()
    host = join(code, http)
    guest = join(code, email="guest@example.com")
    guest_sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": guest_sid, "allow": True})
    got(guest)
    guest.disconnect()

    res = http.get(f"/r/{code}/logs")
    assert res.status_code == 200
    data = res.get_json()
    assert data["room"] == code
    assert data["active_users"] == 1
    events = [entry["event"] for entry in data["logs"]]
    assert events == ["admitted", "waiting", "admitted", "left"]
    assert all(entry["ip"] == "127.0.0.1" for entry in data["logs"])
    assert Air.app.test_client().get(f"/r/{code}/logs").status_code == 403


def test_tasks_write_meeting_log_file(tmp_path):
    import tasks
    path = tasks.write_meeting_log_file(str(tmp_path), {"room": "abc-defg-hij", "event": "admitted", "ip": "10.0.0.5"})
    assert os.path.exists(path)
    with open(path, encoding="utf-8") as fh:
        line = fh.read().strip()
    assert '"ip": "10.0.0.5"' in line


def test_ai_blocker_auto_blocks_logged_candidate_ips():
    http, code = create()
    with http.session_transaction() as sess:
        headers = {"X-CSRF": sess["csrf"]}
    # Non-host cannot access or modify AI blocker
    assert Air.app.test_client().get(f"/r/{code}/ai-blocker").status_code == 403
    assert Air.app.test_client().post(f"/r/{code}/ai-blocker", json={"enabled": True}).status_code == 403

    # Host enables auto-blocking for logged IPs
    res = http.post(f"/r/{code}/ai-blocker", json={"enabled": True}, headers=headers)
    assert res.status_code == 200
    assert res.get_json()["enabled"] is True

    # Host joins, then candidate joins (logged with IP)
    host = join(code, http)
    got(host)
    guest = join(code, email="candidate@example.com")
    assert "waiting" in got(guest)

    blocker_state = http.get(f"/r/{code}/ai-blocker").get_json()
    assert blocker_state["blocked_domains_count"] >= 34
    assert len(blocker_state["devices"]) == 1
    dev = blocker_state["devices"][0]
    assert dev["ip"] == "127.0.0.1"
    assert dev["status"] == "ip_blocked"
    assert dev["method"] == "ip-log-auto-block"
    assert "127.0.0.1" in blocker_state["ip_rules"]["target_ips"]
    assert any("chatgpt.com" in r for r in blocker_state["ip_rules"]["iptables"])
    assert "0.0.0.0 chatgpt.com" in blocker_state["ip_rules"]["hosts_block"]


def test_ai_blocker_script_and_require_verified_enforcement():
    http, code = create()
    with http.session_transaction() as sess:
        headers = {"X-CSRF": sess["csrf"]}
    host = join(code, http)
    got(host)

    # Host requires verified AI block before candidate can join
    res = http.post(f"/r/{code}/ai-blocker", json={"enabled": True, "require_verified": True}, headers=headers)
    assert res.status_code == 200
    verify_token = res.get_json()["verify_token"]

    # Unverified candidate is denied
    unverified_guest = join(code, email="cheat@example.com")
    denied_msg = got(unverified_guest).get("denied", "")
    assert "AI Blocker verification is required" in denied_msg

    # Candidate downloads AirBind Windows script and verifies device
    win_script = Air.app.test_client().get(f"/r/{code}/ai-blocker/script/windows")
    assert win_script.status_code == 200
    assert "chatgpt.com" in win_script.text
    assert verify_token in win_script.text

    linux_script = Air.app.test_client().get(f"/r/{code}/ai-blocker/script/linux")
    assert linux_script.status_code == 200
    assert "claude.ai" in linux_script.text

    # Invalid token rejected
    assert Air.app.test_client().post(f"/r/{code}/ai-blocker/verify", json={"token": "bad"}).status_code == 403

    # Valid device verification succeeds and allows candidate to join
    verify_res = Air.app.test_client().post(
        f"/r/{code}/ai-blocker/verify",
        json={"token": verify_token, "os_name": "Windows", "hostname": "CANDIDATE-PC", "blocked_domains_count": 34},
    )
    assert verify_res.status_code == 200
    assert verify_res.get_json()["status"] == "verified"

    verified_guest = join(code, email="candidate@example.com")
    assert "waiting" in got(verified_guest)

    devices = http.get(f"/r/{code}/ai-blocker").get_json()["devices"]
    assert devices[0]["status"] == "verified"
    assert devices[0]["hostname"] == "CANDIDATE-PC"


def test_ai_blocker_active_meeting_enforcement_flow():
    http, code = create()
    with http.session_transaction() as sess:
        headers = {"X-CSRF": sess["csrf"]}
    host = join(code, http)
    got(host)

    # Candidate joins and is admitted; AI Blocker is enabled by default
    guest = join(code, email="live@example.com")
    guest_sid = got(host)["knock"]["id"]
    host.emit("decide", {"id": guest_sid, "allow": True})

    guest_events = got(guest)
    assert "ai_blocker_enforce" in guest_events
    assert guest_events["ai_blocker_enforce"]["enabled"] is True
    assert guest_events["ai_blocker_enforce"]["verified"] is False
    assert guest_events["ai_blocker_enforce"]["ip"] == "127.0.0.1"

    # Host triggers block_all during active meeting -> candidate receives updated enforcement
    res = http.post(f"/r/{code}/ai-blocker", json={"action": "block_all"}, headers=headers)
    assert res.status_code == 200
    assert "ai_blocker_enforce" in got(guest)

    # Host turns on require_verified during active meeting -> unverified candidate is disconnected
    res = http.post(f"/r/{code}/ai-blocker", json={"require_verified": True}, headers=headers)
    assert res.status_code == 200
    assert not guest.is_connected()
