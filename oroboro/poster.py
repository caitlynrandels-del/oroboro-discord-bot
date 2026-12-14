"""Posts the owner's transcripts to a Discord channel as plain lines: `[timestamp] text`.

This is the transcript feed, not self-posting: it never replies, comments or generates text. Each line
was already appended to the Nexus; this only mirrors it into the chosen channel.

* batches lines that arrive close together into one message (fewer API calls, rate-limit friendly);
* splits anything over Discord's 2000-character limit (at word boundaries when it can);
* sends with no mentions allowed, so spoken words can never ping anyone;
* discord.py/py-cord already sleeps and retries on 429s; we also keep a minimum gap between sends;
* LIVE: while she is speaking, one "live" message shows the in-progress words and is edited at most
  once every `edit_every` seconds (default 1.5 s); when she pauses it is edited into the final line,
  so each utterance is exactly one message and shows up as soon as she stops talking;
* a failed send is logged and shown in !status, never raised: the Nexus already has the text.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import discord

log = logging.getLogger("oroboro.poster")
LIMIT = 1900  # headroom under Discord's 2000-character message limit


def stamp(tz=None) -> str:
    return datetime.now(tz or timezone.utc).strftime("[%b %d %H:%M:%S %Z]")


def _notify(cb, msg) -> None:
    if cb is None:
        return
    try:
        cb(msg)
    except Exception as e:  # a link callback must never break posting
        log.debug("on_sent callback failed: %r", e)


def split_line(line: str, limit: int = LIMIT) -> list[str]:
    parts: list[str] = []
    while len(line) > limit:
        cut = line.rfind(" ", 0, limit)
        cut = cut if cut > limit // 2 else limit
        parts.append(line[:cut].rstrip())
        line = line[cut:].lstrip()
    parts.append(line)
    return parts


def pack(lines: list[str], limit: int = LIMIT) -> list[str]:
    """Greedy-pack lines into messages no longer than `limit`."""
    out: list[str] = []
    cur = ""
    for raw in lines:
        for piece in split_line(raw, limit):
            if cur and len(cur) + 1 + len(piece) > limit:
                out.append(cur)
                cur = piece
            else:
                cur = f"{cur}\n{piece}" if cur else piece
    if cur:
        out.append(cur)
    return out


class TranscriptPoster:
    def __init__(self, bot, allowed_guild, batch_seconds: float = 0.3, min_gap: float = 0.6,
                 edit_every: float = 1.5):
        self.bot = bot
        self.allowed_guild = allowed_guild  # callable(guild) -> bool, keeps posts inside the owner's server
        self.batch_seconds = batch_seconds
        self.min_gap = min_gap
        self.edit_every = edit_every
        self.live: dict[tuple, dict] = {}  # (channel id, speaker key) -> {"msg", "text", "sent_text", "at"}
        self._live_lock = asyncio.Lock()
        self.buf: dict[int, list[str]] = {}
        self.event = asyncio.Event()
        self.posted = 0
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None
        self.callbacks: dict[int, list] = {}  # channel id -> [(line start, on_sent)] waiting for their message

    def start(self) -> None:
        if self._task is None:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._run())
            self._live_task = loop.create_task(self._run_live())

    # -- live (partial) message
    def partial(self, channel_id: int | None, text: str, tz=None, key=None, label: str = "") -> None:
        if channel_id is None or not text:
            return
        k = (channel_id, key)
        st = self.live.setdefault(k, {"msg": None, "text": "", "sent_text": "", "at": 0.0})
        st["text"] = f"{stamp(tz)} {label}{text} \u2026"[:LIMIT]

    async def final(self, channel_id: int | None, text: str, tz=None, key=None, label: str = "",
                    on_sent=None) -> None:
        """A finished utterance. Turns that speaker's live message into the final line, or queues a normal line."""
        if channel_id is None:
            return
        line = f"{label}{text}" if text else ""
        async with self._live_lock:
            st = self.live.pop((channel_id, key), None)
            msg = st["msg"] if st else None
            if msg is not None:
                try:
                    if text:
                        full = f"{stamp(tz)} {line}"
                        await msg.edit(content=split_line(full)[0])
                        _notify(on_sent, msg)
                        if len(full) > LIMIT:
                            self.submit(channel_id, f"(cont.) {line[LIMIT - 40:]}", tz)
                    else:
                        await msg.delete()  # nothing intelligible: remove our own live line
                    self.posted += 1 if text else 0
                    return
                except Exception as e:
                    self.last_error = f"{type(e).__name__}"
                    log.warning("live finalize failed: %r", e)
        self.submit(channel_id, line, tz, on_sent=on_sent)

    async def _run_live(self) -> None:
        while True:
            await asyncio.sleep(0.4)
            now = asyncio.get_running_loop().time()
            for k, st in list(self.live.items()):
                cid = k[0]
                if st["text"] == st["sent_text"] or now - st["at"] < self.edit_every:
                    continue
                async with self._live_lock:
                    if self.live.get(k) is not st:
                        continue
                    try:
                        if st["msg"] is None:
                            ch = await self._resolve(cid)
                            st["msg"] = await ch.send(st["text"], allowed_mentions=discord.AllowedMentions.none())
                        else:
                            await st["msg"].edit(content=st["text"])
                        st["sent_text"], st["at"] = st["text"], now
                    except Exception as e:
                        self.last_error = f"{type(e).__name__}"
                        st["at"] = now
                        log.warning("live edit failed: %r", e)

    def submit(self, channel_id: int | None, text: str, tz=None, on_sent=None) -> None:
        """Queue a line. on_sent(message) is called once the message holding it exists (for jump links)."""
        if channel_id is None or not text:
            return
        line = f"{stamp(tz)} {text}"
        self.buf.setdefault(channel_id, []).append(line)
        if on_sent is not None:
            self.callbacks.setdefault(channel_id, []).append((split_line(line)[0][:300], on_sent))
        self.event.set()

    async def _resolve(self, channel_id: int):
        ch = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not self.allowed_guild(getattr(ch, "guild", None)):
            raise PermissionError("channel is outside the owner's server")
        return ch

    async def _run(self) -> None:
        while True:
            await self.event.wait()
            await asyncio.sleep(self.batch_seconds)  # let nearby lines join the same message
            self.event.clear()
            work, self.buf = self.buf, {}
            for cid, lines in work.items():
                try:
                    ch = await self._resolve(cid)
                except Exception as e:
                    self.last_error = f"channel {cid}: {type(e).__name__}"
                    log.warning("transcript channel unavailable: %r", e)
                    continue
                for chunk in pack(lines):
                    try:
                        sent = await ch.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                        waiting = self.callbacks.get(cid) or []
                        for item in [w for w in waiting if w[0] in chunk]:
                            waiting.remove(item)
                            _notify(item[1], sent)
                        self.posted += 1
                        self.last_error = None
                    except Exception as e:
                        self.last_error = f"{type(e).__name__}"
                        log.warning("transcript post failed: %r", e)
                    await asyncio.sleep(self.min_gap)
