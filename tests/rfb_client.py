"""A small VNC viewer for the tests: password, mouse, keys and the picture (RFB 3.8, RFC 6143)."""
from __future__ import annotations

import socket
import struct

# ---------------- DES (FIPS 46-3), one block: all that VNC authentication needs ----------------

_IP = [58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4, 62, 54, 46, 38, 30, 22, 14, 6, 64, 56, 48, 40, 32, 24, 16, 8,
       57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3, 61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7]
_FP = [_IP.index(i) + 1 for i in range(1, 65)]
_E = [(4 * row + col - 1) % 32 + 1 for row in range(8) for col in range(6)]
_P = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10, 2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25]
_PC1 = [57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35, 27, 19, 11, 3, 60, 52, 44, 36,
        63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 28, 20, 12, 4]
_PC2 = [14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4, 26, 8, 16, 7, 27, 20, 13, 2,
        41, 52, 31, 37, 47, 55, 30, 40, 51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32]
_S = """
e4d12fb83a6c5907 0f74e2d1a6cb9538 41e8d62bfc973a50 fc8249175b3ea06d
f18e6b34972dc05a 3d47f28ec01a69b5 0e7ba4d158c6932f d8a13f42b67c05e9
a09e63f51dc7b428 d709346a285ecbf1 d6498f30b12c5ae7 1ad069874fe3b52c
7de3069a1285bc4f d8b56f03472c1ae9 a690cb7df13e5284 3f06a1d8945bc72e
2c417ab6853fd0e9 eb2c47d150fa3986 421bad78f9c5630e b8c71e2d6f09a453
c1af92680d34e75b af427c9561de0b38 9ef528c3704a1db6 432c95fabe17608d
4b2ef08d3c975a61 d0b7491ae35c2f86 14bdc37eaf680592 6bd814a7950fe23c
d2846fb1a93e50c7 1fd8a374c56b0e92 7b419ce206adf358 21e74a8dfc90356b
""".split()


def _pick(value: int, width: int, table: list[int]) -> int:
    out = 0
    for i in table:
        out = out << 1 | value >> (width - i) & 1
    return out


def des(key: bytes, block: bytes) -> bytes:
    cd = _pick(int.from_bytes(key, "big"), 64, _PC1)
    c, d = cd >> 28, cd & 0xFFFFFFF
    x = _pick(int.from_bytes(block, "big"), 64, _IP)
    left, right = x >> 32, x & 0xFFFFFFFF
    for n in (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1):
        c, d = ((v << n | v >> (28 - n)) & 0xFFFFFFF for v in (c, d))
        e, f = _pick(right, 32, _E) ^ _pick(c << 28 | d, 56, _PC2), 0
        for box in range(8):
            six = e >> (42 - 6 * box) & 63
            f = f << 4 | int(_S[4 * box + (six >> 4 & 2 | six & 1)][six >> 1 & 15], 16)
        left, right = right, left ^ _pick(f, 32, _P)
    return _pick(right << 32 | left, 64, _FP).to_bytes(8, "big")


# ---------------- the viewer ----------------

class Refused(Exception):
    """The server did not let us in."""


class Viewer:
    def __init__(self, port: int, password: str, host: str = "127.0.0.1", timeout: float = 5) -> None:
        self.s = socket.create_connection((host, port), timeout)
        self._read(12)
        self.s.sendall(b"RFB 003.008\n")
        self.offered = list(self._read(self._read(1)[0]))
        if 2 not in self.offered:
            raise Refused(f"no password authentication: {self.offered}")
        self.s.sendall(b"\x02")
        key = bytes(int(f"{b:08b}"[::-1], 2) for b in password.encode()[:8].ljust(8, b"\0"))  # VNC turns the bits round
        challenge = self._read(16)
        self.s.sendall(des(key, challenge[:8]) + des(key, challenge[8:]))
        if self._int(4):
            raise Refused(self._read(self._int(4)).decode())
        self.s.sendall(b"\x01")  # shared
        self.w, self.h = struct.unpack(">HH", self._read(4))
        self._read(16)
        self.name = self._read(self._int(4)).decode()
        # 32 bits, little endian, blue first; only the raw encoding
        self.s.sendall(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0) + struct.pack(">BxHi", 2, 1, 0))

    def _read(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.s.recv(min(65536, n - len(out)))
            if not chunk:
                raise Refused("the server closed the connection")
            out += chunk
        return out

    def _int(self, n: int) -> int:
        return int.from_bytes(self._read(n), "big")

    def mouse(self, x: int, y: int, buttons: int = 0) -> None:
        self.s.sendall(struct.pack(">BBHH", 5, buttons, x, y))

    def key(self, keysym: int, down: bool) -> None:
        self.s.sendall(struct.pack(">BBxxI", 4, down, keysym))

    def type(self, text: str) -> None:
        for ch in text:
            sym = ord(ch) if ord(ch) < 256 else 0x1000000 + ord(ch)
            self.key(sym, True)
            self.key(sym, False)

    def cut_text(self, text: str) -> None:
        self.s.sendall(struct.pack(">BxxxI", 6, len(text)) + text.encode("latin-1"))

    def ask(self, x: int, y: int, w: int, h: int, changes: bool = False) -> None:
        self.s.sendall(struct.pack(">BBHHHH", 3, changes, x, y, w, h))

    def picture(self) -> dict[tuple[int, int], tuple[int, int, int]]:
        """The whole screen as {(x, y): (r, g, b)}, every 8th pixel each way."""
        self.ask(0, 0, self.w, self.h)
        while (kind := self._int(1)) != 0:
            self._other(kind)
        self._read(1)
        out = {}
        for _ in range(self._int(2)):
            x, y, w, h, encoding = struct.unpack(">HHHHi", self._read(12))
            assert encoding == 0
            data = self._read(w * h * 4)
            for j in range(-y % 8, h, 8):
                for i in range(-x % 8, w, 8):
                    b, g, r = data[(j * w + i) * 4:][:3]
                    out[x + i, y + j] = (r, g, b)
        return out

    def _other(self, kind: int) -> None:
        if kind == 1:  # colour map
            self._read(3)
            self._read(6 * self._int(2))
        elif kind == 3:  # clipboard
            self._read(3)
            self._read(self._int(4))
        elif kind != 2:  # bell
            raise AssertionError(f"unknown message {kind}")

    def close(self) -> None:
        self.s.close()
