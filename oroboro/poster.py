"""Posts the owner's transcripts to a Discord channel as plain lines: `[timestamp] text`.

This is the transcript feed, not self-posting: it never replies, comments or generates text. Each line
was already appended to the Nexus; this only mirrors it into the chosen channel.

* batches lines that arrive close together into one message (fewer API calls, rate-limit friendly);
* splits anything over Discord's 2000-character limit (at word boundaries when it can);
* sends with no mentions allowed, so spoken words can never ping anyone;
* discord.py/py-cord already sleeps and retries on 429s; we also keep a minimum gap between sends;
* ONE UTTERANCE = ONE POST, sent once after the end of speech and NEVER edited (no live partials,
  no "edited" tag). Each queued line is its own message; a follow-up note (loop/theme connection) is
  queued right behind its line and goes out as its own separate message;
* a failed send is logged and shown in !status, never raised: the Nexus already has the text.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import discord

log = logging.getLogger("oroboro.poster")
LIMIT = 1900  # headroom under Discord's 2000-character message limit


_ABBR = {"PST": "PT", "PDT": "PT", "MST": "MT", "MDT": "MT", "CST": "CT", "CDT": "CT", "EST": "ET", "EDT": "ET",
         "AKST": "AKT", "AKDT": "AKT", "HST": "HT", "HDT": "HT"}


def stamp(tz=None) -> str:
    """Her local time, e.g. "[Dec 13 8:47 PM PT]" (zone from TIMEZONE / TRANSCRIPT_TZ, default Pacific)."""
    d = datetime.now(tz or timezone.utc)
    z = d.strftime("%Z") or "UTC"
    z = _ABBR.get(z, z)
    hour = d.hour % 12 or 12
    return f"[{d.strftime('%b')} {d.day} {hour}:{d.strftime('%M')} {d.strftime('%p')} {z}]"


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
        self.edit_every = edit_every  # kept for compatibility; nothing is edited any more
        self.buf: dict[int, list[dict]] = {}
        self.event = asyncio.Event()
        self.posted = 0
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    def partial(self, *a, **k) -> None:
        """Removed: live partials are no longer shown or edited. Kept only so old callers are harmless."""
        return None

    async def final(self, channel_id: int | None, text: str, tz=None, key=None, label: str = "",
                    on_sent=None, follow=None) -> None:
        """A finished utterance: posted once, as its own message, never edited."""
        if channel_id is None or not text:
            return  # nothing intelligible: nothing was posted, so nothing to clear
        self.submit(channel_id, f"{label}{text}", tz, on_sent=on_sent, follow=follow)

    def submit(self, channel_id: int | None, text: str, tz=None, on_sent=None, follow=None) -> None:
        """Queue a line as its own message. on_sent(message) runs once it exists (for jump links).
        follow() -> str | None runs after the line is posted; its text is posted as a separate message."""
        if channel_id is None or not text:
            return
        self.buf.setdefault(channel_id, []).append(
            {"line": f"{stamp(tz)} {text}", "on_sent": on_sent, "follow": follow})
        self.event.set()

    async def _resolve(self, channel_id: int):
        ch = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        if not self.allowed_guild(getattr(ch, "guild", None)):
            raise PermissionError("channel is outside the owner's server")
        return ch

    async def _post_pieces(self, ch, text: str, what: str):
        sent = None
        for piece in split_line(text):
            try:
                m = await ch.send(piece, allowed_mentions=discord.AllowedMentions.none())
                sent = sent or m
                self.posted += 1
                self.last_error = None
            except Exception as e:
                self.last_error = f"{type(e).__name__}"
                log.warning("%s post failed: %r", what, e)
            await asyncio.sleep(self.min_gap)
        return sent

    async def _run(self) -> None:
        while True:
            await self.event.wait()
            await asyncio.sleep(self.batch_seconds)
            self.event.clear()
            work, self.buf = self.buf, {}
            for cid, items in work.items():
                try:
                    ch = await self._resolve(cid)
                except Exception as e:
                    self.last_error = f"channel {cid}: {type(e).__name__}"
                    log.warning("transcript channel unavailable: %r", e)
                    continue
                for it in items:
                    sent = await self._post_pieces(ch, it["line"], "transcript")
                    if sent is not None and it["on_sent"] is not None:
                        _notify(it["on_sent"], sent)
                    if it["follow"] is not None:
                        note = None
                        try:
                            note = it["follow"]()
                            if asyncio.iscoroutine(note):
                                note = await note
                        except Exception as e:
                            log.warning("follow-up note failed: %r", e)
                        if note:
                            await self._post_pieces(ch, note, "follow-up")
