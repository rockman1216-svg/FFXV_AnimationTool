"""MessagePack readers shared by the GMTL (full Entry) and GMDL (Value/String)
parsers, per gmtl.gfxbin.hexpat / gmdl.gfxbin.hexpat.

The GMTL template uses the full MessagePack `Entry` type; the GMDL template
uses the simplified `Value` (int/float focused) and `String` forms.
"""

from __future__ import annotations

import struct


class MsgpackError(ValueError):
    pass


def read_entry(data: bytes, pos: int) -> tuple[object, int]:
    """Full MessagePack entry (gmtl.gfxbin.hexpat struct Entry).

    Returns (value, new_pos). value is int/float/str/bytes/bool/None/list/dict.
    """
    if pos >= len(data):
        raise MsgpackError(f"EOF reading msgpack entry at {pos}")
    b = data[pos]
    pos += 1
    if b <= 0x7F:
        return b, pos
    if b >= 0xE0:
        return b - 0x100, pos
    if 0x80 <= b <= 0x8F:
        return _read_map(data, pos, b & 0x0F)
    if 0x90 <= b <= 0x9F:
        return _read_array(data, pos, b & 0x0F)
    if 0xA0 <= b <= 0xBF:
        n = b & 0x1F
        return data[pos:pos + n].decode("utf-8", errors="replace"), pos + n
    if b == 0xC0:
        return None, pos
    if b == 0xC2:
        return False, pos
    if b == 0xC3:
        return True, pos
    if b in (0xC4, 0xC5, 0xC6):
        fmt = {0xC4: "<B", 0xC5: "<H", 0xC6: "<I"}[b]
        n = struct.unpack_from(fmt, data, pos)[0]
        pos += struct.calcsize(fmt)
        return data[pos:pos + n], pos + n
    if b in (0xC7, 0xC8, 0xC9):
        fmt = {0xC7: "<B", 0xC8: "<H", 0xC9: "<I"}[b]
        n = struct.unpack_from(fmt, data, pos)[0]
        pos += struct.calcsize(fmt)
        _ext_type = data[pos]
        return ("__ext__", _ext_type, data[pos + 1:pos + 1 + n]), pos + 1 + n
    if b == 0xCA:
        return struct.unpack_from("<f", data, pos)[0], pos + 4
    if b == 0xCB:
        return struct.unpack_from("<d", data, pos)[0], pos + 8
    if b == 0xCC:
        return data[pos], pos + 1
    if b == 0xCD:
        return struct.unpack_from("<H", data, pos)[0], pos + 2
    if b == 0xCE:
        return struct.unpack_from("<I", data, pos)[0], pos + 4
    if b == 0xCF:
        return struct.unpack_from("<Q", data, pos)[0], pos + 8
    if b == 0xD0:
        return struct.unpack_from("<b", data, pos)[0], pos + 1
    if b == 0xD1:
        return struct.unpack_from("<h", data, pos)[0], pos + 2
    if b == 0xD2:
        return struct.unpack_from("<i", data, pos)[0], pos + 4
    if b == 0xD3:
        return struct.unpack_from("<q", data, pos)[0], pos + 8
    if b in (0xD4, 0xD5, 0xD6, 0xD7, 0xD8):   # fixext 1/2/4/8/16
        n = {0xD4: 1, 0xD5: 2, 0xD6: 4, 0xD7: 8, 0xD8: 16}[b]
        return ("__ext__", data[pos], data[pos + 1:pos + 1 + n]), pos + 1 + n
    if b == 0xD9:
        n = data[pos]
        return data[pos + 1:pos + 1 + n].decode("utf-8", errors="replace"), pos + 1 + n
    if b == 0xDA:
        n = struct.unpack_from("<H", data, pos)[0]
        return data[pos + 2:pos + 2 + n].decode("utf-8", errors="replace"), pos + 2 + n
    if b == 0xDB:
        n = struct.unpack_from("<I", data, pos)[0]
        return data[pos + 4:pos + 4 + n].decode("utf-8", errors="replace"), pos + 4 + n
    if b == 0xDC:
        n = struct.unpack_from("<H", data, pos)[0]
        return _read_array(data, pos + 2, n)
    if b == 0xDD:
        n = struct.unpack_from("<I", data, pos)[0]
        return _read_array(data, pos + 4, n)
    if b == 0xDE:
        n = struct.unpack_from("<H", data, pos)[0]
        return _read_map(data, pos + 2, n)
    if b == 0xDF:
        n = struct.unpack_from("<I", data, pos)[0]
        return _read_map(data, pos + 4, n)
    raise MsgpackError(f"unhandled msgpack type byte 0x{b:02X} at {pos - 1}")


