const lobbyEl = document.getElementById("lobby");
const code = lobbyEl.dataset.code;
const $ = id => document.getElementById(id);

// Format scheduled notice in 12-hour AM/PM (both host timezone and local country time)
const scheduleNotice = $("schedule-notice");
if (scheduleNotice) {
  const date = new Date(Number(scheduleNotice.dataset.scheduledAt) * 1000);
  const hostTz = scheduleNotice.dataset.timezone || "Asia/Kolkata";
  const fmt = { dateStyle: "medium", timeStyle: "short", hour12: true };
  const localStr = new Intl.DateTimeFormat(undefined, { ...fmt, timeZoneName: "short" }).format(date);
  let hostStr = localStr;
  try {
    hostStr = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit", hour12: true, timeZone: hostTz, timeZoneName: "short" }).format(date);
  } catch {}
  scheduleNotice.querySelector("time").textContent = hostStr === localStr ? localStr : `${hostStr} (Your local time: ${localStr})`;
}

const TILE_COLORS = ["#1a73e8", "#1e8e3e", "#d93025", "#f9ab00", "#9334e6", "#00897b", "#e8710a", "#c5221f"];
function colorFor(str) {
  let h = 0;
  for (let i = 0; i < str.length; i++) h = ((h << 5) - h + str.charCodeAt(i)) | 0;
  return TILE_COLORS[Math.abs(h) % TILE_COLORS.length];
}

let room, socket, recorder, screen, blurred, blurTimer, segmenter;
let local = new MediaStream();
let localName = "You";
let isHost = false;
let useP2P = false;
let activeTab = null;
let captionTimer = null;
let recognition = null;
let captionsOn = false;
const raised = new Set();
const mutedPeers = new Set();
const peerMeta = new Map(); // id -> { name, host }
const pcs = new Map(); // id -> RTCPeerConnection (for P2P fallback)

// Restore saved name/email in lobby
try {
  if (localStorage.getItem("Air_name")) $("name").value = localStorage.getItem("Air_name");
  if (localStorage.getItem("Air_email")) $("email").value = localStorage.getItem("Air_email");
} catch { }

// Subtle Web Audio chime for join/knock
function playChime(freq1 = 523.25, freq2 = 659.25) {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    for (const [offset, freq] of [[0, freq1], [0.1, freq2]]) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.06, now + offset);
      gain.gain.exponentialRampToValueAtTime(0.001, now + offset + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + offset);
      osc.stop(now + offset + 0.26);
    }
    setTimeout(() => ctx.close().catch(() => { }), 600);
  } catch { }
}

let toastTimer;
function toast(msg) {
  const el = $("toast");
  if (!el) return;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2800);
}

function status(text) {
  $("status").textContent = text;
  $("status").hidden = !text;
}

// Live call clock (12-hour AM/PM)
function updateCallTime() {
  const el = $("call-time");
  if (el) el.textContent = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", hour12: true }).format(new Date());
}
updateCallTime();
setInterval(updateCallTime, 15000);

const track = kind => local.getTracks().find(t => t.kind === kind) || null;
const videoTrack = () => blurred ? blurred.getVideoTracks()[0] : track("video");

// Lobby avatar initial update
function updateLobbyAvatar() {
  const val = $("name").value.trim();
  $("preview-avatar").textContent = (val || "G").charAt(0).toUpperCase();
}
$("name").addEventListener("input", updateLobbyAvatar);
updateLobbyAvatar();

// Tile rendering
function tile(id, name, stream, isLocal, shared) {
  const key = (shared ? "s-" : "t-") + id;
  let fig = $(key);
  if (!fig) {
    fig = document.createElement("figure");
    fig.id = key;
    fig.className = shared ? "screen" : "person";
    fig.dataset.initial = name.trim().charAt(0).toUpperCase() || "G";
    fig.style.setProperty("--tile-color", colorFor(name));

    const video = Object.assign(document.createElement("video"), { autoplay: true, playsInline: true, muted: true });
    fig.append(video);
    if (!isLocal) fig.append(Object.assign(document.createElement("audio"), { autoplay: true }));

    // Top-right badges (pin, muted, hand)
    const badges = document.createElement("div");
    badges.className = "tile-badges";

    const handBadge = document.createElement("span");
    handBadge.className = "tile-badge hand";
    handBadge.title = "Hand raised";
    handBadge.textContent = "✋";
    handBadge.hidden = !raised.has(id);

    const muteBadge = document.createElement("span");
    muteBadge.className = "tile-badge muted";
    muteBadge.title = "Microphone is muted";
    muteBadge.innerHTML = '<svg class="ic"><use href="#i-mic-off"/></svg>';
    muteBadge.hidden = !mutedPeers.has(id);

    const pinBtn = document.createElement("button");
    pinBtn.type = "button";
    pinBtn.className = "tile-pin";
    pinBtn.title = "Pin to screen";
    pinBtn.setAttribute("aria-label", "Pin to screen");
    pinBtn.innerHTML = '<svg class="ic"><use href="#i-pin"/></svg>';
    pinBtn.onclick = e => { e.stopPropagation(); fig.classList.toggle("pinned"); };

    badges.append(handBadge, muteBadge, pinBtn);
    fig.append(badges);

    const cap = document.createElement("figcaption");
    const label = document.createElement("span");
    label.className = "tile-name";
    label.textContent = shared ? name + " (presenting)" : name;
    cap.append(label);
    fig.append(cap);

    $("grid").append(fig);
  }
  const hasActiveVideo = stream && stream.getVideoTracks().some(t => t.enabled && t.readyState !== "ended");
  fig.classList.toggle("off", !hasActiveVideo);
  const videoEl = fig.querySelector("video");
  if (videoEl.srcObject !== stream) videoEl.srcObject = stream;
  const audio = fig.querySelector("audio");
  if (audio && stream) {
    if (audio.srcObject !== stream) audio.srcObject = stream;
    audio.play().catch(() => status("Click anywhere to hear others."));
  }
  return fig;
}

document.addEventListener("click", () => {
  document.querySelectorAll("#grid audio").forEach(a => a.play().then(() => status("")).catch(() => { }));
});

