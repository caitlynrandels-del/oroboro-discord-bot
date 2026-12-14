"""The Oroboro core: Transcriber, Dictator, Nexus, Levy, Genesis.

Definitions follow the canonical classes in caitlynrandels-del/oroboro-relay (oroboro-core.js):

    Dictator -> Transcriber -> Levy -> Nexus (register + telemeter) -> Genesis mirror

* Nexus       runtime registry + persistent archive + telemetry subscribers.
                Here the archive is an append-only JSONL file (DATA_DIR/nexus.jsonl).
* Transcriber chronicles, lexicon, critical-flag log (rebuilt by replaying the Nexus archive).
* Dictator    finalizes raw speech/text and hands it to the Transcriber.
* Levy        puts a weight on every record (critical = 10, otherwise 1).
* Genesis     the origin; every history mirrors back to it.

Nothing in here calls an outside service. No caps: the archive only ever grows.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

# Same trigger words as the canonical Transcriber.isCritical in oroboro-core.js.
CRITICAL_KEYWORDS = ("emergency", "mayday", "pan pan", "alert", "degraded", "flood", "isolate")
_WORD = re.compile(r"[a-z']+")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- Nexus
class OroboroNexus:
    """Registry + append-only archive + telemetry."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.registry: dict[str, dict] = {}
        self.subscribers: list[Callable[[str, dict], None]] = []
        self.metrics = {"records": 0, "registers": 0, "chronicles": 0}
        self.runtime: dict[str, Any] = {}  # kept from the starter bot
        self._lock = threading.Lock()
        self.transcriber: "OroboroTranscriber | None" = None
        self.metrics["records"] = self.line_count()

    # -- persistent archive
    def line_count(self) -> int:
        if not self.path.exists():
            return 0
        with self.path.open("rb") as f:
            return sum(1 for _ in f)

    def append(self, record: dict) -> dict:
        """Append one record as a JSON line. Never rewrites or deletes anything."""
        record.setdefault("v", 1)
        record.setdefault("ts", utcnow())
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            self.metrics["records"] += 1
        return record

    def replay(self) -> Iterator[dict]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    continue  # a torn last line after a crash must not stop the system

    def read_lines(self, start: int = 0, end: int | None = None) -> list[str]:
        out: list[str] = []
        if not self.path.exists():
            return out
        with self.path.open("r", encoding="utf-8") as f:
            for i, raw in enumerate(f):
                if i < start:
                    continue
                if end is not None and i >= end:
                    break
                out.append(raw.rstrip("\n"))
        return out

    # -- runtime registry + telemetry (same shape as oroboro-core.js)
    def register(self, key: str, value: Any = None, **data: Any) -> None:
        """register(key, value) as in the starter bot; also accepts register(id, **data)."""
        if value is not None and not data:
            self.runtime[key] = value
        payload = dict(data) if data else ({"value": value} if value is not None else {})
        payload.setdefault("weight", 1)
        self.registry[key] = {**payload, "timestamp": utcnow()}
        self.metrics["registers"] += 1
        self.append({"type": "register", "id": key, "data": _jsonable(payload)})
        self.telemeter("register", {"id": key, "data": payload})

    def subscribe(self, fn: Callable[[str, dict], None]) -> None:
        self.subscribers.append(fn)

    def telemeter(self, event: str, payload: dict) -> None:
        for fn in list(self.subscribers):
            try:
                fn(event, payload)
            except Exception:
                pass

    def archive(self, entry: dict) -> dict | None:
        """Archive an entry as a chronicle (starter-bot behaviour)."""
        assert self.transcriber is not None
        return self.transcriber.add_entry(entry.get("text", ""), source="nexus")


def _jsonable(obj: Any) -> Any:
    try:
        json.dumps(obj)
        return obj
    except TypeError:
        return json.loads(json.dumps(obj, default=str))


# ---------------------------------------------------------------- Levy
class OroboroLevy:
    """Weights every record: critical -> 10, otherwise 1."""

    def __init__(self, transcriber: "OroboroTranscriber"):
        self.transcriber = transcriber
        self.total_weight = 0.0

    def assess(self, entry: dict) -> float:
        weight = 10.0 if entry.get("critical") else 1.0
        self.total_weight += weight
        entry["weight"] = weight
        return weight


# ---------------------------------------------------------------- Genesis
class OroboroGenesis:
    """The origin. Persisted once (first record) so it survives restarts."""

    ROOT_TAG = "I am the OG avatar"

    def __init__(self, nexus: OroboroNexus):
        self.nexus = nexus
        self.root_tag = self.ROOT_TAG
        self.foundational_weight = float("inf")
        self.origin = utcnow()
        self.reload()

    def reload(self) -> None:
        """Read the origin from the archive, or write it the first time."""
        for rec in self.nexus.replay():
            if rec.get("type") == "genesis":
                self.origin = rec.get("origin", self.origin)
                return
        self.nexus.append({"type": "genesis", "origin": self.origin, "root": self.root_tag})

    def mirror(self, history: Iterable[Any]) -> dict:
        history = list(history)
        return {"origin": self.root_tag, "since": self.origin, "entries": len(history), "weight": "foundational"}


