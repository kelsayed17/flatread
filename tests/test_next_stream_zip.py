"""Tests for :func:`flatread.next.stream_zip`: one member of a zip, its bytes handed on as an async download arrives."""

import io
import re
import typing
import zipfile

import pytest

from flatread.errors import (
    CorruptArchiveError,
    EncodingError,
    LayoutError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)
from flatread.next import Zip, stream_zip
from tests.support.zips import chunked, damaged, zipped

if typing.TYPE_CHECKING:
    from collections.abc import AsyncIterator

_CSV = re.compile(r"(?:.*/)?x\.csv")
_TEXT = b"a,b\n1,2\n" * 50
_D, _S = zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED
_INNER = zipped(("x.csv", _TEXT, _D))


async def _read(body: bytes, *, alone: bool = False, nested: bool = False) -> bytes:
    return b"".join([text async for text in stream_zip(chunked(body, 7), member=_CSV, alone=alone, nested=nested)])


def _zip64() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive, archive.open("x.csv", "w", force_zip64=True) as member:
        member.write(_TEXT)
    return out.getvalue()


@pytest.mark.parametrize(
    ("method", "described"),
    [(_D, False), (_S, False), (_D, True)],
    ids=["deflated", "stored", "deflated with descriptors"],
)
async def test_the_member_is_found_past_the_members_before_it(method: int, *, described: bool) -> None:
    skipped = _D if described else _S  # a stored member with a descriptor is refused: its data has no known end
    body = zipped(
        ("a.txt", b"skip" * 99, skipped), ("b.txt", b"skip" * 99, _D), ("dir/x.csv", _TEXT, method), described=described
    )
    assert await _read(body) == _TEXT


async def test_a_descriptor_without_its_signature_reads() -> None:
    """APPNOTE 4.3.9.3: a writer may leave out a descriptor's signature; a forward read needs no offsets."""
    body = zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D), described=True)
    assert await _read(body.replace(b"PK\x07\x08", b"")) == _TEXT


async def test_the_member_arrives_in_steps_and_the_rest_of_the_zip_is_never_fetched() -> None:
    body = zipped(("x.csv", bytes(8 << 20), _D), ("after.bin", bytes(1 << 20), _S))
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        end = archive.getinfo("after.bin").header_offset  # where the member asked for ends
    fetched: list[int] = []

    async def download() -> AsyncIterator[bytes]:
        for at in range(0, len(body), 1 << 12):
            fetched.append(at)
            yield body[at : at + (1 << 12)]

    steps = [len(text) async for text in stream_zip(download(), member=_CSV)]
    assert (sum(steps), max(steps)) == (8 << 20, 1 << 20)  # a MiB a step at most, however much a chunk inflates to
    assert fetched[-1] < end  # no chunk past the member's end was fetched


async def test_the_bytes_before_a_failed_check_were_handed_on() -> None:
    """The CRC-32 and size are checked once the member ends: what arrived is the file only once the loop ends."""
    arrived = []

    async def download() -> None:
        async for text in stream_zip(chunked(damaged(_INNER, 14, bytes(4)), 7), member=_CSV):
            arrived.append(text)  # noqa: PERF401 (each arrives before the check)

    with pytest.raises(CorruptArchiveError, match=r"^the zip's 'x\.csv' does not match its CRC-32 and size"):
        await download()
    assert b"".join(arrived) == _TEXT


async def test_the_chunks_may_be_any_async_iterable() -> None:
    class Download:
        def __aiter__(self) -> AsyncIterator[bytes]:
            return chunked(_INNER, 7)

    assert b"".join([text async for text in stream_zip(Download(), member=_CSV)]) == _TEXT


async def test_with_alone_the_member_is_the_zip_s_last() -> None:
    """A member before it is skipped as without *alone* (a folder's entry); a member after it raises, below."""
    assert await _read(_INNER, alone=True) == _TEXT
    assert await _read(zipped(("dir/", b"", _S), ("dir/x.csv", _TEXT, _D)), alone=True) == _TEXT


async def test_with_nested_a_zip_stored_in_the_zip_is_read_in_its_place() -> None:
    assert await _read(zipped(("readme.txt", b"hi", _D), ("amex.zip", _INNER, _S)), nested=True) == _TEXT
    assert await _read(zipped(("amex.zip", _INNER, _S)), alone=True, nested=True) == _TEXT


_ALONE: typing.Final = {"alone": True}
_NESTED: typing.Final = {"nested": True}
_BOTH: typing.Final = {"alone": True, "nested": True}


