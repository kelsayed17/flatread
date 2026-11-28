"""Tests for :func:`flatread.next.stream_zip`: one member of a zip, its bytes handed on as an async download arrives."""

import io
import random
import re
import struct
import typing
import zipfile
import zlib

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
#: A local header's flag: its CRC-32 and sizes follow its data, in a data descriptor.
_DESCRIBED = 0x08
#: A central directory's signature, then bytes enough: all a forward read reads of a zip past its members.
_DIRECTORY = b"PK\x01\x02" + bytes(64)


async def _read(body: bytes, *, alone: bool = False, nested: bool = False) -> bytes:
    return b"".join([text async for text in stream_zip(chunked(body, 7), member=_CSV, alone=alone, nested=nested)])


async def _drained(stream: AsyncIterator[bytes]) -> None:
    async for _ in stream:
        pass


class _Download:
    """*body* arriving *size* bytes a chunk, as an HTTP client's async chunks do, each chunk fetched counted."""

    def __init__(self, body: bytes, size: int) -> None:
        self.body, self.size, self.fetched = body, size, 0

    async def chunks(self) -> AsyncIterator[bytes]:
        for at in range(0, len(self.body), self.size):
            self.fetched += 1
            yield self.body[at : at + self.size]


def _local(name: str, data: bytes, method: int, *, flags: int = 0, sizes: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    """Return a member's local header, stating its CRC-32 and *sizes*, then its *data*: as a writer streams one."""
    encoded = name.encode()
    return struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, method, 0, 0, *sizes, len(encoded), 0) + encoded + data


def _descriptor(text: bytes, data: bytes, *, signed: bool, wide: bool) -> bytes:
    """Return the data descriptor of a member of *text* written as *data*: its sizes of 8 bytes where *wide*."""
    sizes = struct.pack("<QQ" if wide else "<II", len(data), len(text))
    return (b"PK\x07\x08" if signed else b"") + struct.pack("<I", zlib.crc32(text)) + sizes


def _deflated(text: bytes) -> bytes:
    deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return deflate.compress(text) + deflate.flush()


@pytest.mark.parametrize(
    ("method", "described"),
    [(_D, False), (_S, False), (_D, True)],
    ids=["deflated", "stored", "deflated with descriptors"],
)
async def test_the_member_is_found_past_the_members_before_it(method: int, *, described: bool) -> None:
    skipped = _D if described else _S  # a stored member zipfile streams states its size after its data alone: below
    body = zipped(
        ("a.txt", b"skip" * 99, skipped), ("b.txt", b"skip" * 99, _D), ("dir/x.csv", _TEXT, method), described=described
    )
    assert await _read(body) == _TEXT


async def test_a_descriptor_without_its_signature_reads() -> None:
    """APPNOTE 4.3.9.3: a writer may leave out a descriptor's signature; a forward read needs no offsets."""
    body = zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D), described=True)
    assert await _read(body.replace(b"PK\x07\x08", b"")) == _TEXT


@pytest.mark.parametrize("signed", [True, False], ids=["signed", "unsigned"])
async def test_a_descriptor_of_8_byte_sizes_reads(*, signed: bool) -> None:
    """As java.util.zip writes one past 4 GiB, with no zip64 record, and a zip64 writer one of any size."""
    data = _deflated(_TEXT)
    member = _local("x.csv", data, _D, flags=_DESCRIBED) + _descriptor(_TEXT, data, signed=signed, wide=True)
    before = _local("a.txt", data, _D, flags=_DESCRIBED) + _descriptor(_TEXT, data, signed=signed, wide=True)
    assert await _read(before + member + _DIRECTORY) == _TEXT
    nothing = _deflated(b"")
    empty = _local("empty.txt", nothing, _D, flags=_DESCRIBED) + _descriptor(b"", nothing, signed=signed, wide=True)
    assert await _read(empty + member + _DIRECTORY) == _TEXT  # its sizes, 2 and 0, read as 4-byte ones too: not so


