# Air Meet

A self-hosted Google Meet-style video conferencing application built with Flask, Flask-SocketIO, LiveKit SFU (with automatic WebRTC P2P mesh fallback), and vanilla JavaScript.

## Features

- **Google Meet UI & Layout**: Light home page with `xxx-xxxx-xxx` meeting codes, two-column pre-join lobby, dark `#202124` in-call stage, 3-section bottom control bar, slide-over People/Chat/Details panel, and Meeting Ended screen.
- **Video & Audio**: LiveKit SFU for scalable rooms, with automatic peer-to-peer WebRTC fallback when LiveKit is not running locally.
- **Pre-join Lobby**: Live camera preview, mic/camera toggle buttons, audio-level meter, and device selectors.
- **In-Call Controls**:
  - Mute/unmute mic (`Ctrl+D`), camera on/off (`Ctrl+E`), live closed captions (`C`), raise hand (`Shift+H`), emoji reactions, screen sharing, and keyboard shortcuts (`?`).
  - Grid & Spotlight/Presentation layouts, double-click or hover button to pin any participant.
  - Background blur (MediaPipe Selfie Segmenter), noise cancellation, local meeting recording, and mid-call device/speaker switching.
- **Host & Security Controls**:
  - Waiting room admission (Admit / Decline), optional passcode protection, room locking, mute everyone, promote to co-host, remove & ban, end meeting for all, scheduled meetings with `.ics` calendar export, and optional email OTP verification (`SMTP_HOST`).

## Quick Start (Local)

```bash
pip install -r requirements.txt
python app.py
```

Open `http://localhost:5000` in your browser.

## Production (Docker + LiveKit + Caddy)

1. Copy `.env.example` to `.env` and fill in `DOMAIN`, `SECRET_KEY`, `LIVEKIT_KEY`, and `LIVEKIT_SECRET`.
2. Start the stack:
   ```bash
   docker compose up -d --build
   ```

## Running Tests

```bash
pytest -v
```

## System Architecture

```mermaid
flowchart LR
    Browser["Browser Client (HTML/CSS/JS)"] -->|HTTPS / WSS| Caddy["Caddy Reverse Proxy"]
    Caddy -->|HTTP + Socket.IO| App["Flask + Gunicorn (1w, 100 threads)"]
    Caddy -->|/rtc* WebRTC| LiveKit["LiveKit SFU"]
    App -->|WAL Mode| SQLite[("SQLite (rooms, audit)")]
    App -->|RoomService Twirp + JWT| LiveKit
    App -->|Enqueue Invites & 15m Reminders| Redis[("Redis Broker")]
    Redis --> Worker["Celery Worker"]
    Worker -->|SMTP + .ics| Mail["Email / Calendar"]
    Browser -.->|Fallback P2P WebRTC Signal| App
```

- **Signaling & Control Plane**: Single-worker multi-threaded Flask-SocketIO manages room state, waiting room admission, host/co-host authorization, rate limiting, and WebRTC P2P fallback signaling.
- **Media Plane**: LiveKit SFU handles scalable multi-party audio/video/screen-share via short-lived room-scoped JWTs, with a background sweeper pruning stale participants. If LiveKit is unavailable locally, clients fall back automatically to P2P WebRTC mesh.
- **Async Background Plane**: Celery + Redis dispatches meeting invites (with `.ics` calendar attachments and 12-hour AM/PM timezone formatting) and schedules 15-minute reminders (`eta`), revoking pending reminders if a host ends the meeting early.
- **Persistence**: SQLite in `WAL` mode (`busy_timeout=5000`) stores rooms, passcodes, scheduled times, timezones, attendees, and 30-day audit logs.
