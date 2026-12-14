"""Live voice receive. Each speaker's decoded PCM fans out to speech (Vosk) and MIDI workers in parallel.

py-cord 2.8 can receive voice (including Discord's DAVE end-to-end encryption). Its stock sinks are
not usable in 2.8.1 (the reader asks sinks for walk_children / __sink_listeners__ that they lack),
so this is a small self-contained sink that provides them.

Two modes:
  * OWNER_ID set  : audio from anyone but OWNER_ID is dropped the instant it arrives: never buffered,
                    never transcribed. Audio whose speaker is unknown is dropped too.
  * open mode (OWNER_ID unset): every human speaker is transcribed, each with their own streaming
                    recognizer, and each line carries the speaker's id and display name.
Bots are never transcribed. Only transcripts (text + loudness) are kept, never the raw audio.
"""
from __future__ import annotations

import asyncio
import json
import math
import queue
import threading
import time
from typing import Awaitable, Callable

import numpy as np
from discord.sinks import Sink

from . import midi as md

TextCallback = Callable[[str, dict], Awaitable[None]]
PartialCallback = Callable[[str, dict], Awaitable[None]]


def to_16k_mono(pcm48_stereo: bytes) -> bytes:
    """Discord PCM is 48 kHz, 16-bit, stereo. Vosk wants 16 kHz mono. Average L/R, then every 3 samples."""
    a = np.frombuffer(pcm48_stereo[: len(pcm48_stereo) // 4 * 4], dtype="<i2").astype(np.int32)
    mono = a.reshape(-1, 2).mean(axis=1)
    mono = mono[: len(mono) // 3 * 3].reshape(-1, 3).mean(axis=1)
    return mono.astype("<i2").tobytes()


def level_dbfs(mono16: bytes) -> float:
    a = np.frombuffer(mono16, dtype="<i2").astype(np.float64)
    if a.size == 0:
        return -96.0
    rms = math.sqrt(float(np.mean(a * a)))
    return round(20 * math.log10(max(rms, 1.0) / 32768.0), 1)


class _Stream:
    """One speaker: a queue of frames and a worker thread with its own streaming recognizer."""

    def __init__(self, sink: "OwnerSink", uid: int):
        self.sink = sink
        self.uid = uid
        self.name: str | None = None
        self.q: "queue.Queue[bytes | None]" = queue.Queue()
        self.last_audio = time.monotonic()
        self.midi = md.LiveAnalyzer() if sink.midi_enabled else None
        self.utt_start: float | None = None  # audio-clock second where the current utterance began
        self.clock = 0.0  # seconds of this speaker's audio seen by the speech worker (same clock as MIDI's)
        # Text and MIDI run side by side: write() hands the SAME decoded frame to both queues at once and
        # each has its own worker thread, so neither ever waits on the other.
        self.mq: "queue.Queue[bytes | None] | None" = queue.Queue() if self.midi is not None else None
        self._thread = threading.Thread(target=self._run, name=f"oroboro-stt-{uid}", daemon=True)
        self._thread.start()
        if self.mq is not None:
            self._mthread = threading.Thread(target=self._run_midi, name=f"oroboro-midi-{uid}", daemon=True)
            self._mthread.start()

    def put(self, pcm: bytes | None) -> None:
        """Fan one frame out to both workers (text + MIDI) at the same moment."""
        self.q.put(pcm)
        if self.mq is not None:
            self.mq.put(pcm)

    def _run_midi(self) -> None:
        s = self.sink
        while not s._stop.is_set():
            try:
                pcm = self.mq.get(timeout=0.5)
            except queue.Empty:
                continue
            if pcm is None:
                break
            frames = [pcm]
            while len(frames) < 10:
                try:
                    nxt = self.mq.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self.mq.put(None)
                    break
                frames.append(nxt)
            try:
                self.midi.feed(md.stereo48_to_mono(b"".join(frames)))
            except Exception:
                s.stats["midi_errors"] = s.stats.get("midi_errors", 0) + 1

    def info(self) -> dict:
        return {"speaker_id": self.uid, "speaker_name": self.name or str(self.uid)}

    def _run(self) -> None:
        s = self.sink
        try:
            rec = s.engine.new_recognizer()
        except Exception:
            s.stats["errors"] += 1
            return
        levels: list[float] = []
        samples = 0
        last = time.monotonic()
        last_partial = 0.0
        last_partial_text = ""
        pending = False

        def finish(result_json: str) -> None:
            nonlocal levels, pending, last_partial_text, samples
            notes = None
            if self.midi is not None:
                try:
                    t0 = self.utt_start if self.utt_start is not None else 0.0
                    t1 = self.clock
                    mclock = self.midi.clock  # the MIDI worker's own progress on the same frames (no waiting)
                    notes = [md.public_note(n, t0) for n in
                             self.midi.take_between(t0, min(t1, mclock), flush=mclock <= t1 + 0.1)]
                except Exception:
                    notes = None
                self.utt_start = None
            s._emit(self, json.loads(result_json).get("text", ""), levels, samples, notes)
            levels, pending, last_partial_text, samples = [], False, "", 0

        try:
            while not s._stop.is_set():
                try:
                    pcm = self.q.get(timeout=0.2)
                except queue.Empty:
                    if pending and time.monotonic() - last > s.silence_flush:
                        finish(rec.FinalResult())
                    continue
                if pcm is None:
                    break
                frames = [pcm]
                while len(frames) < 10:  # ~200 ms per batch: fewer, bigger calls = less CPU
                    try:
                        nxt = self.q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        break
                    frames.append(nxt)
                raw = b"".join(frames)
                if not pending:
                    self.utt_start = self.clock
                self.clock += (len(raw) // 4) / 48000.0  # 48 kHz stereo int16 = 4 bytes per sample frame
                mono = to_16k_mono(raw)
                if not mono:
                    continue
                levels.append(level_dbfs(mono))
                samples += len(mono) // 2
                last, pending = time.monotonic(), True
                if rec.AcceptWaveform(mono):
                    finish(rec.Result())
                elif s.on_partial and time.monotonic() - last_partial >= s.partial_every:
                    last_partial = time.monotonic()
                    p = json.loads(rec.PartialResult()).get("partial", "").strip()
                    if p and p != last_partial_text:
                        last_partial_text = p
                        asyncio.run_coroutine_threadsafe(s.on_partial(p, self.info()), s.loop)
            if pending:
                finish(rec.FinalResult())
        except Exception:
            s.stats["errors"] += 1
        finally:
            s.engine.release()


class OwnerSink(Sink):
    # attributes the py-cord 2.8 reader looks for on any sink
    __sink_listeners__: list = []
    IDLE_STREAM_SECS = 120  # open mode: free a speaker's recognizer after this long silent

    def walk_children(self):
        return iter(())

    # py-cord 2.8.1's PacketDecoder / PacketRouter call these on every sink (its Sink base class lacks them)
    def is_opus(self) -> bool:
        return False  # we want decoded PCM, not raw Opus

    def init(self, vc) -> None:
        self.vc = vc  # 2.8.1's AudioReader never binds the sink to the VoiceClient; sink.client must not be None

    def __init__(self, owner_id: int | None, engine, loop: asyncio.AbstractEventLoop, on_text: TextCallback,
                 silence_flush: float = 0.8, on_partial: PartialCallback | None = None,
                 partial_every: float = 1.0, midi_enabled: bool = True):
        super().__init__()
        self.owner_id = owner_id          # None = open mode
        self.engine = engine
        self.loop = loop
        self.on_text = on_text
        self.silence_flush = silence_flush
        self.on_partial = on_partial
        self.partial_every = partial_every
        self.midi_enabled = midi_enabled
        self.stats = {"owner_frames": 0, "other_frames_dropped": 0, "unknown_dropped": 0, "bot_dropped": 0,
                      "lines": 0, "errors": 0}
        self.streams: dict[int, _Stream] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._janitor = threading.Thread(target=self._sweep, name="oroboro-stt-janitor", daemon=True)
        self._janitor.start()

    # called from py-cord's packet-router thread for every decoded 20 ms frame
    def write(self, data, user):  # noqa: D401
        try:
            self._write(data, user)
        except Exception:  # one odd frame must never take the receiver (and the recording) down
            self.stats["errors"] += 1

    def _write(self, data, user):
        uid = getattr(user, "id", user)
        if uid is None:  # speaking event may have mapped the SSRC since the packet was queued
            ssrc = getattr(getattr(data, "packet", None), "ssrc", None)
            uid = (getattr(self.vc, "_ssrc_to_id", None) or {}).get(ssrc)
            if uid is not None:
                user = getattr(self.vc.guild, "get_member", lambda i: None)(uid) or user
        if uid is None:
            self.stats["unknown_dropped"] += 1
            return
        if getattr(user, "bot", False):
            self.stats["bot_dropped"] += 1
            return
        if self.owner_id is not None and uid != self.owner_id:
            self.stats["other_frames_dropped"] += 1
            return
        pcm = getattr(data, "pcm", data)
        if not pcm:
            return
        self.stats["owner_frames"] += 1
        with self._lock:
            st = self.streams.get(uid)
            if st is None:
                st = self.streams[uid] = _Stream(self, uid)
        name = getattr(user, "display_name", None) or getattr(user, "name", None)
        if name:
            st.name = name
        st.last_audio = time.monotonic()
        st.put(pcm)  # same frame -> speech worker AND MIDI worker, in parallel

    def set_name(self, uid: int, name: str) -> None:
        st = self.streams.get(uid)
        if st is not None and name:
            st.name = name

    def _sweep(self) -> None:
        while not self._stop.wait(15):
            now = time.monotonic()
            with self._lock:
                for uid, st in list(self.streams.items()):
                    if len(self.streams) > 1 and now - st.last_audio > self.IDLE_STREAM_SECS and st.q.empty():
                        st.put(None)
                        del self.streams[uid]

    def cleanup(self):
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for st in self.streams.values():
                st.put(None)

    def _emit(self, stream: _Stream, text: str, levels: list[float], samples: int, notes=None) -> None:
        text = (text or "").strip()
        info = stream.info()
        if not text:
            asyncio.run_coroutine_threadsafe(self.on_text("", info), self.loop)  # lets the poster clear a stale live line
            return
        meta = {
            **info,
            "level_db": round(sum(levels) / len(levels), 1) if levels else None,
            "peak_db": max(levels) if levels else None,
            "secs": round(samples / 16000, 1),
            "stt": "vosk-small-en-us",
        }
        if notes is not None:
            meta["midi"] = {"notes": notes, "summary": md.compact(notes), "count": len(notes)}
        self.stats["lines"] += 1
        asyncio.run_coroutine_threadsafe(self.on_text(text, meta), self.loop)