function updateTileBadges(id) {
  const fig = $("t-" + id);
  if (!fig) return;
  const isHand = raised.has(id);
  const isMuted = mutedPeers.has(id);
  fig.classList.toggle("hand", isHand);
  const handBadge = fig.querySelector(".tile-badge.hand");
  const muteBadge = fig.querySelector(".tile-badge.muted");
  if (handBadge) handBadge.hidden = !isHand;
  if (muteBadge) muteBadge.hidden = !isMuted;
}

// LiveKit participant rendering
function show(p) {
  const name = p.name?.trim() || "Guest";
  peerMeta.set(p.identity, { name });
  const media = screenShare => [...p.trackPublications.values()]
    .filter(t => t.track && String(t.source).startsWith("screen_share") === screenShare)
    .map(t => t.track.mediaStreamTrack);
  tile(p.identity, name, new MediaStream(media(false)), false);

  const camera = [...p.trackPublications.values()].find(t => t.source === "camera");
  const mic = [...p.trackPublications.values()].find(t => t.source === "microphone");
  $("t-" + p.identity)?.classList.toggle("off", !camera?.track || camera.isMuted);
  if (!mic?.track || mic.isMuted) mutedPeers.add(p.identity);
  else mutedPeers.delete(p.identity);
  updateTileBadges(p.identity);

  const shared = media(true);
  if (shared.length) tile(p.identity, name, new MediaStream(shared), false, true);
  else $("s-" + p.identity)?.remove();

  addRemove(p.identity);
  roster();
}

async function send(kind, next) {
  if (!room) return;
  const publication = [...room.localParticipant.trackPublications.values()].find(p => p.track?.kind === kind && p.source !== "screen_share");
  if (publication) {
    if (next) await publication.track.replaceTrack(next, true);
    else await room.localParticipant.unpublishTrack(publication.track, false);
  } else if (next) {
    await room.localParticipant.publishTrack(next, { source: kind === "audio" ? "microphone" : "camera" });
  }
}

async function enterMedia(url, token) {
  const { Room, RoomEvent } = LivekitClient;
  const current = room = new Room({ dynacast: true, stopLocalTrackOnUnpublish: false });
  current.on(RoomEvent.ParticipantConnected, p => { playChime(); show(p); })
    .on(RoomEvent.TrackSubscribed, (t, pub, p) => show(p))
    .on(RoomEvent.TrackUnpublished, (pub, p) => show(p))
    .on(RoomEvent.TrackMuted, (pub, p) => p !== current.localParticipant && show(p))
    .on(RoomEvent.TrackUnmuted, (pub, p) => p !== current.localParticipant && show(p))
    .on(RoomEvent.TrackUnsubscribed, (t, pub, p) => current.remoteParticipants.has(p.identity) && show(p))
    .on(RoomEvent.ParticipantDisconnected, p => drop(p.identity))
    .on(RoomEvent.ActiveSpeakersChanged, speakers => {
      const ids = speakers.map(p => p.identity);
      document.querySelectorAll("#grid .person").forEach(f => f.classList.toggle("speaking", ids.includes(f.id.slice(2))));
    });
  await current.connect(url, token);
  current.remoteParticipants.forEach(show);
  await send("audio", track("audio"));
  await send("video", videoTrack());
  if (screen) await shareScreen();
}

const shareScreen = () => room?.localParticipant.publishTrack(screen.getVideoTracks()[0], { source: "screen_share" });

// ── WebRTC P2P Mesh Fallback (when LiveKit is not running locally) ──
const RTC_CFG = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };

async function createPC(remoteId, name, initiate) {
  if (pcs.has(remoteId)) return pcs.get(remoteId);
  const pc = new RTCPeerConnection(RTC_CFG);
  pcs.set(remoteId, pc);
  peerMeta.set(remoteId, { name: name || "Guest" });

  // Add local audio & video tracks
  const aTrack = track("audio");
  const vTrack = videoTrack();
  if (aTrack) pc.addTrack(aTrack, local);
  if (vTrack) pc.addTrack(vTrack, local);
  if (screen) {
    const sTrack = screen.getVideoTracks()[0];
    if (sTrack) pc.addTrack(sTrack, screen);
  }

  const remoteCamStream = new MediaStream();
  pc.ontrack = ev => {
    const incoming = ev.streams[0];
    if (incoming && screen && incoming.id === screen.id) return;
    // If multiple video tracks arrive, second video track is screen share
    if (ev.track.kind === "video" && remoteCamStream.getVideoTracks().length > 0 && !remoteCamStream.getVideoTracks().some(t => t.id === ev.track.id)) {
      const scrStream = new MediaStream([ev.track]);
      tile(remoteId, peerMeta.get(remoteId)?.name || "Guest", scrStream, false, true);
      ev.track.onended = () => $("s-" + remoteId)?.remove();
      return;
    }
    remoteCamStream.addTrack(ev.track);
    tile(remoteId, peerMeta.get(remoteId)?.name || "Guest", remoteCamStream, false);
    ev.track.onmute = () => $("t-" + remoteId)?.classList.toggle("off", !remoteCamStream.getVideoTracks().some(t => t.enabled && !t.muted));
    ev.track.onunmute = () => $("t-" + remoteId)?.classList.toggle("off", !remoteCamStream.getVideoTracks().some(t => t.enabled && !t.muted));
    addRemove(remoteId);
    roster();
  };

  pc.onicecandidate = ev => {
    if (ev.candidate && socket?.connected) {
      socket.emit("signal", { to: remoteId, type: "candidate", candidate: ev.candidate });
    }
  };

  pc.onnegotiationneeded = async () => {
    if (!initiate && pc.signalingState !== "stable") return;
    try {
      await pc.setLocalDescription(await pc.createOffer());
      socket.emit("signal", { to: remoteId, type: "offer", sdp: pc.localDescription });
    } catch { }
  };

  if (initiate) {
    try {
      await pc.setLocalDescription(await pc.createOffer());
      socket.emit("signal", { to: remoteId, type: "offer", sdp: pc.localDescription });
    } catch { }
  }
  return pc;
}

