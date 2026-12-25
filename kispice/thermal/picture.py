"""A picture of the temperature of a board as a PNG file, without other packages."""

from __future__ import annotations

import struct
import zlib
from typing import List, Optional, Sequence, Tuple

COLOURS = ((0, 0, 4), (40, 11, 84), (101, 21, 110), (159, 42, 99), (212, 72, 66), (245, 125, 21), (250, 193, 39), (252, 255, 164))  # dark is cool, light is hot


def colour(share: float) -> Tuple[int, int, int]:
    """Return the colour for a share from 0 (cool) to 1 (hot)."""
    at = min(1.0, max(0.0, share)) * (len(COLOURS) - 1)
    i = min(int(at), len(COLOURS) - 2)
    a, b = COLOURS[i], COLOURS[i + 1]
    return (round(a[0] + (b[0] - a[0]) * (at - i)), round(a[1] + (b[1] - a[1]) * (at - i)), round(a[2] + (b[2] - a[2]) * (at - i)))


def png(faces: Sequence[Sequence[Optional[float]]], nx: int, ny: int, low: float, high: float, zoom: int = 4) -> bytes:
    """Return a PNG file with the faces side by side. A cell without a value is transparent."""
    span, gap = (high - low) or 1.0, 4
    rows: List[bytes] = []
    for j in range(ny):
        line = bytearray()
        for n, face in enumerate(faces):
            if n:
                line += bytes(4 * gap * zoom)
            for value in face[j * nx:(j + 1) * nx]:
                line += (bytes(4) if value is None else bytes(colour((value - low) / span) + (255,))) * zoom
        rows += [b"\0" + bytes(line)] * zoom
    width = (len(rows[0]) - 1) // 4 if rows else 0

    def chunk(name: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(rows), 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b"")
