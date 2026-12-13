# Oroboro Discord Bot — Your System Only

This bot is built exclusively around your Oroboro system (Transcriber + Dictator + Nexus).  
It hangs out with you in text and voice channels, stores everything you say, and transcribes speech into the chronicles.

## What it does
- **Text**: Every message from you is automatically added to the Transcriber chronicles.
- **Voice**: Join your voice channel. Transcribe attached audio files or short segments. (Full continuous live transcription requires a voice-receive extension — see notes below.)
- **Recall**: `!recall keyword` pulls matching entries from your system.
- **Status**: `!status` shows how many entries are stored.
- Everything is saved locally in `oroboro_chronicles.json` — your system, no external cloud.

## Setup (one time)

1. Create a Discord Application & Bot  
   → https://discord.com/developers/applications  
   → New Application → Bot → Reset Token → copy the token.

2. Enable privileged intents  
   → Bot tab → turn on **Message Content Intent** and **Server Members Intent** (optional).

3. Invite the bot  
   → OAuth2 → URL Generator → scopes: `bot` + `applications.commands`  
   → Permissions: Send Messages, Read Message History, Connect, Speak, Use Voice Activity.  
   → Open the generated URL and add it to your server.

4. Host it (phone-friendly options below)

## Phone-only hosting
Since you're on your phone, use a free web-based host that pulls from GitHub:

- **FreeGameHost** (https://freegamehost.xyz) — free Python Discord bot hosting, no card, GitHub or file upload, mobile panel.
- **Bot-Hosting.net** — free tier, GitHub deploy, renew every few days.
- **Render** or **Railway** — connect the repo, set DISCORD_BOT_TOKEN as env var, use Background Worker.

Set the start command to: `python oroboro_discord_bot.py`

Add environment variable: `DISCORD_BOT_TOKEN=your_token`

## Commands
| Command              | What it does                                      |
|----------------------|---------------------------------------------------|
| `!join`              | Bot joins your current voice channel              |
| `!leave`             | Bot leaves voice                                  |
| `!listen 15`         | Listens for N seconds (basic)                     |
| `!transcribe_file`   | Reply to or attach an audio file → transcribes & archives |
| `!recall [keyword]`  | Shows recent or matching chronicles               |
| `!status`            | System status                                     |

## Continuous Voice Transcription Notes
Full real-time capture of Discord voice packets is not in the base `discord.py` library.  
For true continuous listening + transcription while you talk in voice:

- Use the `discord-ext-voice-recv` extension, or
- Switch to Pycord (which has built-in sinks), or
- Use one of the open-source voice-recording stacks that feed Faster-Whisper locally.

The core Oroboro Dictator + Transcriber classes are already written so you can drop any audio buffer or WAV into `dictator.transcribe_audio_file()` and it will archive the result.

## Privacy
This bot is meant to run on your machine or a private host. All transcripts stay in the local JSON file.  
Set `OWNER_ID` in the script to your Discord user ID so it only responds to you.

Your system. Your chronicles. Nothing else.
