const $ = id => document.getElementById(id);

// Live header date & time in 12-hour AM/PM format
function updateDateTime() {
  const el = $("home-datetime");
  if (!el) return;
  const now = new Date();
  const time = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", hour12: true }).format(now);
  const date = new Intl.DateTimeFormat(undefined, { weekday: "short", month: "short", day: "numeric" }).format(now);
  el.textContent = `${time} • ${date}`;
}
updateDateTime();
setInterval(updateDateTime, 15000);

// New meeting dropdown menu
const newBtn = $("new-meeting-btn");
const menu = $("new-meeting-menu");
const createForm = $("create-meeting");
const protect = $("protected");
const passcodeCreate = $("passcode-create");
const passcodeInput = $("passcode");
const scheduleFields = $("schedule-fields");
const schedDate = $("sched-date");
const schedHour = $("sched-hour");
const schedMin = $("sched-min");
const schedAmpm = $("sched-ampm");
const tzSelect = $("timezone");
const tzPreview = $("tz-preview");
const submitStart = $("submit-start");
const submitSchedule = $("submit-schedule");

function generatePasscode() {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  const value = new Uint32Array(6);
  crypto.getRandomValues(value);
  passcodeInput.value = Array.from(value, n => chars[n % chars.length]).join("");
}

// Convert wall-clock date + 12h time in target IANA timezone to UTC Date
function zonedToUtcDate(dateStr, hour12, minute, ampm, tzName) {
  if (!dateStr) return null;
  const [y, m, d] = dateStr.split("-").map(Number);
  let h24 = Number(hour12) % 12;
  if (ampm === "PM") h24 += 12;
  const approxUtc = Date.UTC(y, m - 1, d, h24, Number(minute), 0);
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: tzName,
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
    hourCycle: "h23"
  }).formatToParts(new Date(approxUtc));
  const map = Object.fromEntries(parts.map(p => [p.type, Number(p.value)]));
  const tzAsUtc = Date.UTC(map.year, map.month - 1, map.day, map.hour, map.minute, map.second);
  const offsetMs = tzAsUtc - approxUtc;
  return new Date(approxUtc - offsetMs);
}

function updateSchedulePreview() {
  const utcDate = zonedToUtcDate(schedDate.value, schedHour.value, schedMin.value, schedAmpm.value, tzSelect.value);
  if (!utcDate || Number.isNaN(utcDate.getTime())) {
    tzPreview.textContent = "";
    return;
  }
  $("scheduled-for-utc").value = utcDate.toISOString();
  const fmtOpts = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", hour12: true, timeZoneName: "short" };
  const inChosen = new Intl.DateTimeFormat(undefined, { ...fmtOpts, timeZone: tzSelect.value }).format(utcDate);
  const inLocal = new Intl.DateTimeFormat(undefined, fmtOpts).format(utcDate);
  tzPreview.textContent = inChosen === inLocal
    ? `Meeting time: ${inChosen}`
    : `Meeting time: ${inChosen} • Your local time: ${inLocal}`;
}

function openOptions(mode) {
  menu.hidden = true;
  createForm.hidden = false;
  const isSchedule = mode === "schedule";
  scheduleFields.hidden = !isSchedule;
  schedDate.required = isSchedule;
  submitStart.hidden = isSchedule;
  submitSchedule.hidden = !isSchedule;
  $("options-title").textContent = isSchedule ? "Schedule a meeting" : "Create with passcode";
  if (isSchedule) {
    const now = new Date();
    const todayStr = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    schedDate.min = todayStr;
    if (!schedDate.value) schedDate.value = todayStr;
    updateSchedulePreview();
  }
  if (mode === "passcode") {
    protect.checked = true;
    passcodeCreate.hidden = false;
    passcodeInput.required = true;
    if (!passcodeInput.value) generatePasscode();
  }
}

[schedDate, schedHour, schedMin, schedAmpm, tzSelect].forEach(el => {
  el?.addEventListener("change", updateSchedulePreview);
});

newBtn.onclick = e => {
  e.stopPropagation();
  menu.hidden = !menu.hidden;
};
document.addEventListener("click", e => {
  if (!menu.hidden && !menu.contains(e.target) && e.target !== newBtn) menu.hidden = true;
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") menu.hidden = true;
});

$("menu-instant").onclick = () => {
  menu.hidden = true;
  protect.checked = false;
  passcodeInput.required = false;
  schedDate.required = false;
  const input = document.createElement("input");
  input.type = "hidden";
  input.name = "action";
  input.value = "start";
  createForm.append(input);
  createForm.submit();
};
$("menu-passcode").onclick = () => openOptions("passcode");
$("menu-schedule").onclick = () => openOptions("schedule");
$("close-options").onclick = () => { createForm.hidden = true; };

protect.onchange = () => {
  passcodeCreate.hidden = !protect.checked;
  passcodeInput.required = protect.checked;
  if (protect.checked && !passcodeInput.value) generatePasscode();
};
$("generate-passcode").onclick = generatePasscode;

createForm.addEventListener("submit", event => {
  if (event.submitter && event.submitter.value === "schedule") {
    updateSchedulePreview();
  }
});

// Join by code or full link
const codeInput = $("meeting-code");
const joinBtn = $("join-btn");
codeInput.addEventListener("input", () => {
  joinBtn.disabled = !codeInput.value.trim();
});
$("join-form").addEventListener("submit", e => {
  const raw = codeInput.value.trim();
  if (!raw) {
    e.preventDefault();
    return;
  }
  if (raw.includes("/r/")) {
    e.preventDefault();
    const after = raw.split("/r/")[1] || "";
    location.href = "/r/" + after;
  }
});

// Carousel
const slides = [
  {
    cls: "illus-link",
    title: "Get a link you can share",
    desc: 'Click New meeting to get a link you can send to people you want to meet with'
  },
  {
    cls: "illus-plan",
    title: "Plan ahead across timezones",
    desc: "Schedule in 12-hour AM/PM IST or any world timezone with automatic background email invites & reminders"
  },
  {
    cls: "illus-safe",
    title: "Your meeting is safe",
    desc: "No one can join a meeting unless invited or admitted by the host"
  }
];
let slideIdx = 0;
function renderSlide() {
  const s = slides[slideIdx];
  const graphic = $("carousel-graphic").firstElementChild;
  graphic.className = "illus " + s.cls;
  $("carousel-title").textContent = s.title;
  $("carousel-desc").textContent = s.desc;
  [...$("carousel-dots").children].forEach((dot, i) => dot.classList.toggle("active", i === slideIdx));
}
$("carousel-prev").onclick = () => { slideIdx = (slideIdx + slides.length - 1) % slides.length; renderSlide(); };
$("carousel-next").onclick = () => { slideIdx = (slideIdx + 1) % slides.length; renderSlide(); };