async function handleSignal({ from, name, type, sdp, candidate }) {
  if (!useP2P) return;
  let pc = pcs.get(from);
  if (!pc) pc = await createPC(from, name, false);
  if (type === "offer") {
    await pc.setRemoteDescription(new RTCSessionDescription(sdp));
    await pc.setLocalDescription(await pc.createAnswer());
    socket.emit("signal", { to: from, type: "answer", sdp: pc.localDescription });
  } else if (type === "answer") {
    await pc.setRemoteDescription(new RTCSessionDescription(sdp));
  } else if (type === "candidate" && candidate) {
    try { await pc.addIceCandidate(new RTCIceCandidate(candidate)); } catch { }
  } else if (type === "state") {
    if (sdp?.micOff) mutedPeers.add(from); else mutedPeers.delete(from);
    if (sdp?.camOff) $("t-" + from)?.classList.add("off"); else $("t-" + from)?.classList.remove("off");
    if (sdp?.stopScreen) $("s-" + from)?.remove();
    updateTileBadges(from);
  }
}

function broadcastP2PState(extra = {}) {
  if (!useP2P || !socket?.connected) return;
  const a = track("audio"), v = track("video");
  const payload = { micOff: !a || !a.enabled, camOff: !v || !v.enabled, ...extra };
  for (const id of pcs.keys()) socket.emit("signal", { to: id, type: "state", sdp: payload });
}

function p2pReplaceTrack(kind, newTrack) {
  for (const pc of pcs.values()) {
    const sender = pc.getSenders().find(s => s.track?.kind === kind);
    if (sender && newTrack) sender.replaceTrack(newTrack).catch(() => { });
  }
}

function leaveMedia() {
  room?.disconnect();
  room = null;
  for (const pc of pcs.values()) pc.close();
  pcs.clear();
  useP2P = false;
  raised.clear();
  mutedPeers.clear();
  peerMeta.clear();
  document.querySelectorAll("#grid figure:not(#t-me)").forEach(f => f.remove());
}

// ── Lobby Join ──
lobbyEl.onsubmit = async e => {
  e.preventDefault();
  const joinBtn = $("lobby-join-btn");
  joinBtn.disabled = true;
  const name = $("name").value.trim() || "Guest";
  localName = name + " (You)";
  const email = $("email").value.trim();
  try {
    localStorage.setItem("Air_name", name);
    localStorage.setItem("Air_email", email);
  } catch { }
  const passcodeInput = $("meeting-passcode");
  const passcode = passcodeInput ? passcodeInput.value : lobbyEl.dataset.passcode;
  await ready;
  $("error").textContent = "";
  try {
    if (lobbyEl.dataset.verify === "1") await verifyEmail(email);
  } catch {
    $("error").textContent = "Could not verify that email. Try again.";
    joinBtn.disabled = false;
    return;
  }

  const aTrack = track("audio");
  const vTrack = track("video");
  $("mic").disabled = !aTrack;
  $("cam").disabled = $("blur").disabled = !vTrack;
  $("mic").setAttribute("aria-pressed", !aTrack || !aTrack.enabled);
  $("cam").setAttribute("aria-pressed", !vTrack || !vTrack.enabled);
  if (!aTrack || !aTrack.enabled) mutedPeers.add("me"); else mutedPeers.delete("me");

  tile("me", localName, local, true);
  updateTileBadges("me");

  socket = io();
  socket.on("connect", () => {
    leaveMedia();
    socket.emit("join", { code, name, email, passcode });
  });
  socket.on("waiting", () => {
    $("error").textContent = "Asking to be let in… Waiting for the host.";
    joinBtn.textContent = "Waiting for host…";
  });
  socket.on("peers", async ({ url, token, hands, peers = [] }) => {
    $("lobby-shell").hidden = true;
    $("ended-screen").hidden = true;
    $("call").hidden = false;
    hands.forEach(id => raised.add(id));
    updateInvite();
    roster();
    try {
      await enterMedia(url, token);
      status("");
    } catch (err) {
      // Seamless fallback to WebRTC P2P mesh via Socket.IO
      useP2P = true;
      status("");
      toast("Connected via peer-to-peer WebRTC mode");
      for (const p of peers) {
        tile(p.id, p.name || "Guest", new MediaStream(), false);
        await createPC(p.id, p.name, socket.id < p.id);
      }
      broadcastP2PState();
      roster();
    }
  });
  socket.on("peer_joined", async ({ id, name: peerName }) => {
    playChime();
    toast(`${peerName} joined the meeting`);
    if (useP2P && id !== socket.id) {
      tile(id, peerName || "Guest", new MediaStream(), false);
      await createPC(id, peerName, socket.id < id);
      broadcastP2PState();
      roster();
    }
  });
  socket.on("signal", handleSignal);
  socket.on("state", ({ host, locked, passcode: pc, protected: prot }) => {
    isHost = host;
    if (host && pc) lobbyEl.dataset.passcode = pc;
    $("lock").hidden = $("muteall").hidden = $("end").hidden = !host;
    $("panel-host-box").hidden = !host;
    if ($("panel-ai-blocker")) $("panel-ai-blocker").hidden = !host;
    if (host) refreshAiBlocker();
    if ($("invite-email-wrap")) $("invite-email-wrap").hidden = !host;
    $("lock").setAttribute("aria-pressed", locked);
    $("panel-lock").setAttribute("aria-pressed", locked);
    const secBadge = $("security-badge");
    if (secBadge) {
      secBadge.classList.toggle("locked", locked);
      $("security-text").textContent = locked ? "Locked" : (prot ? "Passcode" : "Protected");
    }
    $("start").hidden = $("schedule").hidden = !host;
    if (!host) $("waiting").replaceChildren();
    updateInvite();
    document.querySelectorAll("#grid .person:not(#t-me)").forEach(f => addRemove(f.id.slice(2)));
  });
  socket.on("mute", () => {
    const t = track("audio");
    if (t) t.enabled = false;
    $("mic").setAttribute("aria-pressed", true);
    mutedPeers.add("me");
    updateTileBadges("me");
    broadcastP2PState();
    toast("Host muted everyone");
  });
  socket.on("hand", ({ id, up }) => setHand(id === socket.id ? "me" : id, up));
  socket.on("lower_all", () => {
    for (const id of [...raised]) setHand(id, false);
    $("hand").setAttribute("aria-pressed", "false");
    toast("Host lowered all hands");
  });
  socket.on("react", ({ id, value }) => showFloatingReaction(value));
  socket.on("caption", ({ name: speaker, text }) => showCaption(speaker, text));
  socket.on("knock", data => { playChime(587.33, 783.99); knock(data); });
  socket.on("ai_blocker_status", payload => renderAiBlocker(payload));
  socket.on("ai_blocker_enforce", data => {
    const banner = $("ai-blocker-banner");
    if (!banner) return;
    if (!data || !data.enabled || data.verified) {
      banner.hidden = true;
      if (data?.verified) toast("AI Blocker verified on your device");
      return;
    }
    banner.hidden = false;
    $("ai-blocker-banner-text").textContent = `AI Blocker active for your IP (${data.ip || "device"}). Run AirBind to block ${data.blocked_domains_count || 34} AI domains:`;
    if (data.scripts) {
      if ($("cand-script-win")) $("cand-script-win").href = data.scripts.windows;
      if ($("cand-script-mac")) $("cand-script-mac").href = data.scripts.macos;
      if ($("cand-script-linux")) $("cand-script-linux").href = data.scripts.linux;
    }
  });
  socket.on("scheduled", start => {
    const stamp = s => new Date(s * 1000).toISOString().replace(/[-:]|\.\d{3}/g, "");
    const ics = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Air//EN", "BEGIN:VEVENT", "UID:" + code,
      "DTSTAMP:" + stamp(Date.now() / 1000), "DTSTART:" + stamp(start), "DTEND:" + stamp(start + 3600),
      "SUMMARY:Air Meet", "URL:" + inviteLink(), "DESCRIPTION:" + inviteLink(), "END:VEVENT", "END:VCALENDAR"].join("\r\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([ics], { type: "text/calendar" }));
    a.download = "Air-meeting.ics";
    a.click();
  });
  socket.on("unknock", id => { $(`k-${id}`)?.remove(); updateKnockDot(); });
  socket.on("left", drop);
  socket.on("denied", reason => {
    socket.disconnect();
    leaveMedia();
    recorder?.state === "recording" && recorder.stop();
    screen?.getTracks().forEach(t => t.stop());
    stopBlur();
    stopCaptions();
    $("call").hidden = true;
    $("lobby-shell").hidden = false;
    $("error").textContent = reason;
    screen = null;
    joinBtn.disabled = false;
    joinBtn.textContent = "Join now";
  });
  socket.on("chat", m => {
    const box = document.createElement("div");
    box.className = "chat-msg";
    const meta = document.createElement("div");
    meta.className = "chat-meta";
    const timeStr = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(m.ts ? new Date(m.ts * 1000) : new Date());
    meta.innerHTML = `<strong></strong><span></span>`;
    meta.querySelector("strong").textContent = m.name;
    meta.querySelector("span").textContent = timeStr;
    const bubble = document.createElement("div");
    bubble.className = "chat-bubble";
    bubble.textContent = m.text;
    box.append(meta, bubble);
    $("log").append(box);
    box.scrollIntoView({ behavior: "smooth" });
    if (activeTab !== "chat") $("chat-dot").hidden = false;
  });
};