@pytest.mark.parametrize("method", [_S, _D], ids=["stored", "deflated"])
async def test_a_zip64_member_reads(method: int) -> None:
    assert await _read(zipped(("a.txt", b"skip", method), ("x.csv", _TEXT, method), zip64=True)) == _TEXT
    assert await _read(zipped(("x.csv", _TEXT, _D), described=True, zip64=True)) == _TEXT  # its descriptor's, wide


@pytest.mark.parametrize("method", [_S, _D], ids=["stored", "deflated"])
async def test_a_member_with_a_descriptor_reads_by_the_sizes_its_header_states_beside_it(method: int) -> None:
    """As Info-ZIP streams one, its sizes in its header and its descriptor.

    A stored one whose header states none is refused, below, an empty one too: read forward, its data may open as an
    empty member's descriptor would.
    """
    data = _TEXT if method == _S else _deflated(_TEXT)
    body = _local("x.csv", data, method, flags=_DESCRIBED, sizes=(zlib.crc32(_TEXT), len(data), len(_TEXT)))
    assert await _read(body + _descriptor(_TEXT, data, signed=True, wide=False) + _DIRECTORY) == _TEXT


@pytest.mark.parametrize("signed", [True, False], ids=["signed", "unsigned"])
async def test_a_descriptor_and_the_next_record_s_signature_are_all_a_read_waits_for(*, signed: bool) -> None:
    """The read stops once they arrive: the next chunk, past them, is never fetched."""
    data = _deflated(_TEXT)
    member = _local("x.csv", data, _D, flags=_DESCRIBED) + _descriptor(_TEXT, data, signed=signed, wide=False)
    body, fetched = member + _DIRECTORY, 0

    async def download() -> AsyncIterator[bytes]:
        nonlocal fetched
        for chunk in (body[: len(member) + 4], body[len(member) + 4 :]):
            fetched += 1
            yield chunk

    assert (b"".join([text async for text in stream_zip(download(), member=_CSV)]), fetched) == (_TEXT, 1)


async def test_an_encrypted_member_before_it_is_passed_by_its_size() -> None:
    """As its header states it, beside its descriptor too, as Info-ZIP writes one."""
    body = damaged(zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D)), 6, b"\x01\x00")  # bit 0: encrypted
    assert await _read(body) == _TEXT
    secret = bytes(18)  # its encryption header, then its encrypted text
    sizes = (zlib.crc32(b"secret"), len(secret), len(b"secret"))
    before = _local("a.txt", secret, _D, flags=_DESCRIBED | 0x01, sizes=sizes)
    before += _descriptor(b"secret", secret, signed=True, wide=False)
    member = _local("x.csv", _TEXT, _S, sizes=(zlib.crc32(_TEXT), len(_TEXT), len(_TEXT)))
    assert await _read(before + member + _DIRECTORY) == _TEXT


async def test_the_member_arrives_in_steps_and_the_rest_of_the_zip_is_never_fetched() -> None:
    download = _Download(zipped(("x.csv", bytes(8 << 20), _D), ("after.bin", bytes(1 << 20), _S)), 1 << 12)
    with zipfile.ZipFile(io.BytesIO(download.body)) as archive:
        end = archive.getinfo("after.bin").header_offset  # where the member asked for ends
    steps = [len(text) async for text in stream_zip(download.chunks(), member=_CSV)]
    assert (sum(steps), max(steps)) == (8 << 20, 1 << 20)  # a MiB a step at most, however much a chunk inflates to
    assert (download.fetched - 1) * download.size < end + 4  # no chunk past the next record's signature was fetched


@pytest.mark.parametrize("method", [_S, _D], ids=["stored", "deflated"])
async def test_a_member_arriving_in_one_chunk_is_handed_on_a_mib_at_a_time(method: int) -> None:
    download = _Download(zipped(("x.csv", bytes(3 << 20), method)), 1 << 30)
    steps = [len(text) async for text in stream_zip(download.chunks(), member=_CSV)]
    assert (download.fetched, sum(steps), max(steps)) == (1, 3 << 20, 1 << 20)


