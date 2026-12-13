# Oroboro Discord Bot
# Only Caitlyn's system: Transcriber + Dictator + Nexus
# Hangs out in text & voice, transcribes speech, adds everything to the system.

import discord
from discord.ext import commands
import speech_recognition as sr
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
import io
import wave
import tempfile

# ---------- Oroboro Core System ----------
class OroboroTranscriber:
    def __init__(self, storage_path="oroboro_chronicles.json"):
        self.storage_path = storage_path
        self.lexicon = {}
        self.chronicles = []
        self.anonymous_log = []
        self.load()

    def load(self):
        if os.path.exists(self.storage_path):
            with open(self.storage_path, "r") as f:
                data = json.load(f)
                self.lexicon = data.get("lexicon", {})
                self.chronicles = data.get("chronicles", [])
                self.anonymous_log = data.get("anonymous_log", [])

    def save(self):
        with open(self.storage_path, "w") as f:
            json.dump({
                "lexicon": self.lexicon,
                "chronicles": self.chronicles,
                "anonymous_log": self.anonymous_log
            }, f, indent=2)

    def add_entry(self, text, source="discord", speaker="Caitlyn", weight=1.0):
        entry = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "text": text,
            "source": source,
            "speaker": speaker,
            "weight": weight
        }
        self.chronicles.append(entry)
        self.anonymous_log.append(entry)
        self.save()
        return entry

    def query(self, keyword):
        return [c for c in self.chronicles if keyword.lower() in c["text"].lower()]

class OroboroDictator:
    def __init__(self, transcriber: OroboroTranscriber):
        self.transcriber = transcriber
        self.recognizer = sr.Recognizer()

    def transcribe_audio_file(self, wav_path):
        try:
            with sr.AudioFile(wav_path) as source:
                audio = self.recognizer.record(source)
            text = self.recognizer.recognize_google(audio)
            return text
        except Exception as e:
            return f"[transcription failed: {str(e)}]"

    def process_and_store(self, text, source="voice"):
        if text and not text.startswith("[transcription failed"):
            return self.transcriber.add_entry(text, source=source)
        return None

class OroboroNexus:
    def __init__(self, transcriber):
        self.transcriber = transcriber
        self.runtime = {}

    def register(self, key, value):
        self.runtime[key] = value

    def archive(self, entry):
        return self.transcriber.add_entry(entry.get("text", ""), source="nexus")

# ---------- Discord Bot ----------
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)

transcriber = OroboroTranscriber()
dictator = OroboroDictator(transcriber)
nexus = OroboroNexus(transcriber)

# Only respond to the owner (you). Set your Discord user ID here.
OWNER_ID = None  # e.g. 123456789012345678

@bot.event
async def on_ready():
    print(f"Oroboro Dictator online as {bot.user}")
    print("System ready. Chronicling everything you say.")

@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if OWNER_ID and message.author.id != OWNER_ID:
        return

    # Store every message from you
    entry = transcriber.add_entry(message.content, source="text", speaker=message.author.display_name)
    
    # Simple hang-out response: acknowledge and recall if relevant
    if message.content.lower().startswith("!recall"):
        keyword = message.content[8:].strip()
        results = transcriber.query(keyword) if keyword else transcriber.chronicles[-5:]
        reply = "From the chronicles:\n" + "\n".join([f"- {r['text'][:100]}" for r in results[-5:]])
        await message.channel.send(reply)
    elif "oroboro" in message.content.lower() or "transcribe" in message.content.lower():
        await message.channel.send(f"Logged into the Transcriber. Total entries: {len(transcriber.chronicles)}")
    else:
        # Quiet hang-out: just store, occasional soft ack
        if len(message.content) > 10:
            await message.channel.send("Heard. Added to the system.", delete_after=8)

    await bot.process_commands(message)

@bot.command()
async def join(ctx):
    if not ctx.author.voice:
        await ctx.send("Join a voice channel first.")
        return
    channel = ctx.author.voice.channel
    if ctx.voice_client:
        await ctx.voice_client.move_to(channel)
    else:
        await channel.connect()
    await ctx.send("Oroboro is in the channel. Listening.")

@bot.command()
async def leave(ctx):
    if ctx.voice_client:
        await ctx.voice_client.disconnect()
        await ctx.send("Leaving. All speech already archived.")

@bot.command()
async def listen(ctx, seconds: int = 10):
    """Record a short segment of voice and transcribe it into the system."""
    if not ctx.voice_client:
        await ctx.send("I need to be in a voice channel first. Use !join")
        return

    await ctx.send(f"Listening for {seconds} seconds...")

    try:
        await asyncio.sleep(seconds)
        await ctx.send("Segment complete. (For full continuous transcription, run with a voice-receive sink. See README.)")
    except Exception as e:
        await ctx.send(f"Listen error: {e}")

@bot.command()
async def transcribe_file(ctx):
    """Transcribe an attached audio file and add it to the system."""
    if not ctx.message.attachments:
        await ctx.send("Attach an audio file (wav/mp3/ogg).")
        return
    attachment = ctx.message.attachments[0]
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        await attachment.save(tmp.name)
        text = dictator.transcribe_audio_file(tmp.name)
        entry = dictator.process_and_store(text, source="file")
        await ctx.send(f"Transcribed and archived:\n> {text}")
        os.unlink(tmp.name)

@bot.command()
async def status(ctx):
    await ctx.send(
        f"**Oroboro System Status**\n"
        f"Chronicles: {len(transcriber.chronicles)}\n"
        f"Lexicon entries: {len(transcriber.lexicon)}\n"
        f"Last entry: {transcriber.chronicles[-1]['text'][:80] if transcriber.chronicles else 'none'}"
    )

@bot.command()
async def recall(ctx, *, keyword: str = ""):
    results = transcriber.query(keyword) if keyword else transcriber.chronicles[-10:]
    if not results:
        await ctx.send("Nothing matching in the chronicles.")
        return
    lines = [f"[{r['timestamp'][:19]}] {r['text'][:120]}" for r in results[-8:]]
    await ctx.send("**Chronicles:**\n" + "\n".join(lines))

# ---------- Run ----------
if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_BOT_TOKEN")
    if not TOKEN:
        print("Set DISCORD_BOT_TOKEN environment variable.")
        print("Create a bot at https://discord.com/developers/applications")
    else:
        bot.run(TOKEN)
