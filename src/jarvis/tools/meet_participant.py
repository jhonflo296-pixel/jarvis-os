from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import queue
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from jarvis.tools.browser import CHROME_EXE

DEFAULT_MEET_CDP_PORT_START = 9229
DEFAULT_MEET_CDP_PORT_END = 9239

# Injected into JARVIS's isolated Chrome tab (Page.addScriptToEvaluateOnNewDocument + Runtime.evaluate)
# to create a virtual microphone (fed by Gemini Live 24kHz PCM), hologram avatar video track,
# zero-echo remote WebRTC audio capture (16kHz PCM -> __jarvisMeetBridge), and live roster/caption tracking.
JARVIS_WEBRTC_BRIDGE_JS = r"""
(() => {
  if (window.__jarvisBridgeInstalled) {
    return { installed: true, already: true };
  }
  window.__jarvisBridgeInstalled = true;
  window.__jarvisAvatarSpeaking = false;
  window.__jarvisNextOutTime = 0;
  window.__jarvisActiveSources = [];
  window.__jarvisLastRosterHash = "";
  window.__jarvisRemoteAudioNodes = new WeakSet();
  window.__jarvisAttachedTracks = new WeakSet();
  window.__jarvisPeerConns = [];
  window.__jarvisHiddenSinks = [];

  const _emit = (payload) => {
    try {
      if (typeof window.__jarvisMeetBridge === "function") {
        window.__jarvisMeetBridge(JSON.stringify(payload));
      }
    } catch (_e) {}
  };

  // --- 1. Outgoing Virtual Microphone (24 kHz PCM16 -> MediaStreamDestination) ---
  const _ensureOutGraph = () => {
    if (window.__jarvisOutCtx && window.__jarvisMicDest) {
      if (window.__jarvisOutCtx.state === "suspended") {
        window.__jarvisOutCtx.resume().catch(() => {});
      }
      return { ctx: window.__jarvisOutCtx, dest: window.__jarvisMicDest };
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    const ctx = new AC({ sampleRate: 24000 });
    const dest = ctx.createMediaStreamDestination();
    // Silent keepalive oscillator keeps the WebRTC mic track in 'live' state at all times
    const osc = ctx.createOscillator();
    const keepGain = ctx.createGain();
    keepGain.gain.value = 0.00001;
    osc.frequency.value = 440;
    osc.connect(keepGain);
    keepGain.connect(dest);
    osc.start();
    window.__jarvisOutCtx = ctx;
    window.__jarvisMicDest = dest;
    return { ctx, dest };
  };

  window.__jarvisPushOutPcm24k = (b64Pcm16) => {
    try {
      if (!b64Pcm16) return false;
      const { ctx, dest } = _ensureOutGraph();
      const bin = atob(b64Pcm16);
      const len = bin.length;
      if (len < 2) return false;
      const bytes = new Uint8Array(len);
      for (let i = 0; i < len; i++) {
        bytes[i] = bin.charCodeAt(i);
      }
      const view = new DataView(bytes.buffer);
      const samples = Math.floor(len / 2);
      const buf = ctx.createBuffer(1, samples, 24000);
      const ch = buf.getChannelData(0);
      for (let i = 0; i < samples; i++) {
        ch[i] = view.getInt16(i * 2, true) / 32768.0;
      }
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(dest);
      const now = ctx.currentTime;
      if (!window.__jarvisNextOutTime || window.__jarvisNextOutTime < now + 0.01) {
        window.__jarvisNextOutTime = now + 0.015;
      }
      const startAt = window.__jarvisNextOutTime;
      window.__jarvisNextOutTime = startAt + buf.duration;
      window.__jarvisAvatarSpeaking = true;
      window.__jarvisActiveSources.push(src);
      src.onended = () => {
        const idx = window.__jarvisActiveSources.indexOf(src);
        if (idx >= 0) window.__jarvisActiveSources.splice(idx, 1);
        if (window.__jarvisActiveSources.length === 0) {
          window.__jarvisAvatarSpeaking = false;
        }
      };
      src.start(startAt);
      return true;
    } catch (_e) {
      return false;
    }
  };

  window.__jarvisFlushOutAudio = () => {
    try {
      const list = window.__jarvisActiveSources.splice(0, window.__jarvisActiveSources.length);
      for (const src of list) {
        try { src.stop(0); } catch (_e) {}
      }
      window.__jarvisNextOutTime = 0;
      window.__jarvisAvatarSpeaking = false;
      return true;
    } catch (_e) {
      return false;
    }
  };

  // --- 2. Virtual Hologram Avatar Camera (never steals user's physical webcam) ---
  const _ensureAvatarVideoTrack = () => {
    if (window.__jarvisAvatarTrack && window.__jarvisAvatarTrack.readyState === "live") {
      return window.__jarvisAvatarTrack;
    }
    const canvas = document.createElement("canvas");
    canvas.width = 640;
    canvas.height = 360;
    const cctx = canvas.getContext("2d");
    let phase = 0;
    const drawFrame = () => {
      if (!cctx) return;
      phase += 0.16;
      cctx.fillStyle = "#060b16";
      cctx.fillRect(0, 0, 640, 360);
      const speaking = !!window.__jarvisAvatarSpeaking;
      const baseR = speaking ? 62 + Math.sin(phase * 2.2) * 10 : 54 + Math.sin(phase * 0.6) * 3;
      const grd = cctx.createRadialGradient(320, 165, 8, 320, 165, baseR + 28);
      grd.addColorStop(0, speaking ? "rgba(56,189,248,0.95)" : "rgba(56,189,248,0.45)");
      grd.addColorStop(1, "rgba(6,11,22,0)");
      cctx.fillStyle = grd;
      cctx.beginPath();
      cctx.arc(320, 165, baseR + 28, 0, Math.PI * 2);
      cctx.fill();

      cctx.strokeStyle = speaking ? "#38bdf8" : "#0284c7";
      cctx.lineWidth = speaking ? 4 : 2;
      cctx.beginPath();
      cctx.arc(320, 165, baseR, 0, Math.PI * 2);
      cctx.stroke();

      cctx.fillStyle = "#e2e8f0";
      cctx.font = "bold 22px Segoe UI, sans-serif";
      cctx.textAlign = "center";
      cctx.fillText("JARVIS • PARTICIPANTE IA", 320, 300);
    };
    drawFrame();
    if (!window.__jarvisAvatarTimer) {
      window.__jarvisAvatarTimer = setInterval(drawFrame, 125);
    }
    const stream = canvas.captureStream ? canvas.captureStream(10) : new MediaStream();
    const track = stream.getVideoTracks()[0] || null;
    window.__jarvisAvatarTrack = track;
    return track;
  };

  if (navigator.mediaDevices) {
    const _origEnum = navigator.mediaDevices.enumerateDevices
      ? navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices)
      : async () => [];
    navigator.mediaDevices.enumerateDevices = async () => {
      let base = [];
      try { base = await _origEnum(); } catch (_e) {}
      const extra = [
        { deviceId: "jarvis-virtual-mic", kind: "audioinput", label: "JARVIS AI Microphone", groupId: "jarvis-ai", toJSON: () => ({ deviceId: "jarvis-virtual-mic", kind: "audioinput", label: "JARVIS AI Microphone" }) },
        { deviceId: "jarvis-virtual-cam", kind: "videoinput", label: "JARVIS Hologram Cam", groupId: "jarvis-ai", toJSON: () => ({ deviceId: "jarvis-virtual-cam", kind: "videoinput", label: "JARVIS Hologram Cam" }) },
        { deviceId: "jarvis-virtual-spk", kind: "audiooutput", label: "JARVIS AI Output", groupId: "jarvis-ai", toJSON: () => ({ deviceId: "jarvis-virtual-spk", kind: "audiooutput", label: "JARVIS AI Output" }) },
      ];
      return [...extra, ...base];
    };

    navigator.mediaDevices.getUserMedia = async (constraints = {}) => {
      const tracks = [];
      if (constraints && constraints.audio) {
        const { dest } = _ensureOutGraph();
        const at = dest.stream.getAudioTracks()[0];
        if (at) tracks.push(at.clone());
      }
      if (constraints && constraints.video) {
        const vt = _ensureAvatarVideoTrack();
        if (vt) tracks.push(vt.clone());
      }
      if (tracks.length === 0) {
        const { dest } = _ensureOutGraph();
        const at = dest.stream.getAudioTracks()[0];
        if (at) tracks.push(at.clone());
      }
      return new MediaStream(tracks);
    };
  }

  // --- 3. Incoming WebRTC Remote Audio Capture (Zero local speaker echo) ---
  const _ensureInGraph = () => {
    if (window.__jarvisInCtx && window.__jarvisInMixer) {
      if (window.__jarvisInCtx.state === "suspended") {
        window.__jarvisInCtx.resume().catch(() => {});
      }
      return { ctx: window.__jarvisInCtx, mixer: window.__jarvisInMixer };
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    const ctx = new AC({ sampleRate: 16000 });
    const mixer = ctx.createGain();
    mixer.gain.value = 1.0;
    const proc = ctx.createScriptProcessor(1024, 1, 1);
    const muteOut = ctx.createGain();
    muteOut.gain.value = 0.0;
    proc.onaudioprocess = (ev) => {
      try {
        const inp = ev.inputBuffer.getChannelData(0);
        const n = inp.length;
        let sumSq = 0;
        const ab = new ArrayBuffer(n * 2);
        const dv = new DataView(ab);
        for (let i = 0; i < n; i++) {
          const s = Math.max(-1, Math.min(1, inp[i]));
          const iv = s < 0 ? Math.round(s * 32768) : Math.round(s * 32767);
          dv.setInt16(i * 2, iv, true);
          sumSq += iv * iv;
        }
        const rms = Math.sqrt(sumSq / Math.max(1, n));
        if (rms < 10.0) return;
        const u8 = new Uint8Array(ab);
        let bin = "";
        for (let i = 0; i < u8.length; i++) {
          bin += String.fromCharCode(u8[i]);
        }
        _emit({
          type: "remote_audio",
          rms: Math.round(rms),
          tracks: window.__jarvisRemoteTracksCount || 0,
          pcm16_b64: btoa(bin),
        });
      } catch (_e) {}
    };
    mixer.connect(proc);
    proc.connect(muteOut);
    muteOut.connect(ctx.destination);
    window.__jarvisInCtx = ctx;
    window.__jarvisInMixer = mixer;
    window.__jarvisRemoteTracksCount = 0;
    return { ctx, mixer };
  };

  const _attachRemoteTrack = (track) => {
    try {
      if (!track || track.kind !== "audio") return;
      if (window.__jarvisAttachedTracks.has(track)) return;
      if (window.__jarvisMicDest) {
        const ownIds = new Set(window.__jarvisMicDest.stream.getAudioTracks().map((t) => t.id));
        if (ownIds.has(track.id)) return;
      }
      window.__jarvisAttachedTracks.add(track);
      const { ctx, mixer } = _ensureInGraph();
      const ms = new MediaStream([track]);
      // Chromium bug workaround: remote WebRTC MediaStreamAudioSourceNode stays silent
      // unless the stream is also attached to a muted playing <audio> element.
      try {
        const sink = document.createElement("audio");
        sink.muted = true;
        sink.autoplay = true;
        sink.srcObject = ms;
        sink.style.display = "none";
        if (document.body) {
          document.body.appendChild(sink);
        }
        sink.play().catch(() => {});
        window.__jarvisHiddenSinks.push(sink);
        track.addEventListener("ended", () => {
          try {
            sink.srcObject = null;
            if (sink.parentNode) sink.parentNode.removeChild(sink);
          } catch (_e) {}
        });
      } catch (_e) {}
      const src = ctx.createMediaStreamSource(ms);
      src.connect(mixer);
      window.__jarvisRemoteTracksCount = (window.__jarvisRemoteTracksCount || 0) + 1;
      track.addEventListener("ended", () => {
        window.__jarvisRemoteTracksCount = Math.max(0, (window.__jarvisRemoteTracksCount || 1) - 1);
      });
    } catch (_e) {}
  };

  if (window.RTCPeerConnection && !window.__jarvisRtcWrapped) {
    window.__jarvisRtcWrapped = true;
    const OrigPC = window.RTCPeerConnection;
    window.RTCPeerConnection = function (...args) {
      const pc = new OrigPC(...args);
      try {
        window.__jarvisPeerConns.push(pc);
        pc.addEventListener("track", (ev) => {
          if (ev && ev.track && ev.track.kind === "audio") {
            _attachRemoteTrack(ev.track);
          }
        });
      } catch (_e) {}
      return pc;
    };
    window.RTCPeerConnection.prototype = OrigPC.prototype;
  }

  // --- 4. Live Auth/CAPTCHA, Participants, Active Speaker & Captions Monitor ---
  const _checkAuthOrCaptcha = () => {
    const href = (location.href || "").toLowerCase();
    const title = (document.title || "").toLowerCase();
    const bodyTxt = (document.body ? document.body.innerText : "").slice(0, 2500).toLowerCase();
    if (href.includes("accounts.google.com") || document.querySelector("input[type='password']")) {
      return { blocked: true, reason: "Se requiere iniciar sesión con la cuenta independiente de Google de JARVIS." };
    }
    if (/recaptcha|hcaptcha|turnstile|verify you are human|verifica que eres humano/.test(bodyTxt + " " + title)) {
      return { blocked: true, reason: "Se detectó verificación CAPTCHA en pantalla." };
    }
    if (document.querySelector("iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[src*='challenges.cloudflare.com']")) {
      return { blocked: true, reason: "Se detectó desafío CAPTCHA en iframe." };
    }
    return { blocked: false, reason: "" };
  };

  const _scrapeMeetingState = () => {
    const auth = _checkAuthOrCaptcha();
    const btns = Array.from(document.querySelectorAll("button, [role='button']"));
    let inCall = false;
    let micMuted = null;
    let camOff = null;
    for (const b of btns) {
      const lbl = ((b.getAttribute("aria-label") || b.innerText || "") + "").trim();
      const low = lbl.toLowerCase();
      if (/salir de la llamada|abandonar la llamada|leave call|hang up/.test(low)) {
        inCall = true;
      }
      if (/micrófono|microphone/.test(low) && b.hasAttribute("data-is-muted")) {
        micMuted = b.getAttribute("data-is-muted") === "true";
      } else if (/activar micrófono|turn on microphone/.test(low)) {
        micMuted = true;
      } else if (/desactivar micrófono|turn off microphone/.test(low)) {
        micMuted = false;
      }
      if (/cámara|camera/.test(low) && b.hasAttribute("data-is-muted")) {
        camOff = b.getAttribute("data-is-muted") === "true";
      } else if (/activar cámara|turn on camera/.test(low)) {
        camOff = true;
      } else if (/desactivar cámara|turn off camera/.test(low)) {
        camOff = false;
      }
    }

    const nameSet = new Set();
    const selectors = [
      "[data-participant-id] [data-self-name]",
      "[data-participant-id] .zWGUib",
      "[data-participant-id] .cS7aqe",
      "[data-self-name]",
      ".zWGUib",
      ".cS7aqe",
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        const txt = (el.innerText || el.textContent || "").trim().split("\n")[0].trim();
        if (txt && txt.length >= 2 && txt.length <= 60 && !/^(tú|you|más opciones|more options)$/i.test(txt)) {
          nameSet.add(txt);
        }
      }
    }
    const participants = Array.from(nameSet).slice(0, 25);

    let captionText = "";
    const capEls = document.querySelectorAll("[jsname='tgaKEf'], .a4cQT .iTTPOb, .VbkSUe");
    if (capEls.length > 0) {
      const lastCap = capEls[capEls.length - 1];
      captionText = ((lastCap.innerText || lastCap.textContent || "") + "").trim().slice(-280);
    }

    // Resume suspended WebAudio context and attach any remote receiver tracks from active RTCPeerConnections
    if (window.__jarvisInCtx && window.__jarvisInCtx.state === "suspended") {
      window.__jarvisInCtx.resume().catch(() => {});
    }
    for (const pc of window.__jarvisPeerConns || []) {
      try {
        if (pc && typeof pc.getReceivers === "function") {
          for (const rcv of pc.getReceivers()) {
            if (rcv && rcv.track && rcv.track.kind === "audio" && rcv.track.readyState === "live") {
              _attachRemoteTrack(rcv.track);
            }
          }
        }
      } catch (_e) {}
    }

    // Also inspect any newly created <audio>/<video> media elements for remote WebRTC audio
    for (const el of document.querySelectorAll("audio, video")) {
      try {
        if (el.srcObject && !window.__jarvisRemoteAudioNodes.has(el)) {
          const tracks = el.srcObject.getAudioTracks ? el.srcObject.getAudioTracks() : [];
          for (const tr of tracks) {
            _attachRemoteTrack(tr);
          }
          el.muted = true; // Silence local Chrome playback while MediaStreamTrack feeds WebAudio cleanly
          window.__jarvisRemoteAudioNodes.add(el);
        }
      } catch (_e) {}
    }

    return {
      url: location.href,
      title: document.title || "",
      blocked: auth.blocked,
      block_reason: auth.reason,
      in_call: inCall,
      mic_muted: micMuted,
      cam_off: camOff,
      participants,
      remote_tracks: window.__jarvisRemoteTracksCount || 0,
      caption_text: captionText,
    };
  };

  setInterval(() => {
    try {
      const st = _scrapeMeetingState();
      const hash = JSON.stringify([st.in_call, st.blocked, st.participants, st.caption_text, st.remote_tracks]);
      if (hash !== window.__jarvisLastRosterHash) {
        window.__jarvisLastRosterHash = hash;
        _emit({ type: "roster_update", ...st });
      }
    } catch (_e) {}
  }, 1400);

  // --- 5. Lobby Join & In-Call Controls ---
  window.__jarvisLobbyJoin = (opts = {}) => {
    const st = _scrapeMeetingState();
    if (st.blocked) {
      return {
        ok: false,
        blocked_by_auth_or_captcha: true,
        block_reason: st.block_reason,
        meeting_status: "blocked_by_auth_or_captcha",
      };
    }

    const wantCamOff = opts.disable_cam_on_join !== false;
    const wantMicMuted = Boolean(opts.mute_mic_on_join);
    const participantName = (opts.participant_name || "NOVA").trim();

    if (st.in_call) {
      return {
        ok: true,
        blocked_by_auth_or_captcha: false,
        meeting_status: "joined",
        participants: st.participants,
        url: st.url,
      };
    }

    const btns = Array.from(document.querySelectorAll("button, [role='button']"));
    const clickMatch = (re) => {
      for (const b of btns) {
        if (b.disabled || b.getAttribute("aria-disabled") === "true") continue;
        const txt = ((b.getAttribute("aria-label") || b.innerText || "") + "").trim();
        if (re.test(txt)) {
          b.click();
          return txt;
        }
      }
      return "";
    };

    const actions = [];
    if (wantCamOff && st.cam_off === false) {
      const clicked = clickMatch(/desactivar cámara|turn off camera/i);
      if (clicked) actions.push("cam_disabled");
    }
    if (!wantMicMuted && st.mic_muted === true) {
      const clicked = clickMatch(/activar micrófono|turn on microphone/i);
      if (clicked) actions.push("mic_unmuted");
    } else if (wantMicMuted && st.mic_muted === false) {
      const clicked = clickMatch(/desactivar micrófono|turn off microphone/i);
      if (clicked) actions.push("mic_muted");
    }

    if (participantName) {
      const nameInput = document.querySelector("input[type='text'][aria-label*='nombre' i], input[type='text'][aria-label*='name' i], input[placeholder*='nombre' i], input[placeholder*='name' i]");
      if (nameInput && !(nameInput.value || "").trim()) {
        const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
        setter.call(nameInput, participantName);
        nameInput.dispatchEvent(new Event("input", { bubbles: true }));
        nameInput.dispatchEvent(new Event("change", { bubbles: true }));
        actions.push("guest_name_filled");
      }
    }

    const joinedBtn = clickMatch(/^(unirse ahora|solicitar unirse|join now|ask to join|participar|entrar|unirse)$/i)
      || clickMatch(/(unirse ahora|solicitar unirse|join now|ask to join)/i);

    let status = "lobby_opened";
    if (joinedBtn) {
      const jlow = joinedBtn.toLowerCase();
      status = (jlow.includes("solicitar") || jlow.includes("ask")) ? "waiting_host_admission" : "joined";
      actions.push(`clicked:${joinedBtn}`);
    }

    return {
      ok: true,
      blocked_by_auth_or_captcha: false,
      meeting_status: status,
      join_label: joinedBtn,
      participants: st.participants,
      actions_taken: actions,
      url: st.url,
    };
  };

  window.__jarvisMeetControl = (action, chatMsg = "") => {
    const st = _scrapeMeetingState();
    if (action === "status") {
      return { ok: true, meeting_action: "status", ...st };
    }
    const btns = Array.from(document.querySelectorAll("button, [role='button']"));
    const clickRe = (re) => {
      for (const b of btns) {
        const txt = ((b.getAttribute("aria-label") || b.innerText || "") + "").trim();
        if (re.test(txt)) {
          b.click();
          return txt;
        }
      }
      return "";
    };

    if (action === "toggle_mic") {
      const hit = clickRe(/micrófono|microphone/i);
      return { ok: Boolean(hit), meeting_action: action, clicked: hit };
    }
    if (action === "toggle_cam") {
      const hit = clickRe(/cámara|camera/i);
      return { ok: Boolean(hit), meeting_action: action, clicked: hit };
    }
    if (action === "raise_hand") {
      const hit = clickRe(/levantar la mano|bajar la mano|raise hand|lower hand/i);
      return { ok: Boolean(hit), meeting_action: action, clicked: hit };
    }
    if (action === "toggle_captions") {
      const hit = clickRe(/subtítulos|captions/i);
      return { ok: Boolean(hit), meeting_action: action, clicked: hit };
    }
    if (action === "leave") {
      const hit = clickRe(/salir de la llamada|abandonar la llamada|leave call|hang up/i);
      return { ok: Boolean(hit), meeting_action: action, clicked: hit };
    }
    if (action === "send_chat") {
      if (!chatMsg.trim()) return { ok: false, meeting_action: action, error: "Mensaje vacío." };
      let box = document.querySelector("textarea[aria-label*='mensaje' i], textarea[aria-label*='message' i], textarea");
      if (!box) {
        clickRe(/chatear con todos|chat con todos|chat/i);
        box = document.querySelector("textarea");
      }
      if (!box) return { ok: false, meeting_action: action, error: "Caja de chat no encontrada." };
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
      setter.call(box, chatMsg);
      box.dispatchEvent(new Event("input", { bubbles: true }));
      const sendBtn = clickRe(/enviar mensaje|send a message|enviar/i);
      if (!sendBtn) {
        box.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      }
      return { ok: true, meeting_action: action, sent: chatMsg };
    }
    return { ok: false, meeting_action: action, error: `Acción no soportada: ${action}` };
  };

  return { installed: true, already: false };
})();
"""