function drop(id) {
  raised.delete(id);
  mutedPeers.delete(id);
  peerMeta.delete(id);
  pcs.get(id)?.close();
  pcs.delete(id);
  $("t-" + id)?.remove();
  $("s-" + id)?.remove();
  roster();
}

function toggle(button, kind) {
  const t = track(kind);
  if (!t) return;
  t.enabled = !t.enabled;
  if (kind === "video") {
    $("t-me")?.classList.toggle("off", !t.enabled);
    if (blurred) {
      const blurredTrack = blurred.getVideoTracks()[0];
      if (blurredTrack) blurredTrack.enabled = t.enabled;
    }
    if (room) send("video", videoTrack());
    room?.localParticipant.getTrackPublication("camera")?.track?.[t.enabled ? "unmute" : "mute"]();
  } else if (kind === "audio") {
    if (!t.enabled) mutedPeers.add("me"); else mutedPeers.delete("me");
    updateTileBadges("me");
  }
  button.setAttribute("aria-pressed", !t.enabled);
  broadcastP2PState();
}

function publish() {
  if (room) send("video", videoTrack());
  if (useP2P) p2pReplaceTrack("video", videoTrack());
  tile("me", localName, blurred || local, true);
}

function stopShare() {
  if (!screen) return;
  const shared = screen.getVideoTracks()[0];
  room?.localParticipant.unpublishTrack(shared, false);
  if (useP2P) {
    for (const pc of pcs.values()) {
      const sender = pc.getSenders().find(s => s.track === shared);
      if (sender) pc.removeTrack(sender);
    }
    broadcastP2PState({ stopScreen: true });
  }
  shared.stop();
  screen = null;
  $("s-me")?.remove();
  $("share").setAttribute("aria-pressed", false);
}

$("mic").onclick = e => toggle(e.currentTarget, "audio");
$("cam").onclick = e => toggle(e.currentTarget, "video");
$("share").onclick = async () => {
  if (screen) return stopShare();
  try {
    screen = await navigator.mediaDevices.getDisplayMedia({ video: true });
  } catch {
    return;
  }
  const sTrack = screen.getVideoTracks()[0];
  sTrack.onended = stopShare;
  tile("me", "You", screen, true, true);
  $("share").setAttribute("aria-pressed", true);
  try {
    if (room) await shareScreen();
    else if (useP2P) {
      for (const [id, pc] of pcs.entries()) {
        pc.addTrack(sTrack, screen);
        await pc.setLocalDescription(await pc.createOffer());
        socket.emit("signal", { to: id, type: "offer", sdp: pc.localDescription });
      }
    }
  } catch {
    stopShare();
    toast("Screen sharing could not start.");
  }
};