@pytest.mark.parametrize("method", [_S, _D], ids=["stored", "deflated"])
async def test_the_member_is_handed_on_as_its_chunks_arrive_never_held(method: int) -> None:
    """Each piece is yielded before the chunks after it are fetched: a chunk's or a step's bytes are held, no more."""
    text = random.Random(0).randbytes(1 << 18)  # noqa: S311 (bytes that deflate to their own size, no secret)
    download = _Download(zipped(("x.csv", text, method)), 1 << 12)
    fetched = [download.fetched async for _ in stream_zip(download.chunks(), member=_CSV)]
    assert fetched[0] == 1  # the first piece came from the first chunk, not after the member's last
    assert len(set(fetched)) > download.fetched // 2  # and the others as their chunks came, not all at its end


async def test_a_member_ending_where_a_chunk_ends_is_whole_before_the_next_chunk_is_fetched() -> None:
    """The inflater may hold text once it has the member's last byte, its step's MiB full: it is drained first."""
    for size in range(1 << 20, (1 << 20) + 32):  # some sizes leave zlib holding text there, others none
        body = zipped(("x.csv", bytes(size), _D))
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            end = 30 + len("x.csv") + archive.getinfo("x.csv").compress_size
        fetched = 0

        async def download(body: bytes = body, end: int = end) -> AsyncIterator[bytes]:
            nonlocal fetched
            for chunk in (body[:end], body[end:]):
                fetched += 1
                yield chunk

        arrived = [(len(text), fetched) async for text in stream_zip(download(), member=_CSV)]
        assert (sum(length for length, _ in arrived), arrived[-1][1]) == (size, 1), size


async def test_bytes_within_a_deflated_member_s_stated_size_past_its_stream_are_passed() -> None:
    """As zipfile passes them: the data is as long as its header states, the stream within it."""
    data = _deflated(_TEXT) + bytes(10)
    member = _local("x.csv", data, _D, sizes=(zlib.crc32(_TEXT), len(data), len(_TEXT)))
    assert await _read(member + _local("y.csv", b"", _S) + _DIRECTORY) == _TEXT


async def test_a_member_inflating_past_its_stated_size_raises_at_its_first_step() -> None:
    """A zip bomb's member, its header stating 100 bytes, is refused on its first step, never all inflated."""
    download = _Download(damaged(zipped(("x.csv", bytes(16 << 20), _D)), 22, (100).to_bytes(4, "little")), 1 << 8)
    with pytest.raises(CorruptArchiveError, match=r"^the zip's 'x\.csv' inflates past the 100 bytes it states: it is "):
        await _drained(stream_zip(download.chunks(), member=_CSV))
    assert download.fetched <= 2  # of the 60 or so chunks its deflated bytes fill


async def test_the_member_is_the_one_whose_whole_name_the_pattern_matches() -> None:
    """``tax.csv`` holds the pattern's text and ``x.csv.bak`` opens with it, but neither is wholly matched."""
    body = zipped(("tax.csv", b"tax\n", _D), ("x.csv.bak", b"bak\n", _D), ("x.csv", b"x\n", _D))
    assert await _read(body) == b"x\n"


async def test_the_first_member_matching_is_read() -> None:
    """The read stops at its end, so a later one is never seen; under *alone* it raises, below."""
    assert await _read(zipped(("old/x.csv", b"old\n", _D), ("new/x.csv", b"new\n", _D))) == b"old\n"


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


async def test_with_nested_each_zip_stored_in_the_zip_is_read_in_its_place() -> None:
    """The member may be in the zip or in any zip stored in it, ``.ZIP`` too: SEC's archives store a month so."""
    other = zipped(("y.csv", b"y\n", _D))
    assert await _read(zipped(("readme.txt", b"hi", _D), ("amex.zip", _INNER, _S)), nested=True) == _TEXT
    assert await _read(zipped(("amex.zip", _INNER, _S)), alone=True, nested=True) == _TEXT
    body = zipped(("a.zip", other, _S), ("B.ZIP", _INNER, _S), ("c.zip", other, _S))
    assert await _read(body, nested=True) == _TEXT
    assert await _read(zipped(("a.zip", other, _S), ("x.csv", _TEXT, _D)), alone=True, nested=True) == _TEXT
    assert await _read(zipped(("notes.zip", b"not a zip", _S), ("x.csv", _TEXT, _D)), nested=True) == _TEXT
    assert await _read(zipped(("tiny.zip", b"PK", _S), ("x.csv", _TEXT, _D)), nested=True) == _TEXT  # too short
    sizes = (zlib.crc32(_INNER), len(_INNER), len(_INNER))  # Info-ZIP's, streamed: its size beside its descriptor
    piped = _local("amex.zip", _INNER, _S, flags=_DESCRIBED, sizes=sizes) + _descriptor(
        _INNER, _INNER, signed=True, wide=False
    )
    assert await _read(piped + _DIRECTORY, nested=True) == _TEXT


