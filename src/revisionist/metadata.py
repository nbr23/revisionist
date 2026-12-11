from collections.abc import Callable
from dataclasses import dataclass

type Stripper = Callable[[bytes], tuple[bytes, list[str]]]

TRAILING = "trailing data"
JPEG_KEPT = {0xE0: b"JFIF\0", 0xE2: b"ICC_PROFILE\0", 0xEE: b"Adobe"}
PNG_METADATA = {b"tEXt": "text", b"zTXt": "text", b"iTXt": "text", b"eXIf": "EXIF", b"tIME": "time"}
WEBP_METADATA = {b"EXIF": "EXIF", b"XMP ": "XMP"}
WEBP_METADATA_FLAGS = 0x0C
GIF_KEPT_APPLICATIONS = (b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012")


class _Malformed(Exception):
    pass


@dataclass(frozen=True)
class Stripped:
    format: str
    data: bytes
    removed: tuple[str, ...]


def strip(data: bytes) -> Stripped | None:
    for name, matches, stripper in FORMATS:
        if matches(data):
            try:
                kept, removed = stripper(data)
            except (_Malformed, IndexError, ValueError):
                return None
            unique = tuple(dict.fromkeys(removed))
            return Stripped(name, kept if unique else data, unique)
    return None


def _jpeg(data: bytes) -> tuple[bytes, list[str]]:
    out = [data[:2]]
    removed = []
    pos = 2
    while True:
        if data[pos] != 0xFF:
            raise _Malformed
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker == 0xD9:
            out.append(data[pos : pos + 2])
            pos += 2
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            out.append(data[pos : pos + 2])
            pos += 2
            continue
        end = pos + 2 + int.from_bytes(data[pos + 2 : pos + 4])
        if end < pos + 4 or end > len(data):
            raise _Malformed
        kind = _jpeg_metadata(marker, data[pos + 4 : end])
        if kind:
            removed.append(kind)
        else:
            out.append(data[pos:end])
        pos = end
        if marker == 0xDA:
            scan = _jpeg_scan_end(data, pos)
            out.append(data[pos:scan])
            pos = scan
    if pos < len(data):
        removed.append(TRAILING)
    return b"".join(out), removed


def _jpeg_metadata(marker: int, payload: bytes) -> str | None:
    if marker == 0xFE:
        return "comment"
    if not 0xE0 <= marker <= 0xEF:
        return None
    kept = JPEG_KEPT.get(marker)
    if kept and payload.startswith(kept):
        return None
    if payload.startswith(b"Exif\0"):
        return "EXIF"
    if payload.startswith(b"http://ns.adobe.com/x"):
        return "XMP"
    if payload.startswith(b"Photoshop 3.0\0"):
        return "IPTC"
    return f"APP{marker - 0xE0}"


def _jpeg_scan_end(data: bytes, pos: int) -> int:
    while True:
        pos = data.index(b"\xff", pos)
        following = data[pos + 1]
        if following == 0xFF:
            pos += 1
        elif following == 0x00 or 0xD0 <= following <= 0xD7:
            pos += 2
        else:
            return pos


def _png(data: bytes) -> tuple[bytes, list[str]]:
    out = [data[:8]]
    removed = []
    pos = 8
    while True:
        kind = data[pos + 4 : pos + 8]
        end = pos + 12 + int.from_bytes(data[pos : pos + 4])
        if end > len(data):
            raise _Malformed
        if kind in PNG_METADATA:
            removed.append(PNG_METADATA[kind])
        else:
            out.append(data[pos:end])
        pos = end
        if kind == b"IEND":
            break
    if pos < len(data):
        removed.append(TRAILING)
    return b"".join(out), removed


def _webp(data: bytes) -> tuple[bytes, list[str]]:
    end = 8 + int.from_bytes(data[4:8], "little")
    if end > len(data):
        raise _Malformed
    out = [b"WEBP"]
    removed = []
    pos = 12
    while pos < end:
        kind = data[pos : pos + 4]
        length = int.from_bytes(data[pos + 4 : pos + 8], "little")
        stop = pos + 8 + length + (length & 1)
        if stop > end or (kind == b"VP8X" and length < 10):
            raise _Malformed
        if kind in WEBP_METADATA:
            removed.append(WEBP_METADATA[kind])
        elif kind == b"VP8X":
            flags = data[pos + 8] & ~WEBP_METADATA_FLAGS
            out.append(data[pos : pos + 8] + bytes([flags]) + data[pos + 9 : stop])
        else:
            out.append(data[pos:stop])
        pos = stop
    if end < len(data):
        removed.append(TRAILING)
    body = b"".join(out)
    return b"RIFF" + len(body).to_bytes(4, "little") + body, removed


def _gif(data: bytes) -> tuple[bytes, list[str]]:
    pos = 13 + _gif_table(data[10])
    out = [data[:pos]]
    removed = []
    while True:
        start = pos
        block = data[pos]
        if block == 0x3B:
            out.append(data[pos : pos + 1])
            pos += 1
            break
        if block == 0x2C:
            pos = _gif_subblocks(data, pos + 11 + _gif_table(data[pos + 9]))
            out.append(data[start:pos])
        elif block == 0x21:
            pos = _gif_subblocks(data, pos + 2)
            kind = _gif_metadata(data[start + 1], data[start + 3 : start + 14])
            if kind:
                removed.append(kind)
            else:
                out.append(data[start:pos])
        else:
            raise _Malformed
    if pos < len(data):
        removed.append(TRAILING)
    return b"".join(out), removed


def _gif_table(flags: int) -> int:
    return 3 << ((flags & 0x07) + 1) if flags & 0x80 else 0


def _gif_subblocks(data: bytes, pos: int) -> int:
    while size := data[pos]:
        pos += size + 1
    return pos + 1


def _gif_metadata(label: int, application: bytes) -> str | None:
    if label == 0xFE:
        return "comment"
    if label != 0xFF or application in GIF_KEPT_APPLICATIONS:
        return None
    return "XMP" if application == b"XMP DataXMP" else "application data"


FORMATS: tuple[tuple[str, Callable[[bytes], bool], Stripper], ...] = (
    ("JPEG", lambda data: data.startswith(b"\xff\xd8"), _jpeg),
    ("PNG", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"), _png),
    ("WebP", lambda data: data.startswith(b"RIFF") and data[8:12] == b"WEBP", _webp),
    ("GIF", lambda data: data[:6] in (b"GIF87a", b"GIF89a"), _gif),
)
