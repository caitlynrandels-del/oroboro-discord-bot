"""MIDI transcriber: pitch + loudness, ported from Caitlyn's Oroboro World code.

Source: caitlynrandels-del/oroboro-world-offline, index.html (main), the block
"MIDI-style pitch helpers" (mdCore, lines ~8045-8199) and "MIDI transcriber" (lines ~8201-8345).
Ported faithfully:
  hzToMidi   69 + 12*log2(hz/440)                         (A4 = 440 Hz = MIDI 69)
  midiToName note names C..B with octave = floor(n/12) - 1
  rms        sqrt(mean(x^2)) on samples scaled to -1..1
  vel        loudness -> velocity: x = clamp(log10(rms*40+1)/log10(15)); vel = clamp(round(1 + x*126), 1, 127)
  dyn        v<22 pp, <43 p, <64 mp, <85 mf, <106 f, else ff
  yin        YIN pitch: difference function, cumulative mean normalized difference, threshold 0.15,
             fallback best < 0.28, parabolic interpolation, 70..1400 Hz, confidence >= 0.5
  tracker    note tracking: voiced = hz and conf >= 0.5 and rms > 0.008; hold while |midiF - cur.midiF| < 0.7
             with 0.7/0.3 smoothing; notes shorter than 0.05 s dropped; fields
             midi, midiF, onset, end, vel, rmsMax, hz, dur, name, dyn
  writeMid   standard MIDI file, 480 ticks/quarter, tempo 500000 (120 bpm), note on 0x90 / off 0x80
Analysis windows follow her mdFrame: 2048-sample frames, analysed every 32 ms, YIN only when rms > 0.006.
"""
from __future__ import annotations

import math
import subprocess
import threading
import time

import numpy as np

NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
FRAME = 2048
HOP_SECS = 0.032


def hz_to_midi(hz):
    try:
        h = float(hz)
    except (TypeError, ValueError):
        return None
    if not (h > 0) or not math.isfinite(h):
        return None
    return 69 + 12 * math.log2(h / 440)


def midi_to_hz(m):
    return 440 * 2 ** ((m - 69) / 12)


def midi_to_name(m) -> str:
    try:
        n = int(math.floor(float(m) + 0.5))
    except (TypeError, ValueError):
        return "?"
    return NAMES[n % 12] + str(math.floor(n / 12) - 1)


def rms(buf) -> float:
    b = np.asarray(buf, dtype=np.float64)
    if b.size == 0:
        return 0.0
    return float(math.sqrt(float(np.mean(b * b))))


def vel(r) -> int:
    try:
        rr = float(r or 0)
    except (TypeError, ValueError):
        rr = 0.0
    x = max(0.0, min(1.0, math.log10(rr * 40 + 1) / math.log10(15)))
    return max(1, min(127, int(math.floor(1 + x * 126 + 0.5))))


def dyn(v) -> str:
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        v = 0.0
    return "pp" if v < 22 else "p" if v < 43 else "mp" if v < 64 else "mf" if v < 85 else "f" if v < 106 else "ff"


def yin(buf, sr, min_hz=70, max_hz=1400):
    buf = np.asarray(buf, dtype=np.float64)
    n = buf.size
    if not n or not sr:
        return None
    tau_min = max(2, math.floor(sr / max_hz))
    tau_max = min(math.floor(n / 2) - 2, math.floor(sr / min_hz))
    if tau_max <= tau_min + 2:
        return None
    d = np.zeros(tau_max + 1)
    for tau in range(tau_min, tau_max + 1):
        diff = buf[: n - tau] - buf[tau:]
        d[tau] = float(np.dot(diff, diff))
    cmnd = np.ones(tau_max + 1)
    run = 0.0
    best_tau, best = -1, 1.0
    for tau in range(1, tau_max + 1):
        run += d[tau]
        v = d[tau] * tau / (run or 1)
        cmnd[tau] = v
        if tau >= tau_min and v < best:
            best, best_tau = v, tau
    th = 0.15
    tau = -1
    t = tau_min
    while t <= tau_max:
        if cmnd[t] < th:
            while t + 1 <= tau_max and cmnd[t + 1] < cmnd[t]:
                t += 1
            tau = t
            break
        t += 1
    if tau < 0:
        if best_tau >= tau_min and best < 0.28:
            tau = best_tau
        else:
            return None
    y0 = cmnd[tau - 1] if tau > 0 else cmnd[tau]
    y1 = cmnd[tau]
    y2 = cmnd[tau + 1] if tau < tau_max else cmnd[tau]
    den = 2 * (y0 - 2 * y1 + y2)
    shift = (y0 - y2) / den if den else 0.0
    ptau = tau + max(-1.0, min(1.0, shift))
    freq = sr / ptau
    conf = max(0.0, min(1.0, 1 - (cmnd[tau] or best)))
    if not (min_hz <= freq <= max_hz) or conf < 0.5:
        return None
    return {"freq": float(freq), "conf": float(conf), "tau": float(ptau)}