// Lobby mic & cam pre-join toggles
$("lobby-mic").onclick = e => {
  const t = track("audio");
  if (!t) return;
  t.enabled = !t.enabled;
  e.currentTarget.setAttribute("aria-pressed", !t.enabled);
};
$("lobby-cam").onclick = e => {
  const t = track("video");
  if (!t) return;
  t.enabled = !t.enabled;
  e.currentTarget.setAttribute("aria-pressed", !t.enabled);
  $("preview-wrap").classList.toggle("cam-off", !t.enabled);
  $("preview-avatar").hidden = t.enabled;
};

// Waiting room
function updateKnockDot() {
  $("knock-dot").hidden = $("waiting").children.length === 0;
}
function knock({ id, name, email }) {
  $("k-" + id)?.remove();
  const row = document.createElement("p");
  row.id = "k-" + id;
  row.append(`${name} (${email}) wants to join `);
  for (const [label, allow] of [["Admit", true], ["Decline", false]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.onclick = () => { socket.emit("decide", { id, allow }); row.remove(); updateKnockDot(); };
    row.append(b);
  }
  $("waiting").append(row);
  updateKnockDot();
  openPanel("people");
}

function addRemove(id) {
  const fig = $("t-" + id);
  if (!fig) return;
  if (!isHost) return fig.querySelectorAll("figcaption button").forEach(b => b.remove());
  if (fig.querySelector("button.remove")) return;
  const cap = fig.querySelector("figcaption");
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = "Remove";
  b.className = "remove";
  b.onclick = () => socket.emit("decide", { id, allow: false });
  const c = document.createElement("button");
  c.type = "button";
  c.textContent = "Make co-host";
  c.className = "cohost";
  c.onclick = () => { socket.emit("promote", id); c.remove(); };
  cap.append(b, c);
}

// Background Blur
function stopBlur() {
  clearInterval(blurTimer);
  blurred?.getTracks().forEach(t => t.stop());
  blurred = null;
  $("blur").setAttribute("aria-pressed", false);
}

async function startBlur() {
  const base = "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14";
  if (!segmenter) {
    const { FilesetResolver, ImageSegmenter } = await import(base + "/vision_bundle.mjs");
    segmenter = await ImageSegmenter.createFromOptions(await FilesetResolver.forVisionTasks(base + "/wasm"), {
      baseOptions: { modelAssetPath: "https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_segmenter/float16/latest/selfie_segmenter.tflite" },
      runningMode: "VIDEO", outputConfidenceMasks: true, outputCategoryMask: false
    });
  }
  const video = Object.assign(document.createElement("video"), { muted: true, playsInline: true, srcObject: local });
  await video.play();
  const out = document.createElement("canvas"), mask = document.createElement("canvas");
  out.width = video.videoWidth || 640;
  out.height = video.videoHeight || 480;
  const ctx = out.getContext("2d"), mctx = mask.getContext("2d");
  if (!("filter" in ctx)) throw new Error("unsupported");
  const draw = () => segmenter.segmentForVideo(video, performance.now(), result => {
    const m = result.confidenceMasks[0];
    const data = m.getAsFloat32Array();
    mask.width = m.width;
    mask.height = m.height;
    const image = mctx.createImageData(m.width, m.height);
    data.forEach((v, i) => image.data[i * 4 + 3] = v * 255);
    mctx.putImageData(image, 0, 0);
    ctx.globalCompositeOperation = "copy";
    ctx.filter = "none";
    ctx.drawImage(mask, 0, 0, out.width, out.height);
    ctx.globalCompositeOperation = "source-in";
    ctx.drawImage(video, 0, 0);
    ctx.globalCompositeOperation = "destination-over";
    ctx.filter = "blur(12px)";
    ctx.drawImage(video, 0, 0);
  });
  draw();
  blurTimer = setInterval(draw, 42);
  blurred = out.captureStream(24);
}

$("blur").onclick = async e => {
  const button = e.currentTarget;
  button.disabled = true;
  if (blurred) stopBlur();
  else try {
    await startBlur();
    button.setAttribute("aria-pressed", true);
  } catch {
    stopBlur();
    toast("Background blur is not available in this browser.");
  }
  publish();
  button.disabled = false;
};

// Host controls (synced between More menu and Details panel)
const toggleLock = () => socket.emit("lock", $("lock").getAttribute("aria-pressed") !== "true");
const triggerMuteAll = () => socket.emit("muteall");
const triggerEnd = () => confirm("End the meeting for everyone?") && socket.emit("end");
$("lock").onclick = $("panel-lock").onclick = toggleLock;
$("muteall").onclick = $("panel-muteall").onclick = triggerMuteAll;
$("end").onclick = $("panel-end").onclick = triggerEnd;

// AI Blocker (AirBind) host controls
function renderAiBlocker(data) {
  if (!data || !$("panel-ai-blocker")) return;
  const toggleBtn = $("ai-blocker-toggle");
  const reqBtn = $("ai-blocker-require");
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-pressed", String(!!data.enabled));
    toggleBtn.querySelector("span").textContent = data.enabled ? "Auto-block AI on logged IPs: ON" : "Auto-block AI on logged IPs: OFF";
  }
  if (reqBtn) {
    reqBtn.setAttribute("aria-pressed", String(!!data.require_verified));
    reqBtn.querySelector("span").textContent = data.require_verified ? "Require verified AI block: ON" : "Require verified AI block: OFF";
  }
  if ($("ai-script-win")) $("ai-script-win").href = `/r/${code}/ai-blocker/script/windows`;
  if ($("ai-script-mac")) $("ai-script-mac").href = `/r/${code}/ai-blocker/script/macos`;
  if ($("ai-script-linux")) $("ai-script-linux").href = `/r/${code}/ai-blocker/script/linux`;
  const list = $("ai-blocker-devices");
  if (!list) return;
  list.replaceChildren();
  const devices = data.devices || [];
  if (!devices.length) {
    const empty = document.createElement("li");
    empty.textContent = "No candidate IPs logged yet.";
    list.append(empty);
    return;
  }
  for (const dev of devices) {
    const li = document.createElement("li");
    const info = document.createElement("span");
    const who = dev.name || dev.email || "Candidate";
    info.textContent = `${who} (${dev.ip}) `;
    const badge = document.createElement("span");
    badge.className = `ai-status-badge ${dev.status || "unverified"}`;
    badge.textContent = dev.status === "verified" ? "VERIFIED" : (dev.status === "ip_blocked" ? "IP BLOCKED" : "UNVERIFIED");
    info.append(badge);
    li.append(info);
    if (dev.status !== "verified") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "gm-btn-text-sm";
      btn.textContent = "Block IP";
      btn.onclick = () => postAiBlocker({ action: "block_ip", ip: dev.ip });
      li.append(btn);
    }
    list.append(li);
  }
}