@pytest.mark.parametrize(
    ("body", "member"),
    [
        (damaged(_INNER, 14, bytes(4)), "x.csv"),
        (damaged(zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D), described=True), 6, b"\x09\x00"), "a.txt"),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 1], "x.csv"),
        (_INNER[:40], "x.csv"),
        (zipped(("y.csv", _TEXT, _D)), None),
    ],
    ids=["the-member", "one-before-it", "cut-after-it", "cut-inside-it", "none"],
)
async def test_an_error_of_one_member_names_it(body: bytes, member: str | None) -> None:
    with pytest.raises(ReadError) as raised:
        await _read(body)
    assert raised.value.member == member


_NO_ZIP: typing.Final = r"^the body is not a zip: it does not open with a local file header$"
_NO_X: typing.Final = r"^the zip holds no member matching \(\?:\.\*/\)\?x\\\.csv$"
_X_DAMAGED: typing.Final = r"^the zip's 'x\.csv' does not match its CRC-32 and size: it is damaged$"
_X_FOLLOWED: typing.Final = r"^the zip's 'x\.csv' is followed by no zip record: it is damaged$"
_INFLATE: typing.Final = r"' will not inflate: Error -3 while decompressing data: [a-z ]+$"  # zlib's own words
_CUT_INSIDE: typing.Final = r"^the zip was cut: it ends inside a member$"
_CUT_AFTER: typing.Final = r"^the zip was cut: it ends after its member$"
_MORE: typing.Final = r"^the zip holds more than its one member$"
_STORED_DESCRIBED: typing.Final = (
    r" is stored with its size in a data descriptor after its data, whose end is not found$"
)
_ALONE: typing.Final = {"alone": True}
_NESTED: typing.Final = {"nested": True}
_BOTH: typing.Final = {"alone": True, "nested": True}
_DESCRIBED_INNER = zipped(("x.csv", _TEXT, _D), described=True)
_DESCRIPTOR_AT = _DESCRIBED_INNER.index(b"PK\x07\x08")
#: An empty zip64 zip: its zip64 end record, that record's locator, and its end record.
_EMPTY64 = b"PK\x06\x06" + bytes(52) + b"PK\x06\x07" + bytes(16) + b"PK\x05\x06" + bytes(18)
#: A stored member's data that opens as an empty member's descriptor would, then a member planted after it.
_PLANTED = b"\x01\x02\x03\x04" + bytes(8) + _local("x.csv", b"planted\n", _S, sizes=(zlib.crc32(b"planted\n"), 8, 8))
_A_MIB = _deflated(bytes(1 << 20))