class Tracker:
    """Port of mdCore.tracker()."""

    def __init__(self):
        self.note = None
        self.notes: list[dict] = []

    def step(self, hz, r, t, conf):
        v = vel(r)
        voiced = bool(hz) and conf >= 0.5 and r > 0.008
        midi_f = hz_to_midi(hz) if voiced else None
        midi = int(math.floor(midi_f + 0.5)) if midi_f is not None else -1
        cur = self.note
        if cur:
            hold = voiced and abs(midi_f - cur["midiF"]) < 0.7
            if hold:
                cur["midiF"] = cur["midiF"] * 0.7 + midi_f * 0.3
                cur["midi"] = int(math.floor(cur["midiF"] + 0.5))
                cur["rmsMax"] = max(cur["rmsMax"], r)
                cur["vel"] = max(cur["vel"], v)
                cur["hz"] = cur["hz"] * 0.7 + hz * 0.3
                cur["end"] = t
                return None
            cur["dur"] = max(0.03, t - cur["onset"])
            cur["name"] = midi_to_name(cur["midi"])
            cur["dyn"] = dyn(cur["vel"])
            out = cur if cur["dur"] >= 0.05 else None
            if out:
                self.notes.append(out)
            self.note = None
            if voiced:
                self.note = {"midi": midi, "midiF": midi_f, "onset": t, "end": t, "vel": v, "rmsMax": r,
                             "hz": hz, "dur": 0, "name": "", "dyn": ""}
            return out
        if voiced:
            self.note = {"midi": midi, "midiF": midi_f, "onset": t, "end": t, "vel": v, "rmsMax": r,
                         "hz": hz, "dur": 0, "name": "", "dyn": ""}
        return None

    def flush(self, t):
        cur = self.note
        self.note = None
        if not cur:
            return None
        cur["dur"] = max(0.03, t - cur["onset"])
        cur["name"] = midi_to_name(cur["midi"])
        cur["dyn"] = dyn(cur["vel"])
        if cur["dur"] >= 0.05:
            self.notes.append(cur)
            return cur
        return None


def _vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n > 0:
        out.insert(0, (n & 0x7F) | 0x80)
        n >>= 7
    return bytes(out)


def write_mid(notes) -> bytes:
    """Port of mdCore.writeMid(notes)."""
    ppq, tempo = 480, 500000
    tpm = lambda sec: max(0, int(math.floor(float(sec or 0) * ppq * 1e6 / tempo + 0.5)))
    ev = [(0, bytes([0xFF, 0x51, 0x03, (tempo >> 16) & 255, (tempo >> 8) & 255, tempo & 255])),
          (0, bytes([0xFF, 0x58, 0x04, 4, 2, 24, 8]))]
    for n in notes or []:
        m = max(0, min(127, int(math.floor(float(n["midi"]) + 0.5))))
        v = max(1, min(127, int(math.floor(float(n.get("vel") or 64) + 0.5))))
        ev.append((tpm(n.get("onset")), bytes([0x90, m, v])))
        ev.append((tpm(float(n.get("onset") or 0) + (n.get("dur") or 0.2)), bytes([0x80, m, 0])))
    ev.sort(key=lambda e: (e[0], e[1][0]))
    tr = bytearray()
    last = 0
    for t, b in ev:
        tr += _vlq(t - last) + b
        last = t
    tr += _vlq(0) + bytes([0xFF, 0x2F, 0x00])
    return (b"MThd" + (6).to_bytes(4, "big") + (0).to_bytes(2, "big") + (1).to_bytes(2, "big")
            + ppq.to_bytes(2, "big") + b"MTrk" + len(tr).to_bytes(4, "big") + bytes(tr))