async function refreshAiBlocker() {
  if (!code || !isHost) return;
  try {
    const r = await fetch(`/r/${code}/ai-blocker`);
    if (r.ok) renderAiBlocker(await r.json());
  } catch {}
}

async function postAiBlocker(body) {
  if (!code || !isHost) return;
  try {
    const r = await fetch(`/r/${code}/ai-blocker`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF": lobbyEl.dataset.csrf },
      body: JSON.stringify(body),
    });
    if (r.ok) {
      const data = await r.json();
      renderAiBlocker(data);
      toast("AI Blocker updated");
    }
  } catch {}
}

if ($("ai-blocker-toggle")) {
  $("ai-blocker-toggle").onclick = () => {
    const on = $("ai-blocker-toggle").getAttribute("aria-pressed") === "true";
    postAiBlocker({ enabled: !on });
  };
}
if ($("ai-blocker-require")) {
  $("ai-blocker-require").onclick = () => {
    const on = $("ai-blocker-require").getAttribute("aria-pressed") === "true";
    postAiBlocker({ require_verified: !on });
  };
}
if ($("ai-blocker-block-all")) {
  $("ai-blocker-block-all").onclick = () => postAiBlocker({ action: "block_all" });
}

// Raise hand
$("hand").onclick = e => {
  const up = e.currentTarget.getAttribute("aria-pressed") !== "true";
  e.currentTarget.setAttribute("aria-pressed", up);
  socket.emit("hand", up);
};

// Reactions popover & floating bubbles
function showFloatingReaction(emoji) {
  const layer = $("reactions-layer");
  if (!layer) return;
  const span = document.createElement("span");
  span.className = "float-react";
  span.textContent = emoji;
  span.style.left = (15 + Math.random() * 70) + "%";
  layer.append(span);
  setTimeout(() => span.remove(), 2900);
}

$("react-btn").onclick = e => {
  e.stopPropagation();
  const pop = $("react-popover");
  pop.hidden = !pop.hidden;
  $("react-btn").setAttribute("aria-expanded", !pop.hidden);
};
document.querySelectorAll(".react").forEach(b => {
  b.onclick = () => {
    socket.emit("react", b.textContent);
    $("react-popover").hidden = true;
    $("react-btn").setAttribute("aria-expanded", "false");
  };
});

// Live Captions (Web Speech API -> Socket.IO)
function showCaption(name, text) {
  const box = $("captions");
  box.innerHTML = "";
  const strong = document.createElement("strong");
  strong.textContent = name;
  box.append(strong, document.createTextNode(text));
  box.hidden = false;
  clearTimeout(captionTimer);
  captionTimer = setTimeout(() => { box.hidden = true; }, 5000);
}

function stopCaptions() {
  captionsOn = false;
  $("cc").setAttribute("aria-pressed", "false");
  try { recognition?.stop(); } catch { }
  recognition = null;
}

$("cc").onclick = () => {
  if (captionsOn) return stopCaptions();
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    toast("Live captions are not supported in this browser (try Chrome or Edge).");
    return;
  }
  captionsOn = true;
  $("cc").setAttribute("aria-pressed", "true");
  recognition = new SR();
  recognition.continuous = true;
  recognition.interimResults = true;
  recognition.onresult = ev => {
    const res = ev.results[ev.results.length - 1];
    const text = res[0]?.transcript?.trim();
    if (text) socket?.emit("caption", text);
  };
  recognition.onerror = () => { if (captionsOn) stopCaptions(); };
  recognition.onend = () => { if (captionsOn) try { recognition.start(); } catch { } };
  recognition.start();
  toast("Live captions turned on");
};

// Double click tile to pin
$("grid").ondblclick = e => e.target.closest("figure")?.classList.toggle("pinned");

// Roster in People tab
function roster() {
  const people = [...document.querySelectorAll("#grid .person")];
  $("people-badge").textContent = people.length;
  $("roster-count").textContent = people.length;
  $("lower-all-btn").hidden = !(isHost && raised.size > 0);
  $("people").replaceChildren(...people.map(f => {
    const id = f.id.slice(2);
    const name = f.querySelector(".tile-name")?.textContent || "Guest";
    const li = document.createElement("li");
    const left = document.createElement("div");
    left.className = "person-row-left";
    const dot = document.createElement("span");
    dot.className = "person-dot";
    dot.style.background = colorFor(name);
    dot.textContent = name.charAt(0).toUpperCase();
    const span = document.createElement("span");
    span.className = "person-name";
    span.textContent = name;
    left.append(dot, span);
    const right = document.createElement("span");
    right.textContent = (raised.has(id) ? "✋ " : "") + (mutedPeers.has(id) ? "🔇" : "");
    li.append(left, right);
    return li;
  }));
}

function setHand(id, up) {
  up ? raised.add(id) : raised.delete(id);
  updateTileBadges(id);
  roster();
}

// Lower all hands (host)
$("lower-all-btn").onclick = () => socket?.emit("lower_all");

// Update roster to include lower-all-btn visibility

// Local Recording
$("record").onclick = async e => {
  const btn = e.currentTarget;
  if (recorder?.state === "recording") return recorder.stop();
  let capture;
  try {
    capture = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true });
  } catch {
    return;
  }
  const chunks = [];
  recorder = new MediaRecorder(capture);
  recorder.ondataavailable = d => chunks.push(d.data);
  recorder.onstop = () => {
    capture.getTracks().forEach(t => t.stop());
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(chunks, { type: recorder.mimeType }));
    a.download = "Air-recording." + (recorder.mimeType.includes("mp4") ? "mp4" : "webm");
    a.click();
    btn.setAttribute("aria-pressed", false);
    socket.emit("chat", "stopped recording");
  };
  capture.getVideoTracks()[0].onended = () => recorder.state === "recording" && recorder.stop();
  recorder.start();
  btn.setAttribute("aria-pressed", true);
  socket.emit("chat", "started recording");
};