@pytest.mark.parametrize(
    ("body", "switches", "error", "says"),
    [
        (b"<html>", {}, CorruptArchiveError, _NO_ZIP),
        (b"", {}, CorruptArchiveError, _NO_ZIP),
        (zipped(), {}, UnknownLayoutError, _NO_X),  # its end record alone
        (_EMPTY64, {}, UnknownLayoutError, _NO_X),
        (zipped(("y.csv", _TEXT, _D)), {}, UnknownLayoutError, _NO_X),
        (
            zipped(("x.csv", _TEXT, zipfile.ZIP_BZIP2)),
            {},
            ReadError,
            r"^the zip's 'x\.csv' is compressed by method 12, which is not read$",
        ),
        (damaged(_INNER, 6, b"\x01\x00"), {}, ReadError, r"^the zip's 'x\.csv' is encrypted, which is not read$"),
        (
            damaged(zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D)), 6, b"\x00\x20"),
            {},
            ReadError,
            r"^the zip's 'a\.txt' is encrypted, which is not read$",  # bit 13: its header masked, its sizes no guide
        ),
        (
            damaged(zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D), described=True), 6, b"\x09\x00"),
            {},
            ReadError,
            r"^the zip's 'a\.txt' is encrypted, which is not read$",  # its end is found only by inflating it
        ),
        (
            zipped(("a.txt", b"skip", _S), ("x.csv", _TEXT, _D), described=True),
            {},
            ReadError,
            "'a.txt'" + _STORED_DESCRIBED,
        ),
        (zipped(("x.csv", _TEXT, _S), described=True, zip64=True), {}, ReadError, "'x.csv'" + _STORED_DESCRIBED),
        (
            zipped(("e.txt", b"", _S), ("x.csv", _TEXT, _D), described=True),
            {},
            ReadError,
            "'e.txt'" + _STORED_DESCRIBED,
        ),
        (zipped(("x.csv", b"", _S), described=True), {}, ReadError, "'x.csv'" + _STORED_DESCRIBED),
        (
            zipped(("x.csv", bytes(12) + b"PK\x03\x04" + bytes(26), _S), described=True),
            {},
            ReadError,
            "'x.csv'" + _STORED_DESCRIBED,  # its data opens as an empty member's descriptor and a record would
        ),
        (
            zipped(("a.bin", _PLANTED, _S), ("x.csv", _TEXT, _D), described=True),
            {},
            ReadError,
            "'a.bin'" + _STORED_DESCRIBED,
        ),
        (
            damaged(damaged(_INNER, 6, b"\x00\x08"), 30, b"\xff.csv"),  # bit 11: its name is UTF-8
            {},
            EncodingError,
            r"^the zip's member name b'\\xff\.csv' is not the UTF-8 its flags state$",
        ),
        (damaged(zipped(("x.csv", _TEXT, _S)), 14, bytes(4)), {}, CorruptArchiveError, _X_DAMAGED),
        (damaged(zipped(("x.csv", _TEXT, _S)), 14, bytes(12)), {}, CorruptArchiveError, _X_FOLLOWED),  # read as empty
        (damaged(_DESCRIBED_INNER, 6, bytes(4)), {}, CorruptArchiveError, _X_FOLLOWED),  # flags and method: stored
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 1] + b"junk", {}, CorruptArchiveError, _X_FOLLOWED),
        (
            damaged(zipped(("a.txt", b"skip" * 99, _S), ("x.csv", _TEXT, _D)), 18, (397).to_bytes(4, "little")),
            {},
            CorruptArchiveError,
            r"^the zip's 'a\.txt' is followed by no zip record: it is damaged$",  # its size one byte past its data
        ),
        (
            damaged(_INNER, 22, bytes(4)),
            {},
            CorruptArchiveError,
            r"^the zip's 'x\.csv' inflates past the 0 bytes it states: it is damaged$",
        ),
        (damaged(_INNER, 24, b"\x01"), {}, CorruptArchiveError, _X_DAMAGED),
        (
            _local("x.csv", _A_MIB, _D, flags=_DESCRIBED, sizes=(0, len(_A_MIB), 100))
            + _descriptor(bytes(1 << 20), _A_MIB, signed=True, wide=False)
            + _DIRECTORY,
            {},
            CorruptArchiveError,
            r"^the zip's 'x\.csv' inflates past the 100 bytes it states: it is damaged$",  # beside its descriptor
        ),
        (
            damaged(_INNER, 18, (5).to_bytes(4, "little")),  # of its 15
            {},
            CorruptArchiveError,
            r"^the zip's 'x\.csv' does not end in the 5 bytes its header states: it is damaged$",
        ),
        (damaged(_INNER, 18, (20).to_bytes(4, "little")), {}, CorruptArchiveError, _X_FOLLOWED),  # 5 past its 15
        (damaged(_DESCRIBED_INNER, _DESCRIPTOR_AT + 12, b"\x01"), {}, CorruptArchiveError, _X_DAMAGED),  # its size's
        (damaged(_INNER, 30 + 5, b"\xff" * 8), {}, CorruptArchiveError, r"^the zip's 'x\.csv" + _INFLATE),
        (
            damaged(zipped(("a.txt", b"skip" * 99, _D), ("x.csv", _TEXT, _D), described=True), 30 + 5, b"\xff" * 8),
            {},
            CorruptArchiveError,
            r"^the zip's 'a\.txt" + _INFLATE,  # a member skipped by inflating it is named too
        ),
        (_INNER[:20], {}, TruncatedFileError, _CUT_INSIDE),
        (_INNER[:40], {}, TruncatedFileError, _CUT_INSIDE),
        (zipped(("x.csv", _TEXT, _S))[:60], {}, TruncatedFileError, _CUT_INSIDE),
        (_DESCRIBED_INNER[: _DESCRIPTOR_AT + 10], {}, TruncatedFileError, _CUT_INSIDE),
        (
            zipped(("a.txt", b"x", _S))[: 30 + 5 + 1],
            {},
            TruncatedFileError,
            r"^the zip was cut: it ends after a member$",
        ),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 1], {}, TruncatedFileError, _CUT_AFTER),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 1], _ALONE, TruncatedFileError, _CUT_AFTER),
        (zipped(("x.csv", b"x", _S))[: 30 + 5 + 3], _ALONE, TruncatedFileError, _CUT_AFTER),
        (zipped(("x.csv", _TEXT, _D), ("y.csv", b"", _D)), _ALONE, UnknownLayoutError, _MORE),
        (zipped(("old/x.csv", b"old\n", _D), ("new/x.csv", b"new\n", _D)), _ALONE, UnknownLayoutError, _MORE),
        (damaged(zipped(("x.csv", _INNER, _S)), 14, bytes(12)), _ALONE, UnknownLayoutError, _MORE),  # read short
        (zipped(("amex.zip", _INNER, _S)), {}, UnknownLayoutError, _NO_X),
        (zipped(("amex.zip", _INNER, _D)), _NESTED, UnknownLayoutError, _NO_X),
        (zipped(("amex.zip", zipped(("y.csv", b"", _D)), _S)), _NESTED, UnknownLayoutError, _NO_X),
        (zipped(("amex.zip", zipped(), _S)), _NESTED, UnknownLayoutError, _NO_X),
        (zipped(("amex.zip", _EMPTY64, _S)), _NESTED, UnknownLayoutError, _NO_X),
        (
            zipped(("amex.zip", _INNER[:40], _S)),
            _NESTED,
            CorruptArchiveError,
            r"^the zip's 'amex\.zip' is a zip cut short: it is damaged$",  # the download was whole
        ),
        (zipped(("amex.zip", _INNER, _S))[: 30 + 8 + 40], _NESTED, TruncatedFileError, _CUT_INSIDE),  # it was not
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
            _MORE,
        ),
        (zipped(("amex.zip", _INNER, _S), ("y.csv", b"", _D)), _BOTH, UnknownLayoutError, _MORE),
    ],
    ids=[
        "not-zip",
        "empty",
        "empty-zip",
        "empty-zip64",
        "no-member",
        "bzip2",
        "encrypted",
        "masked-before",
        "encrypted-described-before",
        "stored-with-descriptor",
        "stored-zip64-with-descriptor",
        "stored-with-descriptor-empty-before",
        "stored-with-descriptor-empty",
        "stored-with-descriptor-planted",
        "stored-with-descriptor-planted-before",
        "name-not-utf8",
        "stored-crc",
        "stored-sizes-zeroed",
        "described-read-as-stored",
        "junk-after",
        "size-before-wrong",
        "size-past",
        "size-short",
        "described-past-its-stated-size",
        "deflated-past-its-size",
        "deflated-short-of-its-size",
        "descriptor-size",
        "bad-deflate",
        "bad-deflate-skipped",
        "cut-in-header",
        "cut-deflated",
        "cut-stored",
        "cut-in-descriptor",
        "cut-between",
        "cut-after",
        "alone-cut-after",
        "alone-cut-in-central",
        "alone-two",
        "alone-two-matching",
        "alone-read-short",
        "stored-zip-not-nested",
        "nested-deflated-zip",
        "nested-no-member",
        "nested-empty-zip",
        "nested-empty-zip64",
        "nested-cut-short",
        "nested-download-cut",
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
