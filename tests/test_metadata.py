import zlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from revisionist import engine, history, report
from revisionist.config import Config, ConfigError
from revisionist.config import load as load_config
from revisionist.engine import VerificationFailed
from revisionist.fakerepo.builder import File, RepoBuilder
from revisionist.gitio import git
from revisionist.metadata import strip
from revisionist.verify import Violation, verify

type WriteConfig = Callable[..., Config]

OWNER = b"Jane Doe"


def segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2) + payload


JFIF = segment(0xE0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0")
ICC = segment(0xE2, b"ICC_PROFILE\0\x01\x01profile")
ADOBE = segment(0xEE, b"Adobe\0\x64\0\0\0\0\x01")
DQT = segment(0xDB, b"\0" + bytes(range(64)))
SOS = segment(0xDA, b"\x01\x01\0\0\x3f\0")
SCAN = b"\x12\xff\x00\x34\xff\xd0\x56"


def jpeg(*head: bytes, between: bytes = b"", trailer: bytes = b"") -> bytes:
    return b"\xff\xd8" + b"".join(head) + SOS + SCAN + between + SOS + SCAN + b"\xff\xd9" + trailer


def clean_jpeg() -> bytes:
    return jpeg(JFIF, ICC, ADOBE, DQT)


def chunk(kind: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4) + kind + data + zlib.crc32(kind + data).to_bytes(4)


PNG_HEAD = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0\0\0\x01\0\0\0\x01\x08\x02\0\0\0")
PNG_BODY = chunk(b"iCCP", b"icc\0\0data") + chunk(b"IDAT", b"pixels")
PNG_END = chunk(b"IEND", b"")


def riff(kind: bytes, data: bytes) -> bytes:
    return kind + len(data).to_bytes(4, "little") + data + b"\0" * (len(data) & 1)


def webp(*chunks: bytes, flags: int) -> bytes:
    body = b"WEBP" + riff(b"VP8X", bytes([flags]) + b"\0" * 9) + b"".join(chunks)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def subblocks(data: bytes) -> bytes:
    return bytes([len(data)]) + data + b"\0"


GIF_HEAD = b"GIF89a\x01\0\x01\0\x80\0\0" + b"\0\0\0\xff\xff\xff"
GIF_IMAGE = b"\x2c\0\0\0\0\x01\0\x01\0\0\x02" + subblocks(b"\x44\x01")
GIF_LOOP = b"\x21\xff" + subblocks(b"NETSCAPE2.0")[:-1] + subblocks(b"\x01\0\0")
GIF_XMP = b"\x21\xff" + subblocks(b"XMP DataXMP")[:-1] + subblocks(b"<x:xmpmeta/>")
GIF_COMMENT = b"\x21\xfe" + subblocks(OWNER)


def test_jpeg_metadata_is_removed_and_the_image_kept() -> None:
    data = jpeg(
        JFIF,
        segment(0xE1, b"Exif\0\0" + OWNER),
        segment(0xE1, b"http://ns.adobe.com/xap/1.0/\0" + OWNER),
        ICC,
        segment(0xE2, b"MPF\0" + OWNER),
        segment(0xED, b"Photoshop 3.0\0" + OWNER),
        segment(0xFE, OWNER),
        ADOBE,
        DQT,
        between=segment(0xEC, b"Ducky" + OWNER),
        trailer=OWNER,
    )
    stripped = strip(data)
    assert stripped is not None
    assert stripped.format == "JPEG"
    assert stripped.data == clean_jpeg()
    assert stripped.removed == (
        "EXIF",
        "XMP",
        "APP2",
        "IPTC",
        "comment",
        "APP12",
        "trailing data",
    )


@pytest.mark.parametrize(
    "data",
    [
        clean_jpeg(),
        PNG_HEAD + PNG_BODY + PNG_END,
        webp(riff(b"VP8L", b"lossless"), flags=0x10),
        GIF_HEAD + GIF_LOOP + GIF_IMAGE + b"\x3b",
    ],
)
def test_clean_images_are_left_alone(data: bytes) -> None:
    stripped = strip(data)
    assert stripped is not None
    assert (stripped.data, stripped.removed) == (data, ())


def test_png_text_exif_time_and_trailer_are_removed() -> None:
    data = (
        PNG_HEAD
        + chunk(b"tEXt", b"Author\0" + OWNER)
        + chunk(b"zTXt", b"Comment\0\0" + zlib.compress(OWNER))
        + chunk(b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0" + OWNER)
        + chunk(b"eXIf", b"MM\0*" + OWNER)
        + chunk(b"tIME", b"\x07\xe9\x01\x02\x03\x04\x05")
        + PNG_BODY
        + PNG_END
        + OWNER
    )
    stripped = strip(data)
    assert stripped is not None
    assert stripped.data == PNG_HEAD + PNG_BODY + PNG_END
    assert stripped.removed == ("text", "EXIF", "time", "trailing data")


def test_webp_exif_and_xmp_are_removed_with_their_flags() -> None:
    image = riff(b"VP8L", b"lossless")
    data = webp(image, riff(b"EXIF", b"MM\0*" + OWNER), riff(b"XMP ", OWNER), flags=0x1C)
    stripped = strip(data)
    assert stripped is not None
    assert stripped.data == webp(image, flags=0x10)
    assert stripped.removed == ("EXIF", "XMP")


def test_gif_comments_and_unknown_application_data_are_removed() -> None:
    other = b"\x21\xff" + subblocks(b"MGKIPTC0000")[:-1] + subblocks(OWNER)
    data = GIF_HEAD + GIF_COMMENT + GIF_LOOP + GIF_XMP + other + GIF_IMAGE + b"\x3b" + OWNER
    stripped = strip(data)
    assert stripped is not None
    assert stripped.data == GIF_HEAD + GIF_LOOP + GIF_IMAGE + b"\x3b"
    assert stripped.removed == ("comment", "XMP", "application data", "trailing data")


@pytest.mark.parametrize(
    "data",
    [
        b"plain text\n",
        b"%PDF-1.7\n\0" + OWNER,
        b"\x89PNG\r\n\x1a\n\0\0" + OWNER,
        (PNG_HEAD + chunk(b"tEXt", OWNER) + PNG_BODY)[:-3],
        jpeg(JFIF)[:-6],
        b"\xff\xd8" + JFIF + b"\x00garbage",
        webp(riff(b"EXIF", OWNER), flags=0x08)[:-4],
        (GIF_HEAD + GIF_COMMENT + GIF_IMAGE)[:-2],
    ],
)
def test_unknown_or_malformed_data_is_not_inspected(data: bytes) -> None:
    assert strip(data) is None


def photo() -> bytes:
    return jpeg(JFIF, segment(0xE1, b"Exif\0\0" + OWNER), DQT)


def test_rewrite_strips_metadata_and_reports_it(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    first = source.commit(
        {"img/photo.jpg": File(photo()), "img/clean.jpg": File(clean_jpeg()), "a.txt": "a\n"}
    )
    source.commit({"bin/blob.dat": File(b"\0\1\2" + OWNER)})
    config = write_config(source.path)

    result = engine.rewrite(config)

    out = config.output.repo
    assert git("cat-file", "blob", "HEAD:img/photo.jpg", cwd=out) == jpeg(JFIF, DQT)
    assert OWNER not in git("cat-file", "blob", "HEAD:img/photo.jpg", cwd=out)
    assert result.events.stripped == {first: ((b"img/photo.jpg", ("EXIF",)),)}
    assert result.events.unchecked == {b"bin/blob.dat"}
    assert result.flags == ()
    data = report.to_dict(result)["metadata"]
    assert data == {
        "stripped": [{"commit": first, "path": "img/photo.jpg", "removed": ["EXIF"]}],
        "unchecked": ["bin/blob.dat"],
    }
    summary = report.summary(result)
    assert "Metadata stripped: 1 file(s)\n  img/photo.jpg (EXIF)" in summary
    assert "Binary files with unchecked metadata: 1\n  bin/blob.dat" in summary


def test_stripping_happens_before_binary_rule_matching(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"photo.jpg": File(photo())})
    body = "[[scrub.rules]]\nid = \"owner\"\nliteral = 'Jane Doe'\n"
    config = write_config(source.path, body=body)

    result = engine.rewrite(config)

    assert result.events.binary == {}
    assert result.events.hits == {}


def test_keep_leaves_metadata_and_skips_the_check(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"photo.jpg": File(photo()), "blob.dat": File(b"\0" + OWNER)})
    config = write_config(source.path, body='[scrub]\nmetadata = "keep"\n')

    result = engine.rewrite(config)

    assert git("cat-file", "blob", "HEAD:photo.jpg", cwd=config.output.repo) == photo()
    assert (result.events.stripped, result.events.unchecked) == ({}, set())


def test_verify_flags_metadata_left_in_a_repository(
    source: RepoBuilder, write_config: WriteConfig
) -> None:
    source.commit({"photo.jpg": File(photo())})
    config = write_config(source.path)
    oid = git("rev-parse", "HEAD:photo.jpg", cwd=source.path).decode().strip()

    violations = verify(source.path, config, history.read(source.path, "main"))

    assert Violation("metadata", f"JPEG blob {oid} has EXIF") in violations


def test_metadata_left_by_the_rewrite_fails_verification(
    source: RepoBuilder, write_config: WriteConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    source.commit({"photo.jpg": File(photo())})
    config = write_config(source.path)
    real = engine._job
    monkeypatch.setattr(engine, "_job", lambda *args: replace(real(*args), strip_metadata=False))

    with pytest.raises(VerificationFailed) as raised:
        engine.rewrite(config)

    assert [v.check for v in raised.value.result.violations] == ["metadata"]
    assert not config.output.repo.exists()


def test_metadata_mode_is_validated(tmp_path: Path) -> None:
    path = tmp_path / "revisionist.toml"
    path.write_text('[source]\nrepo = "s"\n[output]\nrepo = "o"\n[scrub]\nmetadata = "drop"\n')
    with pytest.raises(ConfigError, match="scrub.metadata must be one of strip, keep"):
        load_config(path)
