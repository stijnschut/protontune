"""Read selected entries from Steam's local binary application metadata cache."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Optional

_cache: dict[Path, tuple] = {}


def _decode(data: bytes, keys: Optional[list[str]]) -> dict:
    pos = 0

    def cstring() -> str:
        nonlocal pos
        end = data.index(b"\0", pos)
        value = data[pos:end].decode("utf-8", errors="replace")
        pos = end + 1
        return value

    def take(fmt: str):
        nonlocal pos
        size = struct.calcsize(fmt)
        if pos + size > len(data):
            raise ValueError("Truncated Steam metadata")
        value = struct.unpack_from(fmt, data, pos)[0]
        pos += size
        return value

    def read_object() -> dict:
        nonlocal pos
        result: dict = {}
        while pos < len(data):
            kind = data[pos]
            pos += 1
            if kind == 8:
                return result
            key = cstring() if keys is None else keys[take("<I")]
            if kind == 0:
                value = read_object()
            elif kind == 1:
                value = cstring()
            elif kind in (2, 4, 6):
                value = take("<i")
            elif kind == 3:
                value = take("<f")
            elif kind == 7:
                value = take("<Q")
            elif kind == 10:
                value = take("<q")
            elif kind == 5:
                end = pos
                while end + 1 < len(data) and data[end:end + 2] != b"\0\0":
                    end += 2
                value = data[pos:end].decode("utf-16-le", errors="replace")
                pos = end + 2
            else:
                raise ValueError(f"Unknown Steam metadata type: {kind}")
            result[key.lower()] = value
        return result

    return read_object()


def read_appinfo(root: Path, app_id: str) -> dict:
    """Return cached metadata for one app, or an empty dict if unavailable."""
    path = root / "appcache" / "appinfo.vdf"
    try:
        st = path.stat()
        signature = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _cache.get(path)
        if cached and cached[0] == signature:
            offsets, keys, entries = cached[1:]
        else:
            offsets, keys, entries = None, None, {}

        with path.open("rb") as f:
            if offsets is None:
                header = f.read(8)
                magic = header[:4]
                if magic not in (b"(DV\x07", b")DV\x07"):
                    return {}
                limit = st.st_size
                if magic == b")DV\x07":
                    limit = struct.unpack("<q", f.read(8))[0]
                    start = f.tell()
                    f.seek(limit)
                    count = struct.unpack("<i", f.read(4))[0]
                    keys = [
                        k.decode("utf-8", errors="replace")
                        for k in f.read().split(b"\0")[:count]
                    ]
                    f.seek(start)
                offsets = {}
                while f.tell() + 8 <= limit:
                    app, size = struct.unpack("<II", f.read(8))
                    if app == 0:
                        break
                    if size < 60 or f.tell() + size > limit:
                        raise ValueError("Invalid Steam metadata entry")
                    offsets[str(app)] = (f.tell() + 60, size - 60)
                    f.seek(size, 1)
                _cache[path] = (signature, offsets, keys, entries)

            app_id = str(app_id)
            if app_id not in entries:
                if app_id not in offsets:
                    return {}
                offset, size = offsets[app_id]
                f.seek(offset)
                decoded = _decode(f.read(size), keys)
                info = decoded.get("appinfo", decoded)
                entries[app_id] = info if isinstance(info, dict) else {}
            return entries[app_id]
    except (OSError, ValueError, IndexError, struct.error, KeyError, RecursionError):
        return {}