def compact(notes, limit: int = 16) -> str:
    """Her note text: 'A4 mf · C5 f' (name + dynamics)."""
    return " \u00b7 ".join(f"{n['name']} {n['dyn']}" for n in (notes or [])[:limit])


def public_note(n: dict, t0: float | None = None) -> dict:
    """Note in her field names, onset relative to t0 when given, rounded for compact storage."""
    onset = float(n["onset"]) - (t0 or 0.0)
    return {
        "midi": int(n["midi"]), "name": n.get("name") or midi_to_name(n["midi"]),
        "onset": round(max(0.0, onset), 3), "dur": round(float(n.get("dur") or 0), 3),
        "vel": int(n["vel"]), "dyn": n.get("dyn") or dyn(n["vel"]),
        "hz": round(float(n.get("hz") or 0), 1),
    }


class LiveAnalyzer:
    """Per-speaker streaming analyser: feed 48 kHz mono int16 chunks; notes are timestamped on the audio clock."""

    SR = 48000

    def __init__(self):
        self.buf = np.zeros(0, dtype=np.float64)
        self.samples = 0            # samples consumed from the stream (audio clock)
        self.since_hop = 0
        self.tracker = Tracker()
        self.closed: list[dict] = []  # finished notes with absolute audio-clock seconds
        self.hop = int(self.SR * HOP_SECS)
        self.lock = threading.Lock()

    def _clock(self) -> float:
        return self.samples / self.SR

    def feed(self, mono48_i16: np.ndarray) -> None:
        x = np.asarray(mono48_i16, dtype=np.float64) / 32768.0
        with self.lock:
            self.buf = np.concatenate([self.buf, x])
            self.samples += x.size
            self.since_hop += x.size
            if self.buf.size > FRAME:
                self.buf = self.buf[-FRAME:]
            while self.since_hop >= self.hop:
                self.since_hop -= self.hop
                self._analyse(self._clock())

    def _analyse(self, t: float) -> None:
        if self.buf.size < FRAME // 2:
            return
        frame = self.buf
        r = rms(frame)
        hz, conf = 0, 0
        if r > 0.006:
            y = yin(frame, self.SR)
            if y:
                hz, conf = y["freq"], y["conf"]
        n = self.tracker.step(hz, r, t, conf)
        if n:
            self.closed.append(n)

    def take_between(self, t_start: float, t_end: float, flush: bool = True) -> list[dict]:
        """Notes overlapping [t_start, t_end] on the audio clock; closes an open note when flush."""
        with self.lock:
            if flush:
                n = self.tracker.flush(self._clock())
                if n:
                    self.closed.append(n)
            picked = [n for n in self.closed if n["end"] >= t_start - 0.05 and n["onset"] <= t_end + 0.05]
            self.closed = [n for n in self.closed if n["end"] > t_end + 0.05]
            return picked

    @property
    def clock(self) -> float:
        return self._clock()


def analyse_samples(x: np.ndarray, sr: int) -> list[dict]:
    """Offline: run her frame analysis over a whole signal (float -1..1)."""
    tr = Tracker()
    hop = int(sr * HOP_SECS)
    notes: list[dict] = []
    pos = 0
    n = x.size
    while pos < n:
        end = min(n, pos + hop)
        start = max(0, end - FRAME)
        frame = x[start:end]
        t = end / sr
        r = rms(frame)
        hz, conf = 0, 0
        if r > 0.006 and frame.size >= FRAME // 2:
            y = yin(frame, sr)
            if y:
                hz, conf = y["freq"], y["conf"]
        c = tr.step(hz, r, t, conf)
        if c:
            notes.append(c)
        pos = end
    c = tr.flush(n / sr)
    if c:
        notes.append(c)
    return notes


def analyse_file(path: str, ffmpeg: str) -> list[dict]:
    """Decode any audio file to 48 kHz mono and extract notes."""
    p = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-vn", "-f", "s16le", "-ac", "1", "-ar", "48000", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    x = np.frombuffer(p.stdout[: len(p.stdout) // 2 * 2], dtype="<i2").astype(np.float64) / 32768.0
    return analyse_samples(x, 48000)


def stereo48_to_mono(pcm: bytes) -> np.ndarray:
    a = np.frombuffer(pcm[: len(pcm) // 4 * 4], dtype="<i2").astype(np.int32)
    return a.reshape(-1, 2).mean(axis=1)
