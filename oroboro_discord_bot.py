# Oroboro Discord Bot
# Only Caitlyn's system: Transcriber + Dictator + Nexus (+ Levy, Genesis).
# TRANSCRIPTION ONLY: it listens in voice, logs her text messages, transcribes her speech locally,
# appends every transcript to the Nexus AND posts it to Discord as a plain line "[timestamp] text".
# It never speaks, never replies, never comments. Control commands (join / leave / status / export /
# transcripts) answer the person who ran them by a reaction or a DM, never with a chat message.
#
# Config is environment-only (see .env.example): DISCORD_TOKEN is the only required variable.
# OWNER_ID set   -> owner-only mode: every command and listener ignores everyone except OWNER_ID.
# OWNER_ID unset -> open mode: anyone may use the commands, every human speaker in voice is
#                   transcribed and labelled "[time] Name: text". Bots are never transcribed.

import asyncio
import io
import logging
import os
import tempfile
from pathlib import Path

import discord
from discord.ext import commands

from oroboro import backup as bk
from oroboro import config as cfgmod
from oroboro.core import build_system
from oroboro.health import start_health_server
from oroboro import midi as md
from oroboro.stt import find_ffmpeg
from oroboro.poster import TranscriptPoster
from oroboro.opusload import ensure_opus
from oroboro.stt import VoskEngine, ensure_model
from oroboro.voice import OwnerSink
from oroboro import davefix
from oroboro import loops as lp

log = logging.getLogger("oroboro")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

cfg = cfgmod.load()
davefix.apply()  # DAVE (voice E2EE) receive: decrypt each speaker's frames as a member of the call

AUDIO_EXT = (".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".webm", ".mp4", ".mov")

# ---------- Oroboro Core System ----------
engine = VoskEngine(cfg.model_dir, cfg.model_url, cfg.stt_idle_unload_min)
transcriber, dictator, nexus, levy, genesis = build_system(cfg.nexus_path, cfg.legacy_json_path, engine)
backup_state = bk.BackupState(cfg.data_dir / "backup_state.json")

# ---------- Loops & themes (learned from the Nexus itself; see oroboro/loops.py) ----------
loop_index = lp.build_from_nexus(nexus) if cfg.highlight_loops else None


def _learn_loop(event, entry):
    """Every chronicle (voice, voice message, text) teaches the loop index, right after it is in the Nexus."""
    if event != "chronicle" or loop_index is None:
        return
    loop_index.add(len(transcriber.chronicles) - 1, str(entry.get("text", "")), entry.get("meta"),
                   entry.get("speaker_id") or entry.get("speaker"), entry.get("timestamp"), entry.get("weight") or 1.0)


nexus.subscribe(_learn_loop)


def loop_echo(text, meta, speaker) -> dict | None:
    """Does this new line echo earlier material strongly enough (adaptive bar)? Pure: changes nothing."""
    if loop_index is None or not text:
        return None
    try:
        from oroboro.core import utcnow
        return loop_index.echo_meta(loop_index.analyse(text, meta, speaker, utcnow()))
    except Exception as e:
        log.warning("loop analysis failed: %r", e)
        return None


def render_line(text, echo) -> str:
    return text  # transcript lines stay plain; a connection is posted as a separate follow-up note


def follow_note(echo, idx: int):
    """Callback run after this line is posted: the separate loop/theme note (HIGHLIGHT_LOOPS), or None."""
    if loop_index is None or not echo or not cfg.highlight_loops:
        return None

    def _note():
        try:
            return loop_index.note(echo)
        except Exception as e:
            log.warning("loop note failed: %r", e)
            return None
    return _note


def link_saver(idx: int):
    """Remember the Discord message a transcript line landed in, so later echoes can jump back to it."""
    def _cb(msg):
        url = getattr(msg, "jump_url", None)
        if url and loop_index is not None:
            loop_index.set_link(idx, url)
            nexus.append({"type": "link", "i": idx, "url": url})
    return _cb

# ---------- Discord Bot ----------
intents = discord.Intents.default()
intents.message_content = True   # privileged: enable in the Developer Portal
intents.voice_states = True
# Server Members intent is NOT needed: the owner is identified by ID only.

bot = commands.Bot(command_prefix=cfg.prefix, intents=intents, help_command=None)

OWNER_ID = cfg.owner_id
OPEN_MODE = OWNER_ID is None
sinks: dict = {}          # guild id -> OwnerSink
midi_session: list = []   # notes of this run, for the .mid file sent with !export
join_channels: dict = {}  # guild id -> default transcript channel id (where she ran !join / the voice channel's own chat)
runtime_target: int | None = None  # set by !transcripts, stored in the Nexus (survives restarts)
poster = TranscriptPoster(bot, lambda g: allowed_guild(g), edit_every=cfg.live_edit_seconds)
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo((os.getenv("TIMEZONE") or os.getenv("TRANSCRIPT_TZ") or "America/Los_Angeles").strip())
except Exception:
    TZ = None
_started = False


def load_runtime_target() -> None:
    global runtime_target
    for rec in nexus.replay():
        if rec.get("type") == "register" and rec.get("id") == "transcript_channel":
            runtime_target = (rec.get("data") or {}).get("channel_id")


def transcript_target(default_id: int | None) -> int | None:
    """Runtime !transcripts target > TRANSCRIPT_CHANNEL_ID > where she ran !join / the voice channel's chat."""
    return runtime_target or cfg.transcript_channel_id or default_id


def allowed_guild(guild) -> bool:
    return guild is None or cfg.guild_id is None or guild.id == cfg.guild_id


# ---------- access: owner-only when OWNER_ID is set, otherwise open to everyone ----------
def is_allowed(user) -> bool:
    if getattr(user, "bot", False):
        return False
    return OPEN_MODE or user.id == OWNER_ID


@bot.check
async def owner_only(ctx):
    return is_allowed(ctx.author) and allowed_guild(ctx.guild)


async def react(ctx, emoji):
    """Quiet acknowledgement: a reaction on her own command message."""
    try:
        await ctx.message.add_reaction(emoji)
    except Exception:
        pass


async def dm_owner(text: str):
    """Legacy name: DM the owner (owner mode only)."""
    if OWNER_ID is None:
        return
    try:
        await (await owner_dm()).send(text)
    except Exception as e:
        log.warning("could not DM owner: %s", e)


async def dm_user(user, text: str) -> bool:
    """Command answers go to the DMs of the person who ran the command, never to the channel."""
    try:
        await user.send(text)
        return True
    except Exception as e:
        log.warning("could not DM %s: %s", getattr(user, "id", "?"), e)
        return False


async def ack(ctx, emoji: str) -> None:
    """Quiet acknowledgement: a reaction on the command message; if that fails, a DM to the runner."""
    try:
        await ctx.message.add_reaction(emoji)
    except Exception:
        await dm_user(ctx.author, f"{emoji} {ctx.prefix}{ctx.command}")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, (commands.CheckFailure, commands.CommandNotFound)):
        return  # strangers (and typos) get no reply at all
    log.warning("command error: %r", error)
    await ack(ctx, "\u274C")