def _read_array(data: bytes, pos: int, count: int) -> tuple:
    out: list = []
    for _ in range(count):
        value, pos = read_entry(data, pos)
        out.append(value)
    return out, pos


def _read_map(data: bytes, pos: int, count: int) -> tuple:
    out: dict = {}
    for _ in range(count):
        key, pos = read_entry(data, pos)
        value, pos = read_entry(data, pos)
        out[key if not isinstance(key, bytes) else key.hex()] = value
    return out, pos


def read_value(data: bytes, pos: int) -> tuple:
    """Simplified gmdl.gfxbin.hexpat struct Value -> (int|float, new_pos).

    In real retail .gmdl.gfxbin streams, map/array headers (FixMap 0x80..0x8F,
    FixArray 0x90..0x9F, Array16/32, Map16/32) are read directly as integer
    counts (matching gmdl.gfxbin.hexpat's ``DefaultInt(byte) = byte & 0x6F``),
    alongside signed ints, booleans, and floats.
    """
    b = data[pos]
    if b <= 0x7F:
        return b, pos + 1
    if 0x80 <= b <= 0x8F:               # fixmap -> entry count
        return b & 0x0F, pos + 1
    if 0x90 <= b <= 0x9F:               # fixarray -> element count
        return b & 0x0F, pos + 1
    if b >= 0xE0:                       # negative fixint
        return b - 0x100, pos + 1
    if b == 0xC2:                       # false
        return 0, pos + 1
    if b == 0xC3:                       # true
        return 1, pos + 1
    if b == 0xCA:                       # float32
        return struct.unpack_from("<f", data, pos + 1)[0], pos + 5
    if b == 0xCB:                       # float64
        return struct.unpack_from("<d", data, pos + 1)[0], pos + 9
    if b == 0xCC:
        return data[pos + 1], pos + 2
    if b in (0xCD, 0xDC, 0xDE):
        return struct.unpack_from("<H", data, pos + 1)[0], pos + 3
    if b in (0xCE, 0xDD, 0xDF):
        return struct.unpack_from("<I", data, pos + 1)[0], pos + 5
    if b == 0xCF:
        return struct.unpack_from("<Q", data, pos + 1)[0], pos + 9
    if b == 0xD0:
        return struct.unpack_from("<b", data, pos + 1)[0], pos + 2
    if b == 0xD1:
        return struct.unpack_from("<h", data, pos + 1)[0], pos + 3
    if b == 0xD2:
        return struct.unpack_from("<i", data, pos + 1)[0], pos + 5
    if b == 0xD3:
        return struct.unpack_from("<q", data, pos + 1)[0], pos + 9
    return b, pos + 1


def read_gfxbin_string(data: bytes, pos: int) -> tuple[str, int]:
    """Simplified gmdl.gfxbin.hexpat struct String -> (str, new_pos).

    Retail .gmdl.gfxbin strings inside Str8/Str16/Str32 slots carry a trailing
    NUL terminator inside the byte count; stripping trailing NULs yields clean
    names/semantics while leaving non-NUL strings untouched.
    """
    b = data[pos]
    if b == 0xC0:
        return "", pos + 1
    if 0xA0 <= b <= 0xBF:
        n = b & 0x1F
        s = data[pos + 1:pos + 1 + n].decode("utf-8", errors="replace").rstrip("\x00")
        return s, pos + 1 + n
    if b == 0xDA:
        n = struct.unpack_from("<H", data, pos + 1)[0]
        s = data[pos + 3:pos + 3 + n].decode("utf-8", errors="replace").rstrip("\x00")
        return s, pos + 3 + n
    if b == 0xDB:
        n = struct.unpack_from("<I", data, pos + 1)[0]
        s = data[pos + 5:pos + 5 + n].decode("utf-8", errors="replace").rstrip("\x00")
        return s, pos + 5 + n
    n = data[pos + 1]
    s = data[pos + 2:pos + 2 + n].decode("utf-8", errors="replace").rstrip("\x00")
    return s, pos + 2 + n