// Camera & Microphone Preview
async function preview() {
  const prevAudio = track("audio")?.enabled;
  const prevVideo = track("video")?.enabled;
  local.getTracks().forEach(t => t.stop());
  const pick = id => $(id).value ? { deviceId: { exact: $(id).value } } : true;
  const audio = pick("microphone"), video = pick("camera");
  local = new MediaStream();
  for (const c of [{ audio, video }, { audio }, { video }]) {
    try {
      local = await navigator.mediaDevices.getUserMedia(c);
      break;
    } catch { }
  }
  if (prevAudio === false && track("audio")) track("audio").enabled = false;
  if (prevVideo === false && track("video")) track("video").enabled = false;
  $("preview").srcObject = local;
  if (!local.getTracks().length) $("error").textContent = "No camera or microphone found. You can still join to watch and chat.";
  const devices = await navigator.mediaDevices?.enumerateDevices() || [];
  for (const [id, kind] of [["camera", "video"], ["microphone", "audio"]]) {
    const current = track(kind)?.getSettings().deviceId;
    $(id).replaceChildren(...devices.filter(d => d.kind === kind + "input").map((d, i) =>
      new Option(d.label || `${id} ${i + 1}`, d.deviceId, false, d.deviceId === current)));
  }
}
let ready = preview();

async function verifyEmail(email) {
  const post = async (url, body) => {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF": lobbyEl.dataset.csrf }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error(r.status);
    return r.json();
  };
  if ((await post("/code", { email })).verified) return;
  await post("/verify", { email, otp: prompt("Enter the 6-digit code sent to " + email) || "" });
}

$("layout").onclick = e => e.currentTarget.setAttribute("aria-pressed", $("grid").classList.toggle("spotlight"));

$("noise").onclick = async e => {
  const btn = e.currentTarget;
  const old = track("audio");
  if (!old) return;
  const on = btn.getAttribute("aria-pressed") !== "true";
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { deviceId: old.getSettings().deviceId, noiseSuppression: on, echoCancellation: true, autoGainControl: on } });
  const next = stream.getAudioTracks()[0];
  next.enabled = old.enabled;
  old.stop();
  local.removeTrack(old);
  local.addTrack(next);
  if (room) await send("audio", next);
  if (useP2P) p2pReplaceTrack("audio", next);
  btn.setAttribute("aria-pressed", on);
};

$("schedule").onclick = () => {
  const start = new Date($("start").value).getTime() / 1000;
  if (start) socket.emit("schedule", start);
};
$("camera").onchange = $("microphone").onchange = () => { ready = preview(); };

// Invite links
function inviteLink() {
  const passcode = lobbyEl.dataset.passcode;
  const query = passcode ? "?passcode=" + encodeURIComponent(passcode) : "";
  return location.origin + location.pathname + query;
}
function updateInvite() {
  const link = inviteLink();
  const passcode = lobbyEl.dataset.passcode;
  const message = "Join my Air Meet: " + link + (passcode ? "\nPasscode: " + passcode : "");
  $("link").value = link;
  $("panel-link").textContent = link;
  $("share-passcode").hidden = !passcode;
  $("share-passcode").textContent = passcode ? "Passcode: " + passcode : "";
  $("panel-passcode").hidden = !passcode;
  $("panel-passcode").textContent = passcode ? "Passcode: " + passcode : "";
  $("whatsapp").href = "https://wa.me/?text=" + encodeURIComponent(message);
  $("mail").href = "mailto:?subject=Meeting%20invite&body=" + encodeURIComponent(message);
  $("native").hidden = !navigator.share;
  $("native").onclick = () => navigator.share({ title: "Air Meet", url: link, text: passcode ? "Passcode: " + passcode : "" }).catch(() => { });
  return link;
}
updateInvite();

$("invite").onclick = () => {
  updateInvite();
  $("more").open = false;
  $("share-box").showModal();
};
$("send-invites-btn")?.addEventListener("click", async () => {
  const input = $("invite-emails-input");
  const raw = input.value.trim();
  if (!raw) return;
  const btn = $("send-invites-btn");
  btn.disabled = true;
  try {
    const res = await fetch(`/r/${code}/invite`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF": lobbyEl.dataset.csrf },
      body: JSON.stringify({ attendees: raw })
    });
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    input.value = "";
    toast(data.added.length ? `Queued invites for ${data.added.length} attendee(s)` : "No new valid emails to invite");
  } catch {
    toast("Could not send invites");
  }
  btn.disabled = false;
});
$("copy").onclick = async () => {
  await navigator.clipboard.writeText(inviteLink());
  $("copy").textContent = "Copied!";
  setTimeout(() => { $("copy").innerHTML = '<svg class="ic"><use href="#i-copy"/></svg>Copy link'; }, 2000);
};
$("panel-copy").onclick = async () => {
  await navigator.clipboard.writeText(inviteLink());
  toast("Joining info copied to clipboard");
};
$("copy-code-pill").onclick = async () => {
  await navigator.clipboard.writeText(inviteLink());
  toast("Meeting link copied");
};

// Leave & Rejoin
$("leave").onclick = () => {
  socket?.disconnect();
  leaveMedia();
  recorder?.state === "recording" && recorder.stop();
  screen?.getTracks().forEach(t => t.stop());
  stopBlur();
  stopCaptions();
  $("call").hidden = true;
  $("ended-screen").hidden = false;
};
$("rejoin-btn").onclick = () => location.reload();

// Chat submit
$("chat").onsubmit = e => {
  e.preventDefault();
  const input = e.target.querySelector("input");
  if (input.value.trim()) socket.emit("chat", input.value);
  input.value = "";
};