async def leave_foreign_guilds():
    if not (cfg.leave_other_guilds and cfg.guild_id):
        return
    for g in list(bot.guilds):
        if g.id != cfg.guild_id:
            log.info("leaving guild %s (not GUILD_ID)", g.id)
            await g.leave()


@bot.event
async def on_guild_join(guild):
    if cfg.leave_other_guilds and cfg.guild_id and guild.id != cfg.guild_id:
        await guild.leave()


@bot.event
async def on_ready():
    global _started
    print(f"Oroboro Dictator online as {bot.user}")
    print("System ready. Chronicling everything you say.")
    await leave_foreign_guilds()
    if _started:
        return
    _started = True
    load_runtime_target()
    poster.start()
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _prefetch_model)
    if OWNER_ID is not None:
        await restore_if_fresh()
    loop.create_task(_housekeeping())


def _prefetch_model():
    try:
        ensure_model(cfg.model_dir, cfg.model_url)
    except Exception as e:  # voice transcription just stays unavailable; text keeps working
        log.warning("speech model not ready: %s", e)


async def _housekeeping():
    ticks = 0
    interval = 120
    while True:
        await asyncio.sleep(interval)
        ticks += 1
        engine.maybe_unload()
        if OWNER_ID is not None and cfg.backup_hours and ticks * interval >= cfg.backup_hours * 3600:
            ticks = 0
            try:
                await backup_now()
            except Exception as e:
                log.warning("backup failed: %s", e)


# ---------- persistence: DM'd gzip segments of the Nexus ----------
async def owner_dm():
    user = bot.get_user(OWNER_ID) or await bot.fetch_user(OWNER_ID)
    return await user.create_dm()


