"""Local speech-to-text with Vosk (small English model). No network calls except the one-time model download.

Why Vosk: ~190 MB RAM with the 40 MB small-en-us model (measured), streaming (live voice),
CPU-only, no GPU, no outside API. faster-whisper tiny needs more RAM and is not streaming.

Run `python -m oroboro.stt fetch` to download the model ahead of time (the Dockerfile does this).
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

SAMPLE_RATE = 16000


def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:  # static binary shipped by the imageio-ffmpeg wheel
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:
        raise RuntimeError("ffmpeg not found (install ffmpeg or imageio-ffmpeg)") from e


def ensure_model(model_dir: Path, url: str) -> Path:
    """Return the model folder, downloading and unzipping it once if needed."""
    model_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(p for p in model_dir.iterdir() if p.is_dir() and (p / "am").exists())
    want = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".zip")
    for p in existing:
        if p.name == want:
            return p
    if existing and not want.startswith("vosk-model"):
        return existing[0]
    zpath = model_dir / "model.zip"
    print(f"[stt] downloading speech model {url}", flush=True)
    try:
        with urllib.request.urlopen(url, timeout=120) as r, zpath.open("wb") as f:
            shutil.copyfileobj(r, f)
    except Exception:
        if existing:  # offline but an older model is already here: keep working with it
            print(f"[stt] download failed; using {existing[-1].name}", flush=True)
            return existing[-1]
        raise
    with zipfile.ZipFile(zpath) as z:
        z.extractall(model_dir)
    zpath.unlink(missing_ok=True)
    found = [p for p in model_dir.iterdir() if p.is_dir() and (p / "am").exists()]
    if not found:
        raise RuntimeError("model download did not produce a Vosk model folder")
    return found[0]


class VoskEngine:
    """Lazy-loaded, shared model; each caller gets its own recognizer. Optionally unloads when idle."""

    def __init__(self, model_dir: Path, model_url: str, idle_unload_min: float = 0.0):
        self.model_dir = model_dir
        self.model_url = model_url
        self.idle_unload = idle_unload_min * 60
        self._model = None
        self._lock = threading.Lock()
        self._users = 0
        self._last_use = time.monotonic()

    # -- model lifecycle
    def _load(self):
        with self._lock:
            if self._model is None:
                from vosk import Model, SetLogLevel

                SetLogLevel(-1)
                self._model = Model(str(ensure_model(self.model_dir, self.model_url)))
            self._last_use = time.monotonic()
            return self._model

    def loaded(self) -> bool:
        return self._model is not None

    def maybe_unload(self) -> bool:
        """Free ~150 MB when nothing has used the model for a while (helps 256-512 MB hosts)."""
        with self._lock:
            if (self.idle_unload and self._model is not None and self._users == 0
                    and time.monotonic() - self._last_use > self.idle_unload):
                self._model = None
                return True
        return False

    def new_recognizer(self):
        from vosk import KaldiRecognizer

        rec = KaldiRecognizer(self._load(), SAMPLE_RATE)
        with self._lock:
            self._users += 1
        return rec

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)
            self._last_use = time.monotonic()

    # -- files (voice messages, audio attachments)
    def transcribe_file(self, path: str) -> str:
        rec = self.new_recognizer()
        try:
            proc = subprocess.Popen(
                [find_ffmpeg(), "-v", "error", "-i", path, "-vn", "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            parts: list[str] = []
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(8000)
                if not chunk:
                    break
                if rec.AcceptWaveform(chunk):
                    parts.append(json.loads(rec.Result()).get("text", ""))
            parts.append(json.loads(rec.FinalResult()).get("text", ""))
            err = proc.stderr.read().decode("utf-8", "ignore") if proc.stderr else ""
            proc.wait()
            text = " ".join(p for p in parts if p).strip()
            if not text and proc.returncode:
                raise RuntimeError(err.strip()[:200] or "ffmpeg could not read that audio")
            return text
        finally:
            self.release()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "fetch":
        from .config import DEFAULT_MODEL_URL
        import os

        d = Path(os.getenv("MODEL_DIR") or Path(__file__).resolve().parent.parent / "models")
        print("model at", ensure_model(d, os.getenv("VOSK_MODEL_URL") or DEFAULT_MODEL_URL))
    else:
        print(__doc__)