// Slide-over Side Panel tabs (Details / People / Chat)
function openPanel(tab) {
  const aside = $("side-panel");
  if (tab === activeTab && !aside.hidden) {
    aside.hidden = true;
    activeTab = null;
  } else {
    aside.hidden = false;
    activeTab = tab;
    const titles = { details: "Meeting details", people: "People", chat: "In-call messages" };
    $("panel-title").textContent = titles[tab];
    $("tab-details").hidden = tab !== "details";
    $("tab-people").hidden = tab !== "people";
    $("tab-chat").hidden = tab !== "chat";
    if (tab === "chat") $("chat-dot").hidden = true;
  }
  $("btn-details").setAttribute("aria-pressed", activeTab === "details");
  $("btn-people").setAttribute("aria-pressed", activeTab === "people");
  $("btn-chat").setAttribute("aria-pressed", activeTab === "chat");
}
$("btn-details").onclick = () => openPanel("details");
$("btn-people").onclick = () => openPanel("people");
$("btn-chat").onclick = () => openPanel("chat");
$("close-panel").onclick = () => openPanel(activeTab);

// Outside click & Escape to close More menu and Reactions popover
document.addEventListener("click", e => {
  const more = $("more");
  if (more && more.open && !more.contains(e.target)) more.open = false;
  const pop = $("react-popover");
  if (pop && !pop.hidden && !pop.contains(e.target) && e.target !== $("react-btn")) {
    pop.hidden = true;
    $("react-btn").setAttribute("aria-expanded", "false");
  }
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    const more = $("more");
    if (more) more.open = false;
    const pop = $("react-popover");
    if (pop) { pop.hidden = true; $("react-btn").setAttribute("aria-expanded", "false"); }
    return;
  }
  if ($("call").hidden) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") {
    e.preventDefault();
    $("mic").click();
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "e") {
    e.preventDefault();
    $("cam").click();
  } else if (!e.ctrlKey && !e.metaKey && e.key.toLowerCase() === "c") {
    $("cc").click();
  } else if (e.shiftKey && e.key.toLowerCase() === "h") {
    $("hand").click();
  } else if (e.key === "?") {
    $("shortcuts-box").showModal();
  }
});

// Fullscreen toggle
$("fullscreen").onclick = async e => {
  const btn = e.currentTarget;
  $("more").open = false;
  if (!document.fullscreenElement) {
    await document.documentElement.requestFullscreen().catch(() => { });
  } else {
    await document.exitFullscreen().catch(() => { });
  }
  btn.setAttribute("aria-pressed", !!document.fullscreenElement);
};
document.addEventListener("fullscreenchange", () => {
  $("fullscreen")?.setAttribute("aria-pressed", !!document.fullscreenElement);
});

// Mid-call Settings modal (Camera, Mic, Speakers)
let selectedSinkId = "";

async function populateCallSettings() {
  let devices = [];
  try {
    devices = await navigator.mediaDevices?.enumerateDevices() || [];
  } catch {
    devices = [];
  }
  const curAudio = track("audio")?.getSettings().deviceId;
  const curVideo = track("video")?.getSettings().deviceId;
  const mics = devices.filter(d => d.kind === "audioinput");
  const cams = devices.filter(d => d.kind === "videoinput");
  const speakers = devices.filter(d => d.kind === "audiooutput");

  const micSel = $("call-mic-select");
  const camSel = $("call-cam-select");
  const spkSel = $("call-spk-select");

  micSel.disabled = mics.length === 0;
  micSel.replaceChildren(...(mics.length
    ? mics.map((d, i) => new Option(d.label || `Microphone ${i + 1}`, d.deviceId, false, d.deviceId === curAudio))
    : [new Option("No microphone found", "")]));

  camSel.disabled = cams.length === 0;
  camSel.replaceChildren(...(cams.length
    ? cams.map((d, i) => new Option(d.label || `Camera ${i + 1}`, d.deviceId, false, d.deviceId === curVideo))
    : [new Option("No camera found", "")]));

  $("speaker-wrap").hidden = speakers.length === 0 || !("setSinkId" in HTMLMediaElement.prototype);
  spkSel.replaceChildren(...speakers.map((d, i) =>
    new Option(d.label || `Speaker ${i + 1}`, d.deviceId, false, d.deviceId === selectedSinkId)));
}

for (const dlg of document.querySelectorAll("dialog")) {
  dlg.addEventListener("click", e => {
    if (e.target === dlg) dlg.close();
  });
}

$("open-settings").onclick = async () => {
  $("more").open = false;
  await populateCallSettings();
  $("settings-box").showModal();
};
$("open-shortcuts").onclick = () => {
  $("more").open = false;
  $("shortcuts-box").showModal();
};

$("call-mic-select").onchange = async e => {
  if (!e.target.value) return;
  try {
    const old = track("audio");
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { deviceId: { exact: e.target.value } } });
    const next = stream.getAudioTracks()[0];
    if (!local) local = new MediaStream();
    if (old) { next.enabled = old.enabled; old.stop(); local.removeTrack(old); }
    local.addTrack(next);
    if (room) await send("audio", next);
    if (useP2P) p2pReplaceTrack("audio", next);
    toast("Microphone updated");
  } catch {
    toast("Unable to switch microphone");
    await populateCallSettings();
  }
};
$("call-cam-select").onchange = async e => {
  if (!e.target.value) return;
  try {
    const old = track("video");
    const stream = await navigator.mediaDevices.getUserMedia({ video: { deviceId: { exact: e.target.value } } });
    const next = stream.getVideoTracks()[0];
    if (!local) local = new MediaStream();
    if (old) { next.enabled = old.enabled; old.stop(); local.removeTrack(old); }
    local.addTrack(next);
    if (room) await send("video", videoTrack());
    if (useP2P) p2pReplaceTrack("video", videoTrack());
    tile("me", localName, blurred || local, true);
    toast("Camera updated");
  } catch {
    toast("Unable to switch camera");
    await populateCallSettings();
  }
};
$("call-spk-select").onchange = async e => {
  selectedSinkId = e.target.value;
  for (const el of document.querySelectorAll("#grid audio, #grid video")) {
    if (el.setSinkId) await el.setSinkId(selectedSinkId).catch(() => { });
  }
  toast("Speaker updated");
};

// Lightweight active-speaker ring for P2P mode
setInterval(() => {
  if (!useP2P || $("call").hidden) return;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) return;
  // Highlight local tile if unmuted and audio track is live
  const localAudio = track("audio");
  if (!localAudio || !localAudio.enabled) $("t-me")?.classList.remove("speaking");
}, 500);