async def backup_now(start=None) -> int:
    """DM any Nexus lines not yet backed up (or everything, if start=0). Returns lines sent."""
    start = backup_state.get() if start is None else start
    total = nexus.line_count()
    sent = 0
    if start >= total:
        return 0
    dm = await owner_dm()
    while start < total:
        blob, end = bk.make_segment(nexus, start, total)
        if not blob:
            break
        await dm.send(content=f"Oroboro Nexus backup, lines {start}-{end}",
                      file=discord.File(bk.as_file_bytes(blob), filename=bk.seg_name(start, end)))
        sent += end - start
        start = end
        backup_state.set(start)
    return sent


async def restore_if_fresh():
    """Fresh disk (only the genesis line)? Pull the segments back from the owner's DMs."""
    if any(True for r in nexus.replay() if r.get("type") == "chronicle") or nexus.line_count() > 1:
        return
    try:
        dm = await owner_dm()
        found = []
        async for m in dm.history(limit=None, oldest_first=True):
            if m.author.id != bot.user.id:
                continue
            for a in m.attachments:
                span = bk.parse_segment_name(a.filename)
                if span:
                    found.append((span[0], span[1], a))
        blobs = [(s, e, await a.read()) for s, e, a in found]
        lines = bk.merge_segments(blobs)
        if not lines:
            return
        nexus.path.rename(nexus.path.with_suffix(".jsonl.fresh"))
        with nexus.path.open("w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        nexus.metrics["records"] = len(lines)
        transcriber.load()
        genesis.reload()
        backup_state.set(len(lines))
        log.info("restored %d Nexus lines from DM backups", len(lines))
    except Exception as e:
        log.warning("restore skipped: %s", e)


# ---------- text ----------
def looks_like_audio(att: discord.Attachment) -> bool:
    return (att.content_type or "").startswith("audio/") or att.filename.lower().endswith(AUDIO_EXT)


async def transcribe_attachment(att: discord.Attachment, midi_out: list | None = None) -> str:
    suffix = Path(att.filename).suffix or ".ogg"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        path = tmp.name
    try:
        await att.save(path)
        if midi_out is not None and cfg.midi_enabled:
            try:
                notes = await asyncio.to_thread(md.analyse_file, path, find_ffmpeg())
                midi_out.extend(md.public_note(n) for n in notes)
            except Exception as e:
                log.warning("midi analysis failed: %s", e)
        return await asyncio.to_thread(dictator.transcribe_audio_file, path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@bot.event
async def on_message(message):
    if not is_allowed(message.author):
        return  # owner only when OWNER_ID is set; bots never (DMs included)
    if not allowed_guild(message.guild):
        return

    # Store every message from you (silently)
    if message.content.strip():
        transcriber.add_entry(message.content, source="text", speaker=message.author.display_name,
                              speaker_id=message.author.id)

    # Voice messages / audio files you post are transcribed locally, archived, and the transcript line
    # is posted like a live one. Nothing is said beyond the transcript itself.
    if not message.content.startswith(cfg.prefix):
        for att in message.attachments:
            if looks_like_audio(att):
                notes: list = []
                text = await transcribe_attachment(att, notes)
                meta = {"midi": {"notes": notes, "summary": md.compact(notes), "count": len(notes)}} if cfg.midi_enabled else None
                echo = loop_echo(text, meta, message.author.id)
                if echo:
                    meta = {**(meta or {}), "echo": echo}
                entry = dictator.process_and_store(text, source="voice-message", speaker=message.author.display_name,
                                                   meta=meta, speaker_id=message.author.id)
                if entry:
                    remember_notes(notes, message.author.id)
                    _i = len(transcriber.chronicles) - 1
                    poster.submit(transcript_target(message.channel.id),
                                  label_for(message.author.display_name) + entry["text"]
                                  + midi_suffix(notes), TZ, on_sent=link_saver(_i), follow=follow_note(echo, _i))
                else:
                    try:
                        await message.add_reaction("\u2754")
                    except Exception:
                        pass
                break

    await bot.process_commands(message)


# ---------- voice ----------
# FUTURE HOOK (disabled): self-posting.
# Caitlyn plans to have the bot post to Discord on its own later. cfg.self_post_enabled comes from
# SELF_POST_ENABLED and defaults to off. NO posting behaviour exists yet: nothing reads this flag
# except `!status`, which reports it. Build the feature behind this flag when it is time.


def midi_suffix(notes) -> str:
    """Optional compact note summary behind MIDI_IN_TRANSCRIPT (off by default)."""
    if cfg.midi_in_transcript and notes:
        return "  [Notes: " + md.compact(notes) + "]"
    return ""


def remember_notes(notes, speaker_id) -> None:
    for n in notes or []:
        midi_session.append({**n, "speaker_id": speaker_id, "at": len(midi_session)})


def label_for(name) -> str:
    """Open mode labels each line with the speaker; owner mode keeps plain lines."""
    return f"{name}: " if OPEN_MODE and name else ""


async def heard(guild_id, text, meta):
    """A finished spoken line: into the Nexus, then mirrored to Discord as a transcript line."""
    target = transcript_target(join_channels.get(guild_id))
    sid, sname = meta.get("speaker_id"), meta.get("speaker_name")
    if not text:
        return  # nothing intelligible: nothing is posted
        return
    echo = loop_echo(text, meta, sid)
    if echo:
        meta = {**meta, "echo": echo}  # the link to earlier entries is stored in the Nexus with the line
    entry = dictator.process_and_store(text, source="voice", speaker=sname or "Caitlyn", meta=meta,
                                       speaker_id=sid)  # Nexus first, immediately
    if entry:  # then the transcript line, as soon as the speaker pauses
        notes = (meta.get("midi") or {}).get("notes") or []
        remember_notes(notes, sid)
        _i = len(transcriber.chronicles) - 1
        await poster.final(target, entry["text"] + midi_suffix(notes), TZ, key=sid,
                           label=label_for(sname), on_sent=link_saver(_i), follow=follow_note(echo, _i))


async def heard_partial(guild_id, text, info):
    """Live partials are no longer posted: one utterance = one post, after the end of speech."""
    return


def start_listening(vc) -> str | None:
    """Returns None on success, or a short reason."""
    if vc.is_recording():
        return None
    loaded, how = ensure_opus()  # py-cord loads libopus lazily, so is_loaded() alone is not a real check
    if not loaded:
        return "libopus could not be loaded on this host"

    async def on_text(text, meta, _gid=vc.guild.id):
        await heard(_gid, text, meta)

    sink = OwnerSink(OWNER_ID, engine, asyncio.get_running_loop(), on_text, cfg.silence_flush,
                     on_partial=None,  # no live partials: the line is posted once, when the utterance ends
                     midi_enabled=cfg.midi_enabled)
    loop = asyncio.get_running_loop()
    gid = vc.guild.id

    def on_end(*a):  # py-cord 2.8.1 passes the error; newer py-cord passes the sink
        exc = a[0] if a and isinstance(a[0], BaseException) else None
        log.info("recording ended: %r", exc)
        if sinks.get(gid) is sink:  # not ended on purpose (stop_listening/restart pop the sink first)
            loop.call_soon_threadsafe(lambda: loop.create_task(restart_listening(gid, exc)))

    sink.init(vc)  # bind the sink to the voice client before py-cord's receiver asks for sink.client
    sinks[gid] = sink
    try:
        vc.start_recording(sink, on_end)
    except Exception as e:
        sinks.pop(gid, None)
        sink.stop()
        log.warning("start_recording failed: %r", e)
        return f"{type(e).__name__}"
    try:
        asyncio.get_running_loop().create_task(davefix.report_after_join(vc))
    except Exception:
        pass
    return None


_restarts: dict = {}


async def restart_listening(gid: int, why) -> None:
    """Recording ended without being asked to: start it again, with growing pauses so it can't busy-loop."""
    st = _restarts.setdefault(gid, {"n": 0, "last": 0.0, "busy": False})
    if st["busy"]:
        return
    now = asyncio.get_running_loop().time()
    if now - st["last"] > 60:
        st["n"] = 0
    delay = min(2 ** st["n"], 60)
    st["n"] += 1
    st["last"] = now
    st["busy"] = True
    log.warning("voice recording stopped unexpectedly (%r); restarting in %ss (attempt %d)", why, delay, st["n"])
    try:
        await asyncio.sleep(delay)
        guild = bot.get_guild(gid)
        vc = guild.voice_client if guild else None
        if vc is None or not vc.is_connected():
            return
        old = sinks.pop(gid, None)
        if old:
            old.stop()
        try:
            vc.stop_recording()
        except Exception:
            pass
        problem = start_listening(vc)
        if problem:
            log.warning("voice recording restart failed: %s", problem)
        else:
            log.info("voice recording restarted")
    finally:
        st["busy"] = False
    if sinks.get(gid) is None and (bot.get_guild(gid) and bot.get_guild(gid).voice_client):
        asyncio.get_running_loop().create_task(restart_listening(gid, "restart failed"))


def stop_listening(vc) -> None:
    sink = sinks.pop(vc.guild.id, None)  # pop first: the end-of-recording callback then knows this stop is on purpose
    try:
        vc.stop_recording()
    except Exception:
        pass
    if sink:
        sink.stop()


@bot.command()
async def join(ctx):
    """Join your current voice channel and start transcribing you. Reacts instead of replying."""
    if not ctx.guild or not ctx.author.voice:
        await ack(ctx, "\u274C")
        return
    channel = ctx.author.voice.channel
    join_channels[ctx.guild.id] = ctx.channel.id  # default transcript channel: where she ran !join
    try:
        if ctx.voice_client:
            await ctx.voice_client.move_to(channel)
        else:
            await channel.connect()
    except Exception as e:
        log.warning("could not join voice: %r", e)
        await ack(ctx, "\u274C")
        return
    problem = start_listening(ctx.voice_client)
    if problem:
        await dm_user(ctx.author, f"Joined voice, but live listening did not start ({problem}). "
                                  "Voice messages and audio files posted in chat are still transcribed.")
        await ack(ctx, "\u26A0\uFE0F")
    else:
        await ack(ctx, "\U0001F442")


@bot.command()
async def leave(ctx):
    if ctx.voice_client:
        stop_listening(ctx.voice_client)
        await ctx.voice_client.disconnect()
    await ack(ctx, "\U0001F44B")


@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot or not allowed_guild(member.guild):
        return
    vc = member.guild.voice_client
    if OPEN_MODE:
        # open mode: stay while any human is still in the bot's voice channel, leave when the last one goes
        if vc and before.channel is not None and vc.channel.id == before.channel.id and after.channel != before.channel:
            if not [m for m in vc.channel.members if not m.bot]:
                stop_listening(vc)
                await vc.disconnect()
    elif member.id != OWNER_ID:
        return
    elif vc and after.channel is None:  # you left voice: so do I
        stop_listening(vc)
        await vc.disconnect()
    if not OPEN_MODE and cfg.auto_follow and after.channel is not None and member.id == OWNER_ID:
        if vc is None:
            vc = await after.channel.connect()
        elif vc.channel.id != after.channel.id:
            await vc.move_to(after.channel)
        join_channels.setdefault(member.guild.id, after.channel.id)  # the voice channel's own chat
        start_listening(vc)


# ---------- control: status + export (answers go to your DMs) ----------
@bot.command()
async def status(ctx):
    sink = sinks.get(ctx.guild.id) if ctx.guild else None
    voice = "off"
    if sink:
        s = sink.stats
        voice = (f"on (frames transcribed {s['owner_frames']}, lines {s['lines']}, "
                 f"others dropped {s['other_frames_dropped']}, errors {s['errors']})")
    ok = await dm_user(ctx.author, 
        f"**Oroboro System Status**\n"
        f"Mode: {'open (anyone may use it)' if OPEN_MODE else 'owner only'}\n"
        f"Chronicles: {len(transcriber.chronicles)}\n"
        f"Lexicon entries: {len(transcriber.lexicon)}\n"
        f"Levy total weight: {levy.total_weight:g}\n"
        f"Nexus archive lines: {nexus.line_count()} (backed up to line {backup_state.get()})\n"
        f"Speech model: {'loaded' if engine.loaded() else 'idle'}\n"
        f"Live voice: {voice}\n"
        f"Transcript channel: {transcript_target(join_channels.get(ctx.guild.id) if ctx.guild else None)} "
        f"(posted {poster.posted}, last error {poster.last_error or 'none'})\n"
        f"Self-posting: {'flag on, but not built yet' if cfg.self_post_enabled else 'off'}\n"
        f"Voice E2EE (DAVE): {davefix.status()}\n"
        f"Loops: {(str(loop_index.marked) + ' echoes marked of ' + str(loop_index.n) + ' lines') if loop_index else 'off'}\n"
        f"Last entry: {transcriber.chronicles[-1]['text'][:80] if transcriber.chronicles else 'none'}"
    )
    await ack(ctx, "\u2705" if ok else "\u26A0\uFE0F")


@bot.command(name="transcripts")
async def transcripts_cmd(ctx, *, where: str = ""):
    """!transcripts here | #channel | <channel id> | reset  -> where transcript lines are posted."""
    global runtime_target
    where = where.strip().lower()
    if where in ("", "here"):
        target = ctx.channel.id
    elif where == "reset":
        target = None
    else:
        digits = "".join(ch for ch in where if ch.isdigit())
        if not digits:
            await ack(ctx, "\u274C")
            return
        target = int(digits)
        ch = ctx.guild.get_channel(target) if ctx.guild else None
        if ch is None:
            await ack(ctx, "\u274C")  # must be a channel in your server
            return
    runtime_target = target
    nexus.register("transcript_channel", channel_id=target)
    await ack(ctx, "\u2705")


@bot.command(name="export")
async def export_cmd(ctx):
    """DM the person who ran it the whole Nexus log (gzip JSONL, split into parts if large)."""
    total = nexus.line_count()
    start, sent, ok = 0, 0, True
    while start < total:
        blob, end = bk.make_segment(nexus, start, total)
        if not blob:
            break
        try:
            await ctx.author.send(content=f"Oroboro Nexus export, lines {start}-{end}",
                                  file=discord.File(bk.as_file_bytes(blob), filename=bk.seg_name(start, end)))
        except Exception as e:
            log.warning("export DM failed: %r", e)
            ok = False
            break
        sent += end - start
        start = end
    if OWNER_ID is not None and ok:
        backup_state.set(max(backup_state.get(), start))
    if cfg.midi_enabled and ok:
        try:
            notes = session_midi_notes()
            if notes:
                t0 = notes[0]["onset"]
                data = md.write_mid([{"midi": n["midi"], "onset": max(0.0, n["onset"] - t0), "dur": n["dur"] or 0.2,
                                      "vel": n["vel"]} for n in notes])
                await ctx.author.send(content=f"Oroboro MIDI export, {len(notes)} notes",
                                      file=discord.File(io.BytesIO(data), filename="oroboro-session.mid"))
        except Exception as e:
            log.warning("midi export failed: %r", e)
    await ack(ctx, ("\u2705" if sent else "\u2754") if ok else "\u274C")


@bot.command(name="loops", aliases=["themes"])
async def loops_cmd(ctx):
    """DM the person who ran it her top recurring phrases, theme clusters, rhythms and MIDI motifs."""
    if loop_index is None:
        await ack(ctx, "\u2754")
        return
    text = loop_index.summary()
    ok = True
    from oroboro.poster import pack
    for part in pack(text.split("\n")):
        ok = await dm_user(ctx.author, part) and ok
    await ack(ctx, "\u2705" if ok else "\u26A0\uFE0F")


def session_midi_notes() -> list:
    """All notes stored in the Nexus (voice + voice messages), in order, laid end to end on one timeline."""
    out: list = []
    t = 0.0
    for rec in nexus.replay():
        m = ((rec.get("meta") or {}).get("midi") or {}) if rec.get("type") == "chronicle" else {}
        notes = m.get("notes") or []
        if not notes:
            continue
        base = t
        end = 0.0
        for n in notes:
            onset = base + float(n.get("onset") or 0)
            out.append({**n, "onset": onset})
            end = max(end, float(n.get("onset") or 0) + float(n.get("dur") or 0.2))
        t = base + end + 0.25
    return out


# ---------- Run ----------
async def main():
    runner = None
    if cfg.port:  # Render web service: bind 0.0.0.0:$PORT before anything slow (model load, Discord login)
        runner = await start_health_server(cfg.port)
        print(f"[health] listening on 0.0.0.0:{cfg.port}", flush=True)
    delay = 15
    try:
        while True:
            try:
                async with bot:
                    await bot.start(cfg.token)
                break
            except discord.LoginFailure:
                # A wrong/revoked token can't fix itself. Keep /health up (so the host doesn't crash-loop
                # the deploy) and retry slowly in case the token is replaced by a restart.
                print("[login] Discord rejected DISCORD_TOKEN. Check the token in the host's environment "
                      "variables (Developer Portal -> Bot -> Reset Token). Retrying in 5 minutes.", flush=True)
                await asyncio.sleep(300)
            except Exception as e:
                print(f"[discord] connection problem: {type(e).__name__}: {e}. Retrying in {delay}s.", flush=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)
    finally:
        if runner:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
