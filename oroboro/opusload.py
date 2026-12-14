"""Make sure libopus is loaded before live voice receive starts.

py-cord loads libopus lazily: `discord.opus.is_loaded()` is False until the first decoder is created,
even when libopus is installed. So the old check "if not is_loaded(): fail" failed on every host.
This module actively tries to load it, in order:

  1. already loaded -> done
  2. OPUS_LIB env var (explicit path or name)
  3. py-cord's own default lookup (ctypes find_library)
  4. common names and paths (libopus.so.0, Debian/Ubuntu multiarch dirs, /usr/lib, /usr/local/lib)
  5. the libopus bundled inside the `av` wheel (pip-installable, works without apt, e.g. native Python hosts)

Every attempt is logged.
"""
from __future__ import annotations

import ctypes.util
import glob
import logging
import os
import sys

import discord

log = logging.getLogger("oroboro.opus")

CANDIDATES = [
    "libopus.so.0",
    "libopus.so",
    "/usr/lib/x86_64-linux-gnu/libopus.so.0",
    "/usr/lib/aarch64-linux-gnu/libopus.so.0",
    "/usr/lib/arm-linux-gnueabihf/libopus.so.0",
    "/usr/lib/libopus.so.0",
    "/usr/local/lib/libopus.so.0",
    "/usr/local/lib/libopus.so",
    "/lib/x86_64-linux-gnu/libopus.so.0",
]


def bundled_paths() -> list[str]:
    """libopus shared libraries shipped inside installed wheels (PyAV's av.libs)."""
    out: list[str] = []
    try:
        import av  # noqa: F401

        base = os.path.dirname(os.path.dirname(os.path.abspath(av.__file__)))
        out += sorted(glob.glob(os.path.join(base, "av.libs", "libopus*")))
    except Exception:
        pass
    for entry in sys.path:
        if entry and os.path.isdir(os.path.join(entry, "av.libs")):
            out += sorted(glob.glob(os.path.join(entry, "av.libs", "libopus*")))
    seen: list[str] = []
    for p in out:
        if p not in seen and os.path.isfile(p):
            seen.append(p)
    return seen


def _try(name: str, attempts: list[str]) -> bool:
    try:
        discord.opus.load_opus(name)
    except Exception as e:
        attempts.append(f"{name}: {type(e).__name__}")
        return False
    if discord.opus.is_loaded():
        attempts.append(f"{name}: ok")
        return True
    attempts.append(f"{name}: not loaded")
    return False


def ensure_opus() -> tuple[bool, str]:
    """Return (loaded, short description of how)."""
    attempts: list[str] = []
    if discord.opus.is_loaded():
        return True, "already loaded"

    override = (os.getenv("OPUS_LIB") or "").strip()
    if override and _try(override, attempts):
        log.info("libopus loaded from OPUS_LIB=%s", override)
        return True, f"OPUS_LIB={override}"

    try:
        found = ctypes.util.find_library("opus")
    except Exception:
        found = None
    attempts.append(f"find_library('opus') -> {found}")
    if found and _try(found, attempts):
        log.info("libopus loaded via find_library: %s", found)
        return True, f"find_library -> {found}"

    for name in CANDIDATES:
        if name.startswith("/") and not os.path.exists(name):
            continue
        if _try(name, attempts):
            log.info("libopus loaded from %s", name)
            return True, name

    for path in bundled_paths():
        if _try(path, attempts):
            log.info("libopus loaded from bundled wheel library %s", path)
            return True, f"bundled {os.path.basename(path)}"

    log.warning("libopus could not be loaded. Attempts: %s", "; ".join(attempts))
    return False, "; ".join(attempts)