def _pick_free_port(start: int = DEFAULT_MEET_CDP_PORT_START, end: int = DEFAULT_MEET_CDP_PORT_END) -> int:
    for port in range(start, end + 1):
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


class MeetParticipantBridge:
    """
    Manages JARVIS's own isolated Chrome session + CDP WebRTC audio/DOM bridge so the agent
    can sign into its own separate Google account once and join Google Meet as an independent
    speaking/listening participant who learns from team conversations.
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        learning: Any = None,
        store: Any = None,
        event_bus: Any = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.profile_dir = self.data_dir / "agent_meet_profile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.learning = learning
        self.store = store
        self.event_bus = event_bus

        self._cdp_port: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._ws_url: str = ""
        self._current_url: str = ""
        self._platform: str = "google_meet"
        self._participant_name: str = "NOVA"

        self.is_active_in_call: bool = False
        self.waiting_host_admission: bool = False
        self.remote_tracks_count: int = 0
        self.participants: list[str] = []
        self.last_caption: str = ""
        self.last_error: str = ""

        self._remote_pcm_q: queue.Queue[bytes] = queue.Queue(maxsize=120)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._cmd_lock: asyncio.Lock | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._stop_ev = threading.Event()
        self._learned_people: set[str] = set()

    def has_saved_profile_state(self) -> bool:
        default_dir = self.profile_dir / "Default"
        return (default_dir / "Cookies").exists() or (default_dir / "Preferences").exists()

    def _cdp_alive(self, port: int) -> bool:
        try:
            import httpx

            r = httpx.get(f"http://127.0.0.1:{port}/json/version", timeout=0.6)
            return r.status_code == 200
        except Exception:
            return False

    def _ensure_browser(self, target_url: str) -> int:
        if self._cdp_port and self._cdp_alive(self._cdp_port):
            return self._cdp_port
        if not CHROME_EXE.exists():
            raise FileNotFoundError("Google Chrome no está instalado en la ruta esperada.")
        port = _pick_free_port()
        cmd = [
            str(CHROME_EXE),
            f"--user-data-dir={self.profile_dir}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--use-fake-ui-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            target_url,
        ]
        self._proc = subprocess.Popen(cmd, shell=False)
        self._cdp_port = port
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self._cdp_alive(port):
                return port
            time.sleep(0.25)
        proc = self._proc
        self._proc = None
        self._cdp_port = None
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=2.0)
        raise RuntimeError(f"Chrome CDP del participante independiente no respondió en puerto {port}.")

    def _resolve_page_ws_url(self, port: int, url_hint: str = "") -> str:
        import httpx

        r = httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
        pages = [p for p in (r.json() or []) if p.get("type") == "page" and p.get("webSocketDebuggerUrl")]
        if url_hint:
            for p in pages:
                if url_hint.split("?")[0] in str(p.get("url") or ""):
                    return str(p["webSocketDebuggerUrl"])
        for p in pages:
            if "meet.google.com" in str(p.get("url") or "") or "accounts.google.com" in str(p.get("url") or ""):
                return str(p["webSocketDebuggerUrl"])
        if pages:
            return str(pages[0]["webSocketDebuggerUrl"])
        raise RuntimeError("No se encontró ninguna pestaña activa en el navegador del participante JARVIS.")

    def _start_cdp_worker(self, ws_url: str) -> None:
        if self._ws_url == ws_url and self._thread and self._thread.is_alive() and self._ws is not None:
            return
        self._stop_cdp_worker()
        self._ws_url = ws_url
        self._stop_ev.clear()
        ready = threading.Event()

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._cmd_lock = asyncio.Lock()

            async def _runner() -> None:
                try:
                    from websockets.asyncio.client import connect as ws_connect

                    async with ws_connect(ws_url, origin=None, max_size=8 * 1024 * 1024) as ws:
                        self._ws = ws
                        ready.set()
                        async for raw in ws:
                            if self._stop_ev.is_set():
                                break
                            try:
                                data = json.loads(raw)
                            except Exception:
                                continue
                            if "id" in data:
                                fut = self._pending.pop(int(data["id"]), None)
                                if fut and not fut.done():
                                    fut.set_result(data)
                            elif data.get("method") == "Runtime.bindingCalled":
                                params = data.get("params") or {}
                                if params.get("name") == "__jarvisMeetBridge":
                                    self._handle_bridge_event(str(params.get("payload") or ""))
                except Exception as exc:
                    self.last_error = f"CDP error: {type(exc).__name__}"
                finally:
                    self._ws = None
                    ready.set()

            try:
                loop.run_until_complete(_runner())
            finally:
                for fut in self._pending.values():
                    if not fut.done():
                        fut.cancel()
                self._pending.clear()
                loop.close()
                self._loop = None

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        ready.wait(timeout=5.0)

    def _stop_cdp_worker(self) -> None:
        self._stop_ev.set()
        if self._loop and self._ws and self._loop.is_running():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._ws = None

    def _cdp_call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        if not self._loop or not self._ws or not self._loop.is_running():
            raise RuntimeError("Conexión CDP del participante no disponible.")

        async def _send() -> dict[str, Any]:
            assert self._cmd_lock is not None
            async with self._cmd_lock:
                cid = self._next_id
                self._next_id += 1
                fut: asyncio.Future[Any] = self._loop.create_future()  # type: ignore[union-attr]
                self._pending[cid] = fut
                try:
                    await self._ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                except Exception:
                    self._pending.pop(cid, None)
                    raise
            try:
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self._pending.pop(cid, None)

        return asyncio.run_coroutine_threadsafe(_send(), self._loop).result(timeout=timeout + 1.0)

    def _eval_js(self, expr: str, timeout: float = 5.0) -> Any:
        res = self._cdp_call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        val = (res.get("result") or {}).get("result") or {}
        return val.get("value")

    def _handle_bridge_event(self, payload_json: str) -> None:
        try:
            evt = json.loads(payload_json)
        except Exception:
            return
        if not isinstance(evt, dict):
            return
        etype = evt.get("type")
        if etype == "remote_audio":
            b64 = evt.get("pcm16_b64") or ""
            try:
                self.remote_tracks_count = max(0, int(evt.get("tracks") or 1))
            except (TypeError, ValueError):
                self.remote_tracks_count = 1
            if b64:
                try:
                    pcm = base64.b64decode(b64)
                    if self._remote_pcm_q.full():
                        with contextlib.suppress(queue.Empty):
                            self._remote_pcm_q.get_nowait()
                    self._remote_pcm_q.put_nowait(pcm)
                except Exception:
                    pass
        elif etype == "roster_update":
            prev_active = self.is_active_in_call
            prev_parts = list(self.participants)
            self.remote_tracks_count = int(evt.get("remote_tracks") or 0)
            new_parts = [str(p).strip() for p in (evt.get("participants") or []) if str(p).strip()]
            self.participants = new_parts
            in_call = bool(evt.get("in_call", False))
            cap = str(evt.get("caption_text") or "").strip()

            if in_call:
                self.is_active_in_call = True
                self.waiting_host_admission = False

            for p in new_parts:
                if p not in self._learned_people and p.lower() != self._participant_name.lower():
                    self._learned_people.add(p)

            caption_new = cap and cap != self.last_caption
            if caption_new:
                self.last_caption = cap
                if self.store is not None:
                    with contextlib.suppress(Exception):
                        self.store.append_conversation_turn(
                            role="user",
                            speaker="Participante Meet",
                            content=cap,
                            channel="meet",
                        )

            if self.event_bus is not None:
                if not prev_active and self.is_active_in_call:
                    self.event_bus.publish(
                        "meet.participant_event",
                        {"kind": "joined", "participants": new_parts, "url": self._current_url},
                    )
                elif new_parts != prev_parts or caption_new:
                    self.event_bus.publish(
                        "meet.participant_event",
                        {"kind": "roster_changed", "participants": new_parts, "caption_text": cap if caption_new else ""},
                    )

    def _inject_bridge(self) -> None:
        with contextlib.suppress(Exception):
            self._cdp_call("Page.enable")
        with contextlib.suppress(Exception):
            self._cdp_call("Runtime.enable")
        with contextlib.suppress(Exception):
            self._cdp_call("Runtime.addBinding", {"name": "__jarvisMeetBridge"})
        with contextlib.suppress(Exception):
            self._cdp_call("Page.addScriptToEvaluateOnNewDocument", {"source": JARVIS_WEBRTC_BRIDGE_JS})
        self._eval_js(JARVIS_WEBRTC_BRIDGE_JS)

    def open_account_setup(
        self,
        *,
        url: str = "https://accounts.google.com",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Opens JARVIS's isolated Chrome profile so the user can sign JARVIS into its own separate Google account once."""
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        has_state = self.has_saved_profile_state()
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "profile_dir": str(self.profile_dir),
                "has_saved_profile_state": has_state,
                "url": url,
                "instructions": "Perfil aislado de JARVIS listo para iniciar sesión con su propia cuenta de Google.",
            }
        port = self._ensure_browser(url)
        ws_url = self._resolve_page_ws_url(port, url)
        self._start_cdp_worker(ws_url)
        self._cdp_call("Page.navigate", {"url": url})
        return {
            "ok": True,
            "profile_dir": str(self.profile_dir),
            "cdp_port": port,
            "has_saved_profile_state": self.has_saved_profile_state(),
            "url": url,
            "instructions": (
                "Se abrió la ventana independiente de Chrome para JARVIS. Inicia sesión ahí una sola vez con la "
                "cuenta aparte del agente y quedará guardada para todas sus reuniones."
            ),
        }

    def join_as_participant(
        self,
        url: str,
        *,
        platform: str = "google_meet",
        participant_name: str = "NOVA",
        mute_mic_on_join: bool = False,
        disable_cam_on_join: bool = True,
        lobby_wait_s: float = 3.5,
        dry_run: bool = False,
        cdp_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Joins a meeting inside JARVIS's isolated Chrome session with full-duplex WebRTC audio active."""
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._platform = platform or "google_meet"
        self._participant_name = (participant_name or "NOVA").strip()
        if url:
            self._current_url = url

        if cdp_override is not None:
            res = dict(cdp_override)
        elif dry_run:
            res = {
                "ok": True,
                "blocked_by_auth_or_captcha": False,
                "meeting_status": "joined",
                "participants": [self._participant_name],
                "actions_taken": ["cam_disabled" if disable_cam_on_join else "cam_enabled", "virtual_mic_ready"],
                "url": url,
            }
        else:
            target = url or "https://meet.google.com"
            # Launch on about:blank first so RTCPeerConnection hook is installed BEFORE Meet loads
            port = self._ensure_browser("about:blank")
            ws_url = self._resolve_page_ws_url(port, "")
            self._start_cdp_worker(ws_url)
            self._inject_bridge()
            self._cdp_call("Page.navigate", {"url": target})
            time.sleep(max(1.5, min(5.0, float(lobby_wait_s))))
            self._inject_bridge()
            opts_json = json.dumps({
                "participant_name": self._participant_name,
                "mute_mic_on_join": bool(mute_mic_on_join),
                "disable_cam_on_join": bool(disable_cam_on_join),
            })
            eval_out = self._eval_js(f"window.__jarvisLobbyJoin && window.__jarvisLobbyJoin({opts_json})")
            res = dict(eval_out) if isinstance(eval_out, dict) else {
                "ok": False,
                "blocked_by_auth_or_captcha": False,
                "meeting_status": "lobby_error",
                "reason": "No se pudo evaluar la antesala mediante CDP.",
            }

        if res.get("blocked_by_auth_or_captcha"):
            self.is_active_in_call = False
            self.waiting_host_admission = False
            return {
                "ok": False,
                "as_participant": True,
                "blocked_by_auth_or_captcha": True,
                "meeting_status": "blocked_by_auth_or_captcha",
                "platform": self._platform,
                "url": res.get("url") or url,
                "profile_dir": str(self.profile_dir),
                "reason": res.get("block_reason") or "Se requiere autenticación o CAPTCHA en la cuenta de JARVIS.",
            }

        m_status = str(res.get("meeting_status") or "lobby_opened")
        self.participants = [str(p) for p in (res.get("participants") or []) if str(p).strip()]
        if m_status == "joined":
            self.is_active_in_call = True
            self.waiting_host_admission = False
            if self.event_bus is not None and not dry_run:
                self.event_bus.publish(
                    "meet.participant_event",
                    {"kind": "joined", "participants": list(self.participants), "url": res.get("url") or url},
                )
        elif m_status in ("waiting_host_admission", "asked_to_join"):
            self.is_active_in_call = False
            self.waiting_host_admission = True

        return {
            "ok": bool(res.get("ok", True)),
            "as_participant": True,
            "participant_name": self._participant_name,
            "profile_dir": str(self.profile_dir),
            "platform": self._platform,
            "url": res.get("url") or url,
            "meeting_status": m_status,
            "mic_muted": bool(mute_mic_on_join),
            "cam_disabled": bool(disable_cam_on_join),
            "virtual_audio_active": self.is_active_in_call,
            "participants": list(self.participants),
            "actions_taken": list(res.get("actions_taken") or []),
            "dry_run": dry_run,
        }

    def push_agent_pcm24k(self, pcm_bytes: bytes) -> bool:
        if not pcm_bytes or not self.is_active_in_call:
            return False
        if not self._ws or not self._loop or not self._loop.is_running():
            return False
        b64 = base64.b64encode(pcm_bytes).decode("ascii")
        try:
            asyncio.run_coroutine_threadsafe(
                self._cdp_async_eval(f"window.__jarvisPushOutPcm24k && window.__jarvisPushOutPcm24k('{b64}')"),
                self._loop,
            )
            return True
        except Exception:
            return False

    async def _cdp_async_eval(self, expr: str) -> None:
        if not self._loop or not self._ws or not self._cmd_lock:
            return
        async with self._cmd_lock:
            cid = self._next_id
            self._next_id += 1
            await self._ws.send(
                json.dumps(
                    {
                        "id": cid,
                        "method": "Runtime.evaluate",
                        "params": {"expression": expr, "returnByValue": False},
                    }
                )
            )

    def flush_agent_audio(self) -> None:
        if self._ws and self._loop and self._loop.is_running():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(
                    self._cdp_async_eval("window.__jarvisFlushOutAudio && window.__jarvisFlushOutAudio()"),
                    self._loop,
                )

    def pop_remote_pcm16k(self, timeout: float = 0.05) -> bytes | None:
        try:
            return self._remote_pcm_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def push_remote_pcm16k_for_test(self, pcm_bytes: bytes) -> None:
        if pcm_bytes:
            if self._remote_pcm_q.full():
                with contextlib.suppress(queue.Empty):
                    self._remote_pcm_q.get_nowait()
            self._remote_pcm_q.put_nowait(pcm_bytes)

    def _persist_experience(self, notes: str = "") -> bool:
        if self.learning is None:
            return False
        ppl = sorted(self._learned_people | set(self.participants))
        summary = (
            f"Participación en {self._platform}: integrantes={', '.join(ppl) if ppl else 'sin lista visible'}. "
            f"{notes.strip()}".strip()
        )
        try:
            res = self.learning.learn(
                f"Experiencia reunión {self._platform} ({time.strftime('%Y-%m-%d')})",
                summary,
                category="integrantes_meet",
                source="meet_participant",
                tags=["meet", "integrantes", "experiencia"],
            )
            return bool(res.get("ok"))
        except Exception:
            return False

    def control(self, action: str, *, chat_message: str = "", dry_run: bool = False) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "status":
            return {"ok": True, "meeting_action": "status", **self.status()}

        if dry_run or not self._ws:
            if act == "leave":
                self.is_active_in_call = False
                self.waiting_host_admission = False
                self._persist_experience("Salida de llamada solicitada.")
            return {
                "ok": True,
                "meeting_action": act,
                "platform": self._platform,
                "as_participant": True,
                "dry_run": dry_run,
            }

        res = self._eval_js(
            f"window.__jarvisMeetControl && window.__jarvisMeetControl({json.dumps(act)}, {json.dumps(chat_message)})"
        )
        out = dict(res) if isinstance(res, dict) else {"ok": False, "meeting_action": act, "error": "Sin respuesta DOM."}
        if act == "leave" and out.get("ok"):
            self.is_active_in_call = False
            self.waiting_host_admission = False
            self._persist_experience("Fin de llamada como participante.")
            if self.event_bus is not None:
                self.event_bus.publish("meet.participant_event", {"kind": "left", "participants": list(self.participants)})
        out["platform"] = self._platform
        out["as_participant"] = True
        return out

    def interact_and_learn(
        self,
        *,
        say_text: str = "",
        chat_message: str = "",
        notes: str = "",
        learn_participants: bool = True,
    ) -> dict[str, Any]:
        """Interacts via voice/chat with call participants and persists people/social experience."""
        for p in self.participants:
            if p.lower() != self._participant_name.lower():
                self._learned_people.add(p)

        chat_ok = False
        if chat_message.strip():
            cres = self.control("send_chat", chat_message=chat_message.strip(), dry_run=not bool(self._ws))
            chat_ok = bool(cres.get("ok"))

        if self.store is not None and (say_text.strip() or chat_message.strip() or notes.strip()):
            with contextlib.suppress(Exception):
                self.store.append_conversation_turn(
                    role="assistant",
                    speaker=self._participant_name,
                    content=say_text.strip() or chat_message.strip() or notes.strip(),
                    channel="meet",
                )

        saved = self._persist_experience(notes or say_text or chat_message) if learn_participants else False
        return {
            "ok": True,
            "active_in_call": self.is_active_in_call,
            "platform": self._platform,
            "participants": list(self.participants),
            "known_participants": sorted(self._learned_people),
            "chat_sent": chat_ok,
            "say_text": say_text.strip(),
            "saved_experience": saved,
        }

    def status(self) -> dict[str, Any]:
        return {
            "as_participant": True,
            "profile_dir": str(self.profile_dir),
            "has_saved_profile_state": self.has_saved_profile_state(),
            "is_active_in_call": self.is_active_in_call,
            "waiting_host_admission": self.waiting_host_admission,
            "platform": self._platform,
            "url": self._current_url,
            "participant_name": self._participant_name,
            "participants": list(self.participants),
            "known_participants": sorted(self._learned_people),
            "remote_tracks_count": self.remote_tracks_count,
            "cdp_port": self._cdp_port,
        }

    def close(self) -> None:
        if self.is_active_in_call:
            self._persist_experience("Cierre de sesión JARVIS.")
        self.is_active_in_call = False
        self.waiting_host_admission = False
        self._stop_cdp_worker()
        self._ws_url = ""
        while not self._remote_pcm_q.empty():
            with contextlib.suppress(queue.Empty):
                self._remote_pcm_q.get_nowait()
