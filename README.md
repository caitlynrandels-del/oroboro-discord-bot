# Oroboro Discord Bot — Your System Only

A Discord bot that is **only Caitlyn's Oroboro system** (Transcriber + Dictator + Nexus, with Levy and Genesis, as defined in [oroboro-relay](https://github.com/caitlynrandels-del/oroboro-relay) `oroboro-core.js`).
It sits in your voice channel, **transcribes what you say live, locally**, appends every transcript to its own append-only store (the Nexus), and posts the transcript to Discord as plain lines.

Speculative modeling only. Not medical, legal, or operational advice.

## What it does (and doesn't)

- **Live voice transcription of you only.** Your audio is streamed into a local Vosk recognizer while you talk. When you pause, the finished line is saved to the Nexus and posted as a transcript line: `[Dec 13 8:47 PM PT] Name: what you said`. Each utterance is posted once, as its own message, and never edited. Nothing is shown while you're mid-sentence.
- **Your text messages** are logged to the Nexus silently.
- **Voice messages and audio files you post** (record one from the Discord mobile app) are transcribed locally and posted the same way. This also works when live voice is unavailable on a host.
- **It never talks back.** No replies, no acknowledgements, no commentary, no TTS. The only things it posts are transcript lines. Command answers go to your DMs or are a reaction on your command message. The future self-posting hook (`SELF_POST_ENABLED`) is off and has no behavior yet.
- **Nothing leaves the box.** Speech-to-text is local (Vosk). No outside LLM or AI/speech API. The only network traffic is Discord, plus a one-time download of the speech model if it isn't baked in.

### Two modes: owner-only, or open
`DISCORD_TOKEN` is the only required setting. `OWNER_ID`, `GUILD_ID` and `TRANSCRIPT_CHANNEL_ID` are optional, and a blank value counts as unset.

**`OWNER_ID` set: owner-only mode (as before)**
- Every command and every listener ignores everyone except `OWNER_ID` (strangers get no reply at all).
- Only **your** audio is transcribed. Other people's audio is dropped on arrival: never buffered, never transcribed, never stored. Audio from an unidentified speaker is dropped too.
- DMs: only yours are read. Transcript lines look like `[time] text`.

**`OWNER_ID` unset or blank: open mode (the default on Render if you leave it empty)**
- Anyone can run the commands. Command acknowledgements go to the person who ran them (a reaction, or a DM if the reaction fails). `!status` and `!export` DM that person.
- Every **human** speaker in the voice channel is transcribed, each with their own recognizer. Lines are labelled with the speaker: `[time] Name: text`. The speaker's ID and display name are stored in the Nexus (`speaker_id`, `speaker`).
- Bots are never transcribed, and audio from an unidentified speaker is dropped.
- Everyone's text messages and voice messages are logged/transcribed.
- Anyone who can run `!export` can download the whole log, and anyone can change the transcript channel with `!transcripts`. Only leave it open if that's acceptable.
- The automatic DM backups and restore only run in owner mode (they need a known owner to DM). Use `!export` to save the log yourself.

Both modes: if `GUILD_ID` is set, the bot ignores other servers and leaves any server that isn't `GUILD_ID`. If `GUILD_ID` is unset, it stays in every server it is invited to.
- Transcript posts use "no mentions" so spoken words can never ping anyone.
- Keep **Public Bot** off in the Developer Portal so nobody else can invite it.

## Commands (owner only when OWNER_ID is set; anyone in open mode)

| Command | What it does |
|---|---|
| `!join` | Join the voice channel you're in and start transcribing you. Reacts 👂 (or ❌ if you're not in voice). |
| `!leave` | Stop and leave. The bot also leaves on its own when you leave voice. |
| `!status` | DMs you counts: chronicles, lexicon, Levy weight, Nexus lines, backup position, speech model, live-voice stats, transcript channel, last post error. |
| `!export` | DMs you the whole Nexus log as gzip JSONL (split into parts if large). |
| `!loops` / `!themes` | DMs you her top recurring phrases, theme clusters, rhythms and MIDI motifs, with jump links. |
| `!transcripts here` / `#channel` / `<id>` / `reset` | Choose where transcript lines are posted (stored in the Nexus, so it survives restarts). |

