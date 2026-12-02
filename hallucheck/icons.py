"""글꼴에 의존하지 않는 단색 선형 버튼 아이콘 (24px 좌표, 둥근 선 끝)."""
from __future__ import annotations

import base64
import math
import struct
import zlib


_PATHS = {
    "document-check": (
        [(5, 3, 14, 3), (14, 3, 19, 8), (19, 8, 19, 21),
         (19, 21, 5, 21), (5, 21, 5, 3), (14, 3, 14, 8),
         (14, 8, 19, 8), (8, 14, 11, 17), (11, 17, 16, 12)],
        [],
    ),
    "sliders": (
        [(5, 3, 5, 8), (5, 12, 5, 21), (12, 3, 12, 13),
         (12, 17, 12, 21), (19, 3, 19, 5), (19, 9, 19, 21)],
        [(5, 10, 2), (12, 15, 2), (19, 7, 2)],
    ),
}


def _line_distance(x: float, y: float, line: tuple) -> float:
    ax, ay, bx, by = line
    dx, dy = bx - ax, by - ay
    t = max(0, min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - ax - t * dx, y - ay - t * dy)


def line_icon(master, name: str, size: int, color: str = "#ffffff"):
    """RGBA PNG를 메모리에서 생성해 Tk PhotoImage로 반환한다. 외부 이미지/패키지 불필요."""
    import tkinter as tk

    lines, circles = _PATHS[name]
    rgb = bytes.fromhex(color.lstrip("#"))
    raw = bytearray()
    for py in range(size):
        raw.append(0)  # PNG filter: none
        for px in range(size):
            coverage = 0
            for sy in range(4):
                for sx in range(4):
                    x, y = (px + (sx + 0.5) / 4) * 24 / size, (py + (sy + 0.5) / 4) * 24 / size
                    if (any(_line_distance(x, y, line) <= 0.875 for line in lines)
                            or any(abs(math.hypot(x - cx, y - cy) - radius) <= 0.875 for cx, cy, radius in circles)):
                        coverage += 1
            raw.extend(rgb)
            raw.append(round(255 * coverage / 16))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!2I5B", size, size, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))
    return tk.PhotoImage(master=master, data=base64.b64encode(png))
