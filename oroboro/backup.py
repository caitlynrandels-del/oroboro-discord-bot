"""Free hosts wipe the disk on redeploy/restart. This keeps the Nexus alive by using the owner's own
Discord DMs as off-site storage: append-only gzip segments of nexus.jsonl are DM'd to the owner, and
restored automatically on a fresh disk. Only the owner ever receives them.

Segment name: oroboro-nexus-<first line>-<end line>.jsonl.gz  (line numbers, zero based, end exclusive).
"""
from __future__ import annotations

import gzip
import io
import json
import re
from pathlib import Path

SEG_RE = re.compile(r"^oroboro-nexus-(\d{10})-(\d{10})\.jsonl\.gz$")
MAX_GZ_BYTES = 7_500_000  # under Discord's smallest upload limit (10 MB) so it always fits


def make_segment(nexus, start: int, end: int) -> tuple[bytes, int]:
    """gzip lines [start, end). If too big, shrink end until it fits. Returns (bytes, real_end)."""
    lines = nexus.read_lines(start, end)
    if not lines:
        return b"", start
    n = len(lines)
    while True:
        blob = gzip.compress(("\n".join(lines[:n]) + "\n").encode("utf-8"))
        if len(blob) <= MAX_GZ_BYTES or n == 1:
            return blob, start + n
        n = max(1, n // 2)


def seg_name(start: int, end: int) -> str:
    return f"oroboro-nexus-{start:010d}-{end:010d}.jsonl.gz"


class BackupState:
    def __init__(self, path: Path):
        self.path = path

    def get(self) -> int:
        try:
            return int(json.loads(self.path.read_text())["upto"])
        except Exception:
            return 0

    def set(self, upto: int) -> None:
        self.path.write_text(json.dumps({"upto": upto}))


def parse_segment_name(name: str):
    m = SEG_RE.match(name)
    return (int(m.group(1)), int(m.group(2))) if m else None


def merge_segments(blobs: list[tuple[int, int, bytes]]) -> list[str]:
    """Join (start, end, gz bytes) segments in order, skipping overlaps; stop at the first gap."""
    lines: list[str] = []
    for start, end, blob in sorted(blobs):
        if start > len(lines):
            break
        text = gzip.decompress(blob).decode("utf-8")
        seg = [ln for ln in text.split("\n") if ln.strip()]
        lines.extend(seg[len(lines) - start:])
    return lines


def export_blob(nexus) -> bytes:
    return gzip.compress(("\n".join(nexus.read_lines()) + "\n").encode("utf-8"))


def as_file_bytes(blob: bytes) -> io.BytesIO:
    return io.BytesIO(blob)
