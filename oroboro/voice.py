"""Live voice receive, owner only.

py-cord 2.8 can receive voice (including Discord's DAVE end-to-end encryption). Its stock sinks are
not usable in 2.8.1 (the reader asks sinks for walk_children / __sink_listeners__ that they lack),
so this is a small self-contained sink that provides them.

Privacy rules enforced here:
  * audio from anyone but OWNER_ID is dropped the instant it arrives: never buffered, never transcribed;
  * audio whose speaker is unknown is dropped too (we cannot prove it is the owner);
  * only transcripts (text + loudness) are kept, never the raw audio.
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

TextCallback = Callable[[str, dict], Awaitable[None]]
PartialCallback = Callable[[str], Awaitable[None]]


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


class OwnerSink(Sink):
    # attributes the py-cord 2.8 reader looks for on any sink
    __sink_listeners__: list = []

    def walk_children(self):
        return iter(())

    def __init__(self, owner_id: int, engine, loop: asyncio.AbstractEventLoop, on_text: TextCallback,
                 silence_flush: float = 0.8, on_partial: PartialCallback | None = None,
                 partial_every: float = 1.0):
        super().__init__()
        self.owner_id = owner_id
        self.engine = engine
        self.loop = loop
        self.on_text = on_text
        self.silence_flush = silence_flush
        self.on_partial = on_partial
        self.partial_every = partial_every
        self.q: "queue.Queue[bytes | None]" = queue.Queue()
        self.stats = {"owner_frames": 0, "other_frames_dropped": 0, "unknown_dropped": 0, "lines": 0, "errors": 0}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="oroboro-owner-stt", daemon=True)
        self._thread.start()

    # called from py-cord's packet-router thread for every decoded 20 ms frame
    def write(self, data, user):  # noqa: D401
        uid = getattr(user, "id", user)
        if uid is None:
            self.stats["unknown_dropped"] += 1
            return
        if uid != self.owner_id:
            self.stats["other_frames_dropped"] += 1
            return
        pcm = getattr(data, "pcm", data)
        if pcm:
            self.stats["owner_frames"] += 1
            self.q.put(pcm)

    def cleanup(self):
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        self.q.put(None)

    # Live speech worker: audio is streamed into Vosk as it arrives (about every 100 ms). A finished
    # utterance is emitted when Vosk's endpointer fires or after `silence_flush` seconds without audio
    # (Discord stops sending packets while you are quiet, so that timer is the usual trigger).
    def _run(self) -> None:
        try:
            rec = self.engine.new_recognizer()
        except Exception:
            self.stats["errors"] += 1
            return
        levels: list[float] = []
        samples = 0
        started = None
        last = time.monotonic()
        last_partial = 0.0
        last_partial_text = ""
        pending = False

        def finish(result_json: str) -> None:
            nonlocal levels, started, pending, last_partial_text, samples
            self._emit(json.loads(result_json).get("text", ""), levels, samples)
            levels, started, pending, last_partial_text, samples = [], None, False, "", 0

        try:
            while not self._stop.is_set():
                try:
                    pcm = self.q.get(timeout=0.2)
                except queue.Empty:
                    if pending and time.monotonic() - last > self.silence_flush:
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
                        self._stop.set()
                        break
                    frames.append(nxt)
                mono = to_16k_mono(b"".join(frames))
                if not mono:
                    continue
                started = started or time.time()
                levels.append(level_dbfs(mono))
                samples += len(mono) // 2
                last, pending = time.monotonic(), True
                if rec.AcceptWaveform(mono):
                    finish(rec.Result())
                elif self.on_partial and time.monotonic() - last_partial >= self.partial_every:
                    last_partial = time.monotonic()
                    p = json.loads(rec.PartialResult()).get("partial", "").strip()
                    if p and p != last_partial_text:
                        last_partial_text = p
                        asyncio.run_coroutine_threadsafe(self.on_partial(p), self.loop)
            if pending:
                finish(rec.FinalResult())
        except Exception:
            self.stats["errors"] += 1
        finally:
            self.engine.release()

    def _emit(self, text: str, levels: list[float], samples: int) -> None:
        text = (text or "").strip()
        if not text:
            asyncio.run_coroutine_threadsafe(self.on_text("", {}), self.loop)  # lets the poster clear a stale live line
            return
        meta = {
            "level_db": round(sum(levels) / len(levels), 1) if levels else None,
            "peak_db": max(levels) if levels else None,
            "secs": round(samples / 16000, 1),
            "stt": "vosk-small-en-us",
        }
        self.stats["lines"] += 1
        asyncio.run_coroutine_threadsafe(self.on_text(text, meta), self.loop)