**Transcript channel, in order:** `!transcripts` choice, then `TRANSCRIPT_CHANNEL_ID`, then the channel where you ran `!join` (or, with `AUTO_FOLLOW`, the voice channel's own text chat).

## How it's built

| File | Role |
|---|---|
| `oroboro_discord_bot.py` | Discord glue: owner lock, commands, listeners, DM backup/restore. |
| `oroboro/core.py` | Nexus, Transcriber, Dictator, Levy, Genesis. Pipeline: Dictator → Transcriber → Levy → Nexus → Genesis mirror. |
| `oroboro/voice.py` | Owner-only live sink: 48 kHz stereo → 16 kHz mono → streaming recognizer, one final line per utterance. |
| `oroboro/stt.py` | Vosk engine (lazy load, idle unload), ffmpeg decode for files. |
| `oroboro/poster.py` | Transcript feed: batching, 2000-char splitting, one message per line, never edited, separate loop notes, rate-limit gaps. |
| `oroboro/backup.py` | Off-site persistence through your own DMs. |
| `oroboro/health.py` | Tiny `/health` endpoint (only when the host sets `PORT`). |
| `oroboro/config.py` | Environment-only configuration. |

Nexus definitions follow the canonical `oroboro-core.js`: Nexus = registry + persistent archive + telemetry; Transcriber = chronicles, lexicon, critical flag (same trigger words); Dictator finalizes speech into the Transcriber; Levy weights every record (critical 10, otherwise 1); Genesis is the origin ("I am the OG avatar") that all history mirrors back to. Nothing is capped; the archive only grows.

### Voice stack and why
- **Receive:** **py-cord 2.8.1** (`discord.sinks`) with Discord's DAVE end-to-end voice encryption handled (`davey`). `discord-ext-voice-recv` does not decrypt DAVE, so it can't read current Discord voice. py-cord's built-in sinks are unusable in 2.8.1, so `OwnerSink` is a small custom sink that streams frames live (it does not wait for a recording to stop).
- **Transcription:** **Vosk, English model vosk-model-en-us-daanzu-20200905-lgraph** (the small model can still be chosen with `VOSK_MODEL_URL`). Streaming, CPU only, see the model comparison in the update report on a full modern core. faster-whisper tiny isn't streaming and needs more RAM. **Google's speech API is not used.**
- **Honest status:** py-cord marks voice receive as work in progress after DAVE, and it can only be proven against real Discord. The Vosk, sink, poster, Nexus, backup and owner-lock code were tested locally with simulated audio. If live receive misbehaves on your first try, `!status` shows frame counts, and **voice messages still work**.

### Persistence
The Nexus is `DATA_DIR/nexus.jsonl`: one JSON record per line, appended only, never rewritten. On first start it also imports an old `oroboro_chronicles.json` placed in `DATA_DIR`.

| Host | Disk | What to do |
|---|---|---|
| Render **free** web service | Wiped on every redeploy, restart and sleep | Rely on DM backups (below). Set `BACKUP_HOURS=1`. |
| Render paid + persistent disk | Kept | Mount a disk at `/data`. |
| Bot-Hosting.net free | Panel storage (512 MB), hourly host backups per their docs | Normally persists; DM backups still protect you. |
| Others | Check | Assume wiped unless they say otherwise. |

**DM backups:** every `BACKUP_HOURS` (default 6) the bot DMs *you* new Nexus lines as `oroboro-nexus-<start>-<end>.jsonl.gz` files. On a fresh disk it finds those files in your DMs and restores them automatically. Keep those DMs. `!export` sends the full log on demand.

## Deploy from your phone

### 1. Create the bot (mobile browser at https://discord.com/developers/applications)
1. New Application → name it → Create. Copy the **Application ID** (General Information).
2. **Bot** tab → turn **Public Bot OFF**. Under Privileged Gateway Intents turn on **Message Content Intent**. Leave Presence and Server Members off.
3. **Reset Token** → copy it. This is `DISCORD_TOKEN`. Paste it only into your host's secret/env-var field, never into GitHub.
4. Invite the bot with this link (put your Application ID in):
   `https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot&permissions=1117248`
   (permissions: View Channels, Send Messages, Add Reactions, Read Message History, Connect.) Pick your server.
5. Only needed for owner-only mode: in the Discord app: Settings → Advanced → **Developer Mode on**. Then profile → ⋯ → **Copy User ID** (= `OWNER_ID`). Long-press your server icon → **Copy Server ID** (= `GUILD_ID`). Long-press a text channel → **Copy Channel ID** (= `TRANSCRIPT_CHANNEL_ID`, optional).

### 2a. Host on Render (free web service)
1. In your phone browser open render.com → sign up with GitHub (it may ask for a card even on free).
2. New + → **Blueprint** → choose `caitlynrandels-del/oroboro-discord-bot` (after the PR is merged, or pick the PR branch) → apply. It reads `render.yaml` (Docker, free plan).
3. When asked, fill `DISCORD_TOKEN`. `OWNER_ID`, `GUILD_ID` and `TRANSCRIPT_CHANNEL_ID` can be left blank (blank = open mode, see above).
4. Wait for "Live". Copy the service URL (`https://….onrender.com`).
5. **Keep it awake:** a free web service sleeps after 15 minutes without web traffic, which disconnects the bot. In a mobile browser create a free monitor at UptimeRobot (or cron-job.org) hitting `<your URL>/health` every 5 minutes.

*Web Service vs Background Worker:* a Background Worker is the natural fit (no web port) but Render has no free workers; the free web service plus the `/health` endpoint and a pinger is the free path. Free instances have 750 hours a month, which covers one service running all month.

### 2b. Alternative: Bot-Hosting.net (free plan)
Create a Python bot deployment, point it at the GitHub repo (or upload the files), set the start command `python oroboro_discord_bot.py`, run `pip install -r requirements.txt`, and add the env vars in its panel. Their free plan needs a manual renewal every 4 days (from your phone), and offers 256 MB RAM and 25% of a CPU (their docs, Dec 2026): tight for the speech model. FreeGameHost: not verified. libopus is needed for live voice and I can't confirm it exists on those hosts. If it isn't there, the bot says so in a DM and voice messages still work.

### 3. Test
1. In your server: join a voice channel, then type `!join` in a text channel. You get 👂.
2. Say a sentence. A `[timestamp] …` line appears after you pause.
3. `!status` (answer arrives in DMs). Frames from you should climb while you talk.
4. Post a Discord voice message in the text channel: its transcript is posted.
5. `!export` and check your DMs for the .jsonl.gz file.
6. Ask a friend to say something in the same voice channel: nothing should appear.

## If a Render deploy fails
- The bot binds `/health` on `0.0.0.0:$PORT` before loading the speech model or logging in to Discord.
- A rejected token no longer crashes the process: the log says `[login] Discord rejected DISCORD_TOKEN`, and `/health` keeps answering. Fix the token in Render → Environment, then redeploy.
- Missing `OWNER_ID` is fine now. Earlier versions exited at startup when it was blank.
- Check the deploy log in Render (service → Logs / Events) for the first error line.

## Live voice and libopus
py-cord loads libopus lazily, so `discord.opus.is_loaded()` is False until the first decoder exists, even when libopus is installed. An earlier version checked that flag before listening and wrongly reported "libopus is not installed on this host". The bot now loads libopus itself before listening: `OPUS_LIB` if set, then the system lookup, then common library paths, then the libopus bundled in the `av` wheel (so it also works on a native Python host without apt). After the redeploy, type `!leave` then `!join` again.

## MIDI transcriber (from Oroboro World)
The bot reuses the MIDI transcriber from `oroboro-world-offline/index.html` (the `mdCore` pitch helpers and the "MIDI transcriber" block): YIN pitch + RMS loudness, pitch to MIDI note (`69 + 12*log2(hz/440)`), velocity from loudness, dynamics pp..ff, and the same note tracker. It runs alongside speech on each speaker's live voice and on voice messages and audio files. Each utterance's notes are stored in its Nexus entry under `meta.midi` (`notes` with `midi, name, onset, dur, vel, dyn, hz`, plus `summary` and `count`). Posted transcript lines stay the same unless `MIDI_IN_TRANSCRIPT=1`, which adds `[Notes: A4 mf · ...]`. `!export` also DMs a `oroboro-session.mid` file. `MIDI_ENABLED` (default on) turns it off.

## Voice E2EE (DAVE) receive fix
Discord now end-to-end encrypts voice (DAVE). py-cord 2.8.1 already joins the call's MLS group as a normal member, so the bot holds the same keys every other member's client holds, but its receive path decrypted in the wrong order and silently dropped every frame. `oroboro/davefix.py` patches that path at startup, following the fixes on py-cord master (PR #3159 / #3185): transport decrypt -> strip the RTP header extension by its real length -> DAVE-decrypt the Opus frame for that speaker -> Opus decode. Unencrypted frames during a transition pass through. A frame that can't be decrypted yet is skipped, not fed to Opus. An Opus error on one frame uses packet-loss concealment instead of stopping the receiver. No VPN or outside service is involved.

After `!join`, the host log (logger `oroboro.dave`) shows:
- `DAVE receive fix applied (py-cord 2.8.1, davey 0.2.1)`, at startup
- `DAVE session created (protocol v1, channel <id>); key package sent`
- `DAVE session ready (epoch <n>, protocol v1, members <k>, privacy code <code>)`
- `DAVE first decrypted frame from user <id> (ssrc <s>, <n> bytes, epoch <n>)`, once per speaker

`!status` shows a "Voice E2EE (DAVE)" line with counters. `DAVE_FIX=off` turns the patch off (stock py-cord). `DAVE_FIX=force` applies it on another py-cord version.

## Text and MIDI run in parallel
Each speaker's decoded audio frame is handed to two workers at the same moment: the speech recognizer (Vosk) and the MIDI tracker. Each has its own thread and queue, so neither ever waits on the other. Both count the same frames on the same audio clock, so each utterance's notes line up with its words.

## Loops & themes (`HIGHLIGHT_LOOPS`, on by default)
The bot learns her recurring material from the Nexus itself. There are no keyword lists, and nothing is capped:
- repeated phrases (word n-grams), weighted by rarity in her own speech and by Levy weight;
- word co-occurrence theme clusters;
- rhythm: syllables-per-word patterns, and a timing signature (length, syllable rate, gap);
- recurring MIDI interval motifs.

Each signal is scored against its own history. A line is marked only when its combined surprise beats the running mean + 0.5 sd of all earlier lines, so the bar adapts to the data. The transcript line itself always stays plain. When a line echoes earlier material, the bot posts a separate short note in the same channel right after it, naming the echoed phrase, how many times it came back, jump links to the earlier line(s), and the repeated melody if there is one. The link is stored in the Nexus as `meta.echo` (`phrase`, `refs` to earlier chronicle indices, `first`, `returns`, `z`, `motif`). Message links are stored as `{"type":"link"}` records, so the index rebuilds after a restart. `!loops` (or `!themes`) DMs a summary of the top phrases, theme clusters, rhythms and motifs, with jump links. `HIGHLIGHT_LOOPS=0` turns the follow-up notes off.

## Limits and risks
- **CPU is the constraint.** Vosk small needs roughly 0.13 CPU-seconds per second of speech on a modern full core. A 25% CPU slice should keep up; Render's free tier has a much smaller CPU share and may lag behind during long speech. Latency after you pause is about 1 second (0.8 s silence timer plus decode) on an adequate host.
- **RAM:** about 250 MB process total with the model loaded. Fine for 512 MB, tight for 256 MB. The model unloads after `STT_IDLE_UNLOAD_MIN` idle minutes.
- **Cold starts:** a sleeping free Render service takes about a minute to wake, and the bot reconnects once awake. Without a pinger it will miss your speech.
- **Live edits** are throttled to one per 1.5 s; Discord also rate-limits posts, so lines are batched and the library waits out any 429.
- **Model quality:** the small model is fast, not perfect; it has no punctuation. A larger Vosk model can be set with `VOSK_MODEL_URL` if RAM allows.
- The bot opens and decodes everyone's voice packets inside Discord's library before the owner check drops them. Nothing of theirs is kept.
- Rotate the token in the Developer Portal if it ever leaks. Never commit `.env`.