# ---------------------------------------------------------------- Transcriber
class OroboroTranscriber:
    def __init__(self, nexus: OroboroNexus, legacy_json: Path | str | None = None):
        self.nexus = nexus
        nexus.transcriber = self
        self.levy: OroboroLevy | None = None
        self.lexicon: dict[str, int] = {}
        self.chronicles: list[dict] = []
        self.anonymous_log: list[dict] = []
        self.load()
        if legacy_json:
            self._import_legacy(Path(legacy_json))

    # -- (re)build memory from the archive
    def load(self) -> None:
        self.lexicon.clear()
        self.chronicles.clear()
        self.anonymous_log.clear()
        for rec in self.nexus.replay():
            if rec.get("type") == "chronicle":
                self._remember(rec)

    def _remember(self, entry: dict) -> None:
        self.chronicles.append(entry)
        if entry.get("critical"):
            self.anonymous_log.append(entry)
        for w in _WORD.findall(str(entry.get("text", "")).lower()):
            self.lexicon[w] = self.lexicon.get(w, 0) + 1

    def _import_legacy(self, path: Path) -> None:
        """One-time import of the starter bot's oroboro_chronicles.json, if it was copied into DATA_DIR."""
        marker = path.with_suffix(".imported")
        if not path.exists() or marker.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for c in data.get("chronicles", []):
                self.add_entry(c.get("text", ""), source=c.get("source", "legacy"),
                               speaker=c.get("speaker", "Caitlyn"), weight=c.get("weight"),
                               meta={"legacy": True, "orig_ts": c.get("timestamp")})
            marker.write_text("imported", encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def is_critical(text: str) -> bool:
        low = text.lower()
        return any(k in low for k in CRITICAL_KEYWORDS)

    def add_entry(self, text: str, source: str = "discord", speaker: str = "Caitlyn",
                  weight: float | None = None, meta: dict | None = None, speaker_id: int | None = None) -> dict:
        entry: dict[str, Any] = {
            "type": "chronicle",
            "timestamp": utcnow(),
            "text": text,
            "source": source,
            "speaker": speaker,
            "critical": self.is_critical(text),
        }
        if speaker_id is not None:
            entry["speaker_id"] = speaker_id
        if meta:
            entry["meta"] = _jsonable(meta)
        if weight is not None:
            entry["weight"] = weight
        elif self.levy is not None:
            self.levy.assess(entry)
        else:
            entry["weight"] = 1.0
        self.nexus.append({**entry, "ts": entry["timestamp"]})
        self._remember(entry)
        self.nexus.metrics["chronicles"] += 1
        self.nexus.telemeter("chronicle", entry)
        return entry

    def query(self, keyword: str) -> list[dict]:
        k = keyword.lower()
        return [c for c in self.chronicles if k in str(c.get("text", "")).lower()]


# ---------------------------------------------------------------- Dictator
class OroboroDictator:
    """Finalizes speech (live voice, voice messages, audio files) and hands it to the Transcriber.

    Speech-to-text is local (Vosk). No outside speech or AI API is ever called.
    """

    def __init__(self, transcriber: OroboroTranscriber, stt: Any | None = None):
        self.transcriber = transcriber
        self.stt = stt
        self.active = True

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False

    def transcribe_audio_file(self, path: str) -> str:
        """Local transcription of any audio file ffmpeg can read. Returns '' if nothing was heard."""
        if self.stt is None:
            return "[transcription failed: speech engine not configured]"
        try:
            return self.stt.transcribe_file(path)
        except Exception as e:  # keep the starter bot's failure marker
            return f"[transcription failed: {e}]"

    def process_and_store(self, text: str, source: str = "voice", speaker: str = "Caitlyn",
                          meta: dict | None = None, speaker_id: int | None = None) -> dict | None:
        text = (text or "").strip()
        if self.active and text and not text.startswith("[transcription failed"):
            return self.transcriber.add_entry(text, source=source, speaker=speaker, meta=meta, speaker_id=speaker_id)
        return None

    # canonical name from oroboro-core.js
    process_audio_text = process_and_store


def build_system(nexus_path: Path | str, legacy_json: Path | str | None = None, stt: Any | None = None):
    """Wire the pipeline: Nexus <- Transcriber <- Dictator, with Levy and Genesis attached."""
    nexus = OroboroNexus(nexus_path)
    genesis = OroboroGenesis(nexus)
    transcriber = OroboroTranscriber(nexus, legacy_json)
    transcriber.levy = OroboroLevy(transcriber)
    dictator = OroboroDictator(transcriber, stt)
    return transcriber, dictator, nexus, transcriber.levy, genesis