@pytest.mark.parametrize(
    ("body", "switches", "error", "says"),
    [
        (b"<html>", {}, CorruptArchiveError, r"^the body is not a zip: it does not open with a local file header$"),
        (b"", {}, CorruptArchiveError, r"^the body is not a zip: it does not open with a local file header$"),
        (zipped(("y.csv", _TEXT, _D)), {}, UnknownLayoutError, r"^the zip holds no member matching \(\?:\.\*/\)\?x"),
        (zipped(("x.csv", _TEXT, zipfile.ZIP_BZIP2)), {}, ReadError, r"^the zip's 'x\.csv' is compressed by method 12"),
        (
            zipped(("a.txt", b"skip", _S), ("x.csv", _TEXT, _D), described=True),
            {},
            ReadError,
            r"^the zip's 'a\.txt' is compressed by method 0, which is not read$",
        ),
        (_zip64(), {}, ReadError, r"^the zip's 'x\.csv' is a zip64 member, which is not read$"),
        (
            damaged(damaged(_INNER, 6, b"\x00\x08"), 30, b"\xff.csv"),  # bit 11: its name is UTF-8
            {},
            EncodingError,
            r"^the zip's member name b'\\xff\.csv' is not the UTF-8 its flags state$",
        ),
        (damaged(zipped(("x.csv", _TEXT, _S)), 14, bytes(4)), {}, CorruptArchiveError, "does not match its CRC-32"),
        (damaged(_INNER, 22, bytes(4)), {}, CorruptArchiveError, r"'x\.csv' inflates past the 0 bytes it states"),
        (damaged(_INNER, 24, b"\x01"), {}, CorruptArchiveError, r"^the zip's 'x\.csv' does not match its CRC-32"),
        (damaged(_INNER, 30 + 5, b"\xff" * 8), {}, CorruptArchiveError, r"^the zip's 'x\.csv' will not inflate: "),
        (_INNER[:20], {}, TruncatedFileError, r"^the zip was cut: it ends inside a member$"),
        (_INNER[:40], {}, TruncatedFileError, r"^the zip was cut: it ends inside a member$"),
        (zipped(("x.csv", _TEXT, _S))[:60], {}, TruncatedFileError, r"^the zip was cut: it ends inside a member$"),
        (
            zipped(("a.txt", b"x", _S))[: 30 + 5 + 1],
            {},
            TruncatedFileError,
            r"^the zip was cut: it ends after a member$",
        ),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 1], _ALONE, TruncatedFileError, "^the zip was cut: it ends after its"),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 3], _ALONE, TruncatedFileError, "^the zip was cut: it ends after its"),
        (zipped(("x.csv", _TEXT, _D), ("y.csv", b"", _D)), _ALONE, UnknownLayoutError, "^the zip holds more than its"),
        (zipped(("amex.zip", _INNER, _S)), {}, UnknownLayoutError, "^the zip holds no member matching"),
        (zipped(("amex.zip", _INNER, _D)), _NESTED, UnknownLayoutError, "^the zip holds no member matching"),
        (zipped(("amex.zip", zipped(("y.csv", b"", _D)), _S)), _NESTED, UnknownLayoutError, "^the zip holds no member"),
        (
            zipped(("all.zip", zipped(("amex.zip", _INNER, _S)), _S)),
            _NESTED,
            ReadError,
            r"^the zip's 'amex\.zip' is a zip in the zip stored in the zip, which is not read$",
        ),
        (
            damaged(zipped(("amex.zip", _INNER, _S)), 14, bytes(4)),
            _NESTED,
            CorruptArchiveError,
            r"^the zip's 'amex\.zip' does not match its CRC-32 and size: it is damaged$",
        ),
        (
            zipped(("amex.zip", zipped(("x.csv", _TEXT, _D), ("y.csv", b"", _D)), _S)),
            _BOTH,
            UnknownLayoutError,
            r"^the zip holds more than its one member$",
        ),
        (
            zipped(("amex.zip", _INNER, _S), ("y.csv", b"", _D)),
            _BOTH,
            UnknownLayoutError,
            r"^the zip holds more than its one member$",
        ),
    ],
    ids=[
        "not-zip",
        "empty",
        "no-member",
        "bzip2",
        "stored-with-descriptor",
        "zip64",
        "name-not-utf8",
        "stored-crc",
        "size-past",
        "size-short",
        "bad-deflate",
        "cut-in-header",
        "cut-deflated",
        "cut-stored",
        "cut-between",
        "alone-cut-after",
        "alone-cut-in-central",
        "alone-two",
        "stored-zip-not-nested",
        "nested-deflated-zip",
        "nested-no-member",
        "nested-twice",
        "nested-stored-crc",
        "both-inner-two",
        "both-outer-two",
    ],
)
async def test_a_zip_that_is_not_the_member_raises(
    body: bytes, switches: dict[str, bool], error: type[ReadError], says: str
) -> None:
    with pytest.raises(ReadError, match=says) as raised:
        await _read(body, **switches)
    assert raised.type is error


@pytest.mark.parametrize("member", ["x.csv", re.compile(rb"x\.csv"), None], ids=["str", "bytes", "none"])
def test_a_member_that_is_no_pattern_of_str_raises_at_the_call(member: object) -> None:
    with pytest.raises(LayoutError, match=r"^stream_zip reads the member whose whole name fullmatches a compiled "):
        stream_zip(chunked(_INNER, 7), member=typing.cast("typing.Any", member))
    with pytest.raises(LayoutError, match=r"^Zip reads the member whose whole name fullmatches a compiled pattern "):
        Zip(typing.cast("typing.Any", member))
