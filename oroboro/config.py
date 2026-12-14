"""Configuration. Everything comes from environment variables; nothing is hard-coded.

Required : DISCORD_TOKEN
Optional : OWNER_ID (unset = open mode: anyone may use the bot and every human speaker is transcribed),
           GUILD_ID, TRANSCRIPT_CHANNEL_ID, DATA_DIR, plus the tuning knobs below (see .env.example).
Blank values (for example an env var left empty in a hosting dashboard) count as unset.
"""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

try:  # .env is a convenience for local runs only; hosts inject real env vars.
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # python-dotenv is optional
    pass


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


log = logging.getLogger("oroboro.config")


def _int(name: str, strict: bool = False) -> int | None:
    """Discord IDs. Blank = unset. A bad optional value is ignored (logged), never a crash."""
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    if not raw:
        return None
    digits = raw[2:] if raw[:2] in ("<@", "<#") else raw
    digits = digits.lstrip("@&!#").rstrip(">")
    if digits.isdigit():
        return int(digits)
    if strict:
        sys.exit(f"{name} must be a number, got {raw!r}")
    log.warning("%s is not a Discord ID (%r); treating it as unset", name, raw)
    return None


def _float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        log.warning("%s is not a number (%r); using default %s", name, raw, default)
        return default


@dataclass(frozen=True)
class Config:
    token: str
    owner_id: int | None   # None = open mode
    guild_id: int | None
    transcript_channel_id: int | None  # where transcript lines are posted (optional)
    data_dir: Path
    model_dir: Path
    model_url: str
    prefix: str
    backup_hours: float      # 0 turns DM backups off
    auto_follow: bool        # join/leave voice together with the owner
    leave_other_guilds: bool # leave any guild that is not GUILD_ID
    self_post_enabled: bool  # FUTURE HOOK, default off; no self-posting behaviour is built yet
    port: int | None         # set by Render for web services -> health endpoint
    silence_flush: float     # seconds of quiet that close a spoken line (live latency after a pause)
    live_partials: bool      # show in-progress words by editing one live message
    midi_enabled: bool       # MIDI transcriber (pitch + loudness) alongside speech, default on
    midi_in_transcript: bool # add a compact note summary to posted transcript lines, default off
    live_edit_seconds: float # minimum seconds between edits of that message (rate-limit friendly)
    stt_idle_unload_min: float  # free the speech model after this many idle minutes (0 = keep)
    highlight_loops: bool = True  # mark lines that echo her earlier phrases / rhythms / motifs (↺ N)

    @property
    def nexus_path(self) -> Path:
        return self.data_dir / "nexus.jsonl"

    @property
    def legacy_json_path(self) -> Path:
        return self.data_dir / "oroboro_chronicles.json"


DEFAULT_MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-en-us-daanzu-20200905-lgraph.zip"


def load() -> Config:
    token = (os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
    owner_id = _int("OWNER_ID")
    if not token:
        sys.exit("Set DISCORD_TOKEN (Discord Developer Portal -> Bot -> Reset Token).")
    if owner_id is None:
        print("[config] OWNER_ID not set: running in open mode (anyone may use the bot; every human speaker is transcribed).", flush=True)
    guild_id = _int("GUILD_ID")
    data_dir = Path((os.getenv("DATA_DIR") or "").strip() or "data").resolve()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:  # e.g. DATA_DIR points somewhere not writable: fall back, never crash
        log.warning("DATA_DIR %s is not writable (%s); using ./data", data_dir, e)
        data_dir = Path("data").resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
    model_dir = Path((os.getenv("MODEL_DIR") or "").strip() or Path(__file__).resolve().parent.parent / "models").resolve()
    return Config(
        token=token,
        owner_id=owner_id,
        guild_id=guild_id,
        transcript_channel_id=_int("TRANSCRIPT_CHANNEL_ID"),
        data_dir=data_dir,
        model_dir=model_dir,
        model_url=(os.getenv("VOSK_MODEL_URL") or DEFAULT_MODEL_URL).strip(),
        prefix=(os.getenv("COMMAND_PREFIX") or "").strip() or "!",
        backup_hours=_float("BACKUP_HOURS", 6.0),
        auto_follow=_flag("AUTO_FOLLOW", False),
        leave_other_guilds=_flag("LEAVE_OTHER_GUILDS", guild_id is not None),
        self_post_enabled=_flag("SELF_POST_ENABLED", False),
        port=_int("PORT"),
        silence_flush=_float("SILENCE_FLUSH", 0.8),
        live_partials=_flag("LIVE_PARTIALS", True),
        midi_enabled=_flag("MIDI_ENABLED", True),
        midi_in_transcript=_flag("MIDI_IN_TRANSCRIPT", False),
        live_edit_seconds=max(1.0, _float("LIVE_EDIT_SECONDS", 1.5)),
        stt_idle_unload_min=_float("STT_IDLE_UNLOAD_MIN", 10.0),
        highlight_loops=_flag("HIGHLIGHT_LOOPS", True),
    )
