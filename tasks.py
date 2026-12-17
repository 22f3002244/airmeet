import logging
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from celery import Celery

log = logging.getLogger("huddle.tasks")

BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", BROKER_URL)

celery_app = Celery("huddle", broker=BROKER_URL, backend=RESULT_BACKEND)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=False,
)

# Fallback fixed offsets when OS/tzdata lacks IANA database (e.g. minimal Windows)
FALLBACK_ZONES = {
    "Asia/Kolkata": ("IST", timedelta(hours=5, minutes=30)),
    "UTC": ("UTC", timedelta(0)),
    "America/New_York": ("EST", timedelta(hours=-5)),
    "America/Chicago": ("CST", timedelta(hours=-6)),
    "America/Los_Angeles": ("PST", timedelta(hours=-8)),
    "Europe/London": ("GMT", timedelta(0)),
    "Europe/Paris": ("CET", timedelta(hours=1)),
    "Asia/Dubai": ("GST", timedelta(hours=4)),
    "Asia/Singapore": ("SGT", timedelta(hours=8)),
    "Asia/Tokyo": ("JST", timedelta(hours=9)),
    "Australia/Sydney": ("AEST", timedelta(hours=10)),
}


def resolve_tz(tz_name):
    name = (tz_name or "Asia/Kolkata").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        abbr, offset = FALLBACK_ZONES.get(name, ("UTC", timedelta(0)))
        return timezone(offset, abbr)


def format_12h(ts, tz_name="Asia/Kolkata"):
    tz = resolve_tz(tz_name)
    dt = datetime.fromtimestamp(ts, tz=tz)
    return dt.strftime("%b %d, %Y, %I:%M %p %Z")


def build_ics(code, join_url, scheduled_at):
    stamp = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    start = scheduled_at or datetime.now(timezone.utc).timestamp()
    return "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Huddle Meet//EN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{code}@huddle",
        f"DTSTAMP:{stamp(datetime.now(timezone.utc).timestamp())}",
        f"DTSTART:{stamp(start)}",
        f"DTEND:{stamp(start + 3600)}",
        "SUMMARY:Huddle Meet",
        f"URL:{join_url}",
        f"DESCRIPTION:Join Huddle Meet: {join_url}",
        "END:VEVENT",
        "END:VCALENDAR",
    ])


def send_smtp_email(to_addr, subject, body, ics_content=None):
    required = ("SMTP_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD")
    if any(not os.environ.get(k) for k in required):
        log.info("SMTP not configured; skipping email to %s (%s)", to_addr, subject)
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = to_addr
    msg.set_content(body)
    if ics_content:
        msg.add_attachment(ics_content.encode("utf-8"), maintype="text", subtype="calendar", filename="huddle-meeting.ics")
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587)), timeout=10) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)
    return True


@celery_app.task(name="huddle.send_invite_emails", bind=True, max_retries=3, default_retry_delay=30)
def send_invite_emails(self, code, join_url, passcode, scheduled_at, tz_name, attendees):
    if not attendees:
        return 0
    when_line = ""
    if scheduled_at:
        local_str = format_12h(scheduled_at, tz_name)
        utc_str = format_12h(scheduled_at, "UTC")
        when_line = f"When: {local_str} ({utc_str})\n"
    pass_line = f"Passcode: {passcode}\n" if passcode else ""
    body = (
        f"You're invited to a Huddle Meet.\n\n"
        f"{when_line}"
        f"Meeting code: {code}\n"
        f"Join link: {join_url}\n"
        f"{pass_line}"
    )
    ics = build_ics(code, join_url, scheduled_at) if scheduled_at else None
    sent = 0
    for addr in attendees:
        try:
            if send_smtp_email(addr, f"Huddle Meet invitation ({code})", body, ics_content=ics):
                sent += 1
        except (OSError, smtplib.SMTPException) as exc:
            log.warning("Failed invite email to %s: %s", addr, exc)
            raise self.retry(exc=exc)
    return sent


@celery_app.task(name="huddle.send_reminder_emails", bind=True, max_retries=3, default_retry_delay=30)
def send_reminder_emails(self, code, join_url, passcode, scheduled_at, tz_name, attendees):
    if not attendees or not scheduled_at:
        return 0
    local_str = format_12h(scheduled_at, tz_name)
    utc_str = format_12h(scheduled_at, "UTC")
    pass_line = f"Passcode: {passcode}\n" if passcode else ""
    body = (
        f"Reminder: Your Huddle Meet starts in 15 minutes.\n\n"
        f"When: {local_str} ({utc_str})\n"
        f"Meeting code: {code}\n"
        f"Join link: {join_url}\n"
        f"{pass_line}"
    )
    sent = 0
    for addr in attendees:
        try:
            if send_smtp_email(addr, f"Reminder: Huddle Meet starts soon ({code})", body):
                sent += 1
        except (OSError, smtplib.SMTPException) as exc:
            log.warning("Failed reminder email to %s: %s", addr, exc)
            raise self.retry(exc=exc)
    return sent


def enqueue_meeting_emails(code, join_url, passcode, scheduled_at, tz_name, attendees):
    if not attendees:
        return {"queued": False, "reason": "no_attendees"}
    try:
        send_invite_emails.delay(code, join_url, passcode, scheduled_at, tz_name, attendees)
        reminder_eta = None
        reminder_task_id = None
        if scheduled_at and scheduled_at - 900 > datetime.now(timezone.utc).timestamp():
            reminder_eta = datetime.fromtimestamp(scheduled_at - 900, tz=timezone.utc)
            async_res = send_reminder_emails.apply_async(
                args=[code, join_url, passcode, scheduled_at, tz_name, attendees],
                eta=reminder_eta,
            )
            reminder_task_id = async_res.id
        return {
            "queued": True,
            "reminder_eta": reminder_eta.isoformat() if reminder_eta else None,
            "reminder_task_id": reminder_task_id,
        }
    except Exception as exc:
        log.warning("Celery/Redis unavailable (%s); invite emails not queued", exc)
        return {"queued": False, "reason": str(exc)}


def write_meeting_log_file(log_dir, entry):
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, f"{entry['room']}.jsonl")
    import json
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return path


@celery_app.task(name="huddle.upload_meeting_log", bind=True, max_retries=3, default_retry_delay=10)
def upload_meeting_log(self, log_dir, entry):
    try:
        return write_meeting_log_file(log_dir, entry)
    except OSError as exc:
        log.warning("Failed to write meeting log for %s: %s", entry.get("room"), exc)
        raise self.retry(exc=exc)


def enqueue_meeting_log(log_dir, entry):
    try:
        upload_meeting_log.delay(log_dir, entry)
        return {"queued": True}
    except Exception as exc:
        log.debug("Celery unavailable for meeting log (%s); writing locally", exc)
        try:
            write_meeting_log_file(log_dir, entry)
        except OSError as write_exc:
            log.warning("Local meeting log write failed: %s", write_exc)
        return {"queued": False}
