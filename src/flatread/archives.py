"""The containers a file is published in, each handing the file to the reader it is composed with.

:class:`ZippedFile` is one member of a zip, and :class:`ZippedOrBare` one member or the bare file; :class:`ZippedFiles`
a table published in parts, every member of a zip (a file a day of a month), read in name order and concatenated, a
field its members' names state on their rows. Each opens the body and hands the file's bytes to the reader it is
composed with, listed after it (``class _HouseZip(ZippedFile[RowT], XmlFile[RowT])``), so any reader reads a zipped
file. :class:`Transcoded` reads a file written in a legacy encoding (EIA's Windows-1252, with a DOS end-of-file byte)
as UTF-8 by the reader listed after it. :class:`StreamedZip` is one member of a zip arriving as a stream, its text
yielded as it inflates, for a file too large to hold. :func:`zipped_member` returns a zip's one member of a name as
bytes, for a format whose member is no table (a JSON document).

Each zip read whole (all but :class:`StreamedZip`'s) raises ``ReadError`` for what :mod:`zipfile` refuses or fails on
(a name that is not the UTF-8 its flag claims, an encrypted member, a compression method or feature it lacks, a
damaged deflate, bzip2 or LZMA stream, a header pointing outside the body), for a central directory listing a name
twice, and for members inflating past :data:`_INFLATED_MAX` bytes in all; :class:`StreamedZip` raises it for what it
lists.
"""

import codecs
import collections
import dataclasses
import io
import lzma
import re
import struct
import typing
import zipfile
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Sequence
from typing import IO, Final

import msgspec
import polars as pl

from flatread.core import Column, File, _decoded, _second, _stated
from flatread.errors import (
    CorruptArchiveError,
    EncodingError,
    LayoutError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)

__all__ = ["StreamedZip", "Transcoded", "ZippedFile", "ZippedFiles", "ZippedOrBare", "zip_names", "zipped_member"]

#: The most bytes a body's zip members may inflate to, in all: a body past it is refused, not read into memory.
_INFLATED_MAX: Final = 1 << 30
#: What :mod:`zipfile` raises opening or inflating a damaged or unsupported zip, besides ``BadZipFile``: ``ValueError``
#: (a name that is not its flag's UTF-8, a header offset outside the body), ``RuntimeError`` (an encrypted member),
#: ``NotImplementedError`` (a method, version or flag it lacks), ``OSError`` (bzip2), ``LZMAError``, ``zlib.error`` and
#: ``EOFError`` (a cut stream).
_UNZIP_ERRORS: Final = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    OSError,
    RuntimeError,
    NotImplementedError,
    ValueError,
)


class Transcoded[RowT: msgspec.Struct](File[RowT]):
    """A file written in a legacy encoding (EIA's Windows-1252), read as UTF-8 by the reader the format lists after it.

    A format subclasses it with its reader and names :attr:`_encodings`; a body that none of them decodes raises
    ``ReadError``. :attr:`_eof` is a byte the file ends with after its last line (DOS's end-of-file mark), dropped.
    """

    #: The codecs the body may be written in, tried in order (SEC's: ``("utf-8", "latin-1")``); each format's subclass
    #: sets them. ``utf-16`` is tried only on a body that opens with its byte-order mark, as any even-length body
    #: decodes as UTF-16 without one.
    _encodings: typing.ClassVar[Sequence[str]]
    #: Whether a byte the last of :attr:`_encodings` does not decode is read as U+FFFD, not refused: a format whose
    #: prose may hold a stray byte (New York Fed's nowcast releases) sets it.
    _lossy: typing.ClassVar[bool] = False
    #: A byte the file may end with, after its last line, which is no part of it.
    _eof: typing.ClassVar[bytes] = b""

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        encodings = getattr(self, "_encodings", None)
        if encodings is None or isinstance(encodings, (str, bytes)) or len(encodings) == 0:
            msg = f"the {type(self).__name__} format names no _encodings, the codecs its body may be written in"
            raise LayoutError(msg)
        for encoding in encodings:
            try:
                codecs.lookup(encoding)
            except LookupError as e:
                msg = f"the {type(self).__name__} format's encoding {encoding!r} is no codec Python reads"
                raise LayoutError(msg) from e

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        return super()._read(_decoded(body.removesuffix(self._eof), self._encodings, lossy=self._lossy).encode())


class ZippedFile[RowT: msgspec.Struct](File[RowT]):
    r"""A file published as one member of a zip, read by the reader the format lists after this class.

    A format subclasses it with its reader and names the member: :attr:`_member`, the regex the member's whole name
    matches, folders and all (``(?:.*/)?x\.csv`` finds ``x.csv`` in any folder), and :attr:`_members`, how many members
    the zip holds where the format fixes it. A body that is no zip, a zip of another count, no member or several
    matching, and what the module refuses of every zip (a name listed twice, a member that will not inflate or that
    inflates past :data:`_INFLATED_MAX`) raise ``ReadError``, naming the zip's members or the member.
    """

    #: The regex the member's whole name matches; each format's subclass (or its constructor, SEC's) sets it.
    _member: re.Pattern[str]
    #: How many members the zip holds, where the format fixes it: ``None`` takes any number.
    _members: typing.ClassVar[int | None] = None

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        if not isinstance(getattr(self, "_member", None), re.Pattern):
            msg = f"the {type(self).__name__} format names no _member, the regex its member's whole name matches"
            raise LayoutError(msg)

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        return self._inner(*zipped_member(body, self._member, self._members))

    def _inner(self, name: str, member: bytes) -> pl.DataFrame:
        """Read the member *name*, inflated: by the reader listed after this class, unless a format picks by *name*."""
        del name
        return super()._read(member)


class ZippedOrBare[RowT: msgspec.Struct](ZippedFile[RowT]):
    """A file published as the one member of a zip, or bare: a body with no member matching :attr:`_member` is the file.

    A body that is no zip (``BadZipFile``), or a zip of other names (a workbook is a zip of its parts), is read whole,
    as a member named ``""``; a zip :mod:`zipfile` opens only to fail on (a name that is not its flag's UTF-8) raises
    ``ReadError``, and a zip with a member matching is read as :class:`ZippedFile` reads it. Format hooks as
    :class:`ZippedFile`'s.
    """

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                zipped = any(self._member.fullmatch(name) for name in archive.namelist())
        except zipfile.BadZipFile:
            zipped = False
        except _UNZIP_ERRORS as e:
            msg = f"the body is a zip that will not open: {e}"
            raise CorruptArchiveError(msg) from e
        return super()._read(body) if zipped else self._inner("", body)


class ZippedFiles[RowT: msgspec.Struct](File[RowT]):
    r"""A table published as a zip of its parts (a file a day, a file a month), read by the reader listed after it.

    Every member's whole name matches :attr:`_member` (a member of another name is not the table's), and each is read
    as one file by the reader, in name order, the parts concatenated: ``class _Month(ZippedFiles[RowT],
    CsvFile[RowT])``. A group of :attr:`_member` named for a field states that field on its member's rows (the day a
    file's name writes), a field no column holds, which takes no ``Label``; its text is typed as the field (a date by
    its ``Format``). Only a reader that lays out its columns (:meth:`File._layout`: a CSV, a sheet) reads a member
    without the stated fields. :meth:`_part` checks a part against its name. A zip of no member, members inflating past
    :data:`_INFLATED_MAX` bytes in all, and what :class:`ZippedFile` refuses raise ``ReadError``.
    """

    #: The regex every member's whole name matches; each format's subclass sets it.
    _member: typing.ClassVar[re.Pattern[str]]
    #: How many members the zip holds, where the format fixes it: ``None`` takes any number.
    _members: typing.ClassVar[int | None] = None

    @typing.override
    def _stated_fields(self) -> frozenset[str]:
        if not isinstance(member := getattr(self, "_member", None), re.Pattern) or not isinstance(member.pattern, str):
            msg = f"the {type(self).__name__} format names no _member, the regex its members' names match (from str)"
            raise LayoutError(msg)
        if stray := member.groupindex.keys() - set(self._fields):
            msg = f"the _member groups {sorted(stray)} name no field of {self._row.__name__}"
            raise LayoutError(msg)
        return super()._stated_fields() | member.groupindex.keys()

    @typing.override
    def _check_switches(self) -> None:
        super()._check_switches()
        self._stated_fields()  # refuses an unset _member, or a group naming no field, whatever the reader

    @typing.override
    def _label(self, name: str) -> str | None:
        return name if name in self._stated_fields() else super()._label(name)

    @typing.override
    def _layout(self, header: Sequence[str]) -> Sequence[Column] | None:
        columns = super()._layout(header) or self._columns
        stated = self._stated_fields()
        return [column for column in columns if column.field not in stated]

    def _part(self, name: re.Match[str], part: pl.DataFrame) -> pl.DataFrame:
        """Return the *part* read from the member *name* matched: as read, unless a format checks it by its name."""
        del name
        return part

    @typing.override
    def _read(self, body: bytes) -> pl.DataFrame:
        stated = [column for column in self._columns if column.field in self._member.groupindex]
        # a field read across two columns has the second before the join; a given field is no column yet
        order = [*self._fields, *(_second(field) for field in self._joined)]
        parts = []
        with _unzipped(body, self._members) as archive:
            names = archive.namelist()
            matched = sorted(filter(None, map(self._member.fullmatch, names)), key=lambda match: match.string)
            if not names or len(matched) != len(names):
                msg = f"the zip holds {names!r}, not one or more members, each matching {self._member.pattern}"
                raise UnknownLayoutError(msg)
            if (size := sum(archive.getinfo(match.string).file_size for match in matched)) > _INFLATED_MAX:
                msg = f"the zip's members inflate to {size} bytes in all, over {_INFLATED_MAX}"
                raise ReadError(msg)
            for match in matched:
                part = super()._read(_inflated(archive, match.string))
                try:
                    given = [_stated(column, match[column.field], part.height, "cell") for column in stated]
                except LayoutError:  # a reader declared wrong stays one: no ValueError below relabels it
                    raise
                except ValueError as e:
                    msg = f"the member {match[0]!r} states its rows' {e}"
                    raise ReadError(msg) from e
                part = part.with_columns(given)
                parts.append(self._part(match, part.select(name for name in order if name in part.columns)))
        return pl.concat(parts)


def zip_names(body: bytes) -> list[str]:
    """Return the names of the zip *body*'s members, in the order its central directory lists them.

    The zip is opened as every reader here opens one: a body that is no zip, will not open, or lists a name twice
    raises ``ReadError``. For a format that picks its member by what the zip holds (the table's ``.xlsx``, else its
    ``.csv``), then reads it by its exact name: ``zipped_member(body, re.compile(re.escape(name)))``.
    """
    with _unzipped(body, None) as archive:
        return archive.namelist()


def zipped_member(body: bytes, member: re.Pattern[str], members: int | None = None) -> tuple[str, bytes]:
    """Return the name and inflated bytes of the one member of the zip *body* whose whole name matches *member*.

    For a zip whose member is no table (treasury's ``cslt.zip`` of one ``cslt.json``); :class:`ZippedFile` reads a
    table's. *members*, :attr:`ZippedFile._members`. Raises ``ReadError`` as :class:`ZippedFile` does.
    """
    with _unzipped(body, members) as archive:
        names = archive.namelist()
        found = [name for name in names if member.fullmatch(name)]
        if len(found) != 1:
            msg = f"the zip holds {len(found)} members matching {member.pattern}, not one: {names!r}"
            raise UnknownLayoutError(msg)
        return found[0], _inflated(archive, found[0])


def _unzipped(body: bytes, members: int | None) -> zipfile.ZipFile:
    """Open *body* as a zip of *members* members (any number for ``None``), each name listed once, or raise ReadError.

    A name listed twice is refused: zipfile would read its one member once per listing, a zip bomb of central
    directory entries.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except _UNZIP_ERRORS as e:
        msg = f"the body is not a zip: {e}"
        raise CorruptArchiveError(msg) from e
    try:
        names = _listed_once(archive)
    except CorruptArchiveError:
        archive.close()
        raise
    if members is not None and len(names) != members:
        archive.close()
        msg = f"the zip holds {names!r}, not {members} members"
        raise UnknownLayoutError(msg)
    return archive


def _listed_once(archive: zipfile.ZipFile) -> list[str]:
    """Return the zip's member names, or raise ReadError for a name it lists twice (a zip bomb of directory entries)."""
    names = archive.namelist()
    if len(set(names)) != len(names):
        twice = next(name for name, count in collections.Counter(names).items() if count > 1)
        msg = f"the zip lists {twice!r} more than once"
        raise CorruptArchiveError(msg)
    return names


def _inflated(archive: zipfile.ZipFile, name: str) -> bytes:
    """Return the zip's member *name* inflated, or raise ReadError for one past the cap or that will not inflate."""
    # zipfile inflates no more than the declared size, so checking it bounds the read
    if (size := archive.getinfo(name).file_size) > _INFLATED_MAX:
        msg = f"the zip's {name!r} inflates to {size} bytes, over {_INFLATED_MAX}"
        raise ReadError(msg)
    try:
        return archive.read(name)
    except _UNZIP_ERRORS as e:  # a damaged or cut stream, a CRC that fails, a method or feature zipfile lacks
        msg = f"the zip's {name!r} will not inflate: {e}"
        raise CorruptArchiveError(msg) from e


class _Inflating:
    """A zip member's stream whose reads raise ReadError naming it, for a member that will not inflate."""

    def __init__(self, name: str, stream: IO[bytes]) -> None:
        self._name = name
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        """Return up to *size* more bytes of the member, inflated (all of the rest for ``-1``)."""
        try:
            return self._stream.read(size)
        except _UNZIP_ERRORS as e:
            msg = f"the zip's {self._name!r} will not inflate: {e}"
            raise CorruptArchiveError(msg) from e


#: The zip records a forward read meets (PKWARE's APPNOTE 4.3.7, 4.3.9, 4.3.12, 4.3.14, 4.3.16): a local file header (30
#: bytes, then the name and the extra field), a data descriptor's optional signature, a central directory header, past
#: the members, and the end records, zip64's and the zip's own, all a zip of no member holds.
_LOCAL_HEADER: Final = struct.Struct("<IHHHHHIIIHH")
_LOCAL_SIGNATURE: Final = struct.pack("<I", 0x04034B50)
_DESCRIPTOR_SIGNATURE: Final = struct.pack("<I", 0x08074B50)
_CENTRAL_SIGNATURE: Final = struct.pack("<I", 0x02014B50)
#: The end records, zip64's and the zip's own, with one of which a zip of no member opens.
_ENDS: Final = frozenset({struct.pack("<I", 0x06064B50), struct.pack("<I", 0x06054B50)})
#: The marks a zip written to be split may open with (APPNOTE 8.5.3, 8.5.4): a split one's, and a spanned one's left
#: whole; neither is a record of its members.
_SPANNED: Final = frozenset({_DESCRIPTOR_SIGNATURE, b"PK00"})
#: Info-ZIP's Unicode Path extra record (APPNOTE 4.6.9): its version, the CRC-32 of the header's name, and the name
#: as UTF-8.
_UNICODE_PATH: Final = 0x7075
_UNICODE_PATH_HEAD: Final = struct.Struct("<BI")
#: The records that may follow a member's data and descriptor: the next member's, or the central directory's.
_RECORDS: Final = frozenset({_LOCAL_SIGNATURE, _CENTRAL_SIGNATURE})
_STORED: Final = 0
_DEFLATED: Final = 8
#: General-purpose flag bits: 0, 6 and 13, the member is encrypted (13: and its local header masked, its sizes 0); 3,
#: the CRC-32 and sizes follow the member's data in a descriptor; 11, the name is UTF-8.
_ENCRYPTED: Final = 0x2041
_MASKED: Final = 0x2000
_DESCRIBED: Final = 0x08
_UTF8_NAME: Final = 0x800
#: A local header's size that a zip64 record states in its place; an extra field's record opens with its header ID
#: and its data's size.
_ZIP64: Final = 0xFFFFFFFF
_EXTRA_RECORD: Final = struct.Struct("<HH")
#: The most text one inflate step yields, and the most data one step reads or inflates, so a member that inflates a
#: thousandfold, or arrives in one chunk, is still handed on in pieces.
_INFLATE_STEP: Final = 1 << 20
#: The data a member whose descriptor alone states its size is first fed to inflate, doubled at each step up to a
#: step's: a small member is read without a MiB of the chunk after it being read, and taken back, with it.
_FIRST_FEED: Final = 1 << 12
#: A data descriptor's layouts (APPNOTE 4.3.9), shortest first: where its CRC-32 starts, past its optional signature,
#: and the width of its sizes, 4 bytes or 8; the longest, its signature, the CRC-32, and both sizes of 8 bytes.
_DESCRIPTORS: Final = ((0, 4), (4, 4), (0, 8), (4, 8))
_DESCRIPTOR_MAX: Final = 24


class _Header(typing.NamedTuple):
    """The fields of a local file header a forward read uses (APPNOTE 4.3.7), its sizes a zip64 record's if any."""

    name: str
    flags: int
    method: int
    crc: int
    #: The data's size, as written.
    size: int
    #: The text's size, inflated.
    inflated_size: int


class _Forward:
    """A zip arriving as chunks, read forward only: exact reads, a peek, and a member's bytes as they arrive."""

    def __init__(self, chunks: AsyncIterable[bytes]) -> None:
        self._chunks = aiter(chunks)
        self._buffer = bytearray()
        self._at = 0  # where the bytes not yet read start in the buffer
        #: How many of the zip's bytes have been read.
        self.offset = 0

    async def _fill(self, size: int) -> bool:
        """Hold at least *size* bytes not yet read, unless the zip ends first."""
        while len(self._buffer) - self._at < size:
            if (chunk := await anext(self._chunks, None)) is None:
                return False
            del self._buffer[: self._at]  # the bytes read are dropped only as a chunk arrives
            self._at = 0
            self._buffer += chunk
        return True

    async def peek(self, size: int) -> bytes:
        """Return up to the next *size* bytes, leaving them unread: fewer only where the zip ends."""
        await self._fill(size)
        return bytes(self._buffer[self._at : self._at + size])

    async def read(self, size: int) -> bytes:
        """Return the next *size* bytes; a zip that ends first was cut, and raises."""
        if not await self._fill(size):
            msg = "the zip was cut: it ends inside a member"
            raise TruncatedFileError(msg)
        data = bytes(self._buffer[self._at : self._at + size])
        self._at += size
        self.offset += size
        return data

    def unread(self, size: int) -> None:
        """Take back the last *size* bytes read, still held as no chunk has arrived since: a stream's bytes past it."""
        self._at -= size
        self.offset -= size

    async def _arrived(self, most: int) -> bytes:
        """Return what is held, at most *most* bytes, waiting for a chunk if nothing is; the zip ending raises."""
        if self._at == len(self._buffer) and not await self._fill(1):
            msg = "the zip was cut: it ends inside a member"
            raise TruncatedFileError(msg)
        return await self.read(min(most, len(self._buffer) - self._at))

    async def stored(self, size: int) -> AsyncIterator[bytes]:
        """Yield the next *size* bytes as they arrive (a member's as written), a step's at most, none held."""
        while size:
            data = await self._arrived(min(size, _INFLATE_STEP))
            size -= len(data)
            yield data

    async def inflated(self, name: str, size: int | None) -> AsyncIterator[bytes]:
        """Yield the deflated member *name*'s text as it inflates, up to its end; what follows stays unread.

        *size* is its data's, as its header states it: no more is read, and a stream that does not end within it raises.
        Where the stream ends short of it, the bytes up to it are skipped, as :mod:`zipfile` skips them, unless a zip
        record follows the stream at once: its header overstated it. With ``None``, a descriptor after the data states
        it, so the data ends where the stream does.
        """
        if size == 0:  # no data, no stream: empty, as zipfile reads it
            return
        inflate = zlib.decompressobj(-zlib.MAX_WBITS)
        left, held, feed = size, False, _FIRST_FEED  # held: zlib may hold text it has not given, though no data
        while not inflate.eof:
            if inflate.unconsumed_tail or held:
                data = inflate.unconsumed_tail
            elif left == 0:
                msg = f"the zip's {name!r} does not end in the {size} bytes its header states: it is damaged"
                raise CorruptArchiveError(msg, member=name)
            elif left is None:
                data = await self._arrived(feed)
                feed = min(2 * feed, _INFLATE_STEP)
            else:
                data = await self._arrived(min(left, _INFLATE_STEP))
                left -= len(data)
            try:
                text = inflate.decompress(data, _INFLATE_STEP)
            except zlib.error as e:
                msg = f"the zip's {name!r} will not inflate: {e}"
                raise CorruptArchiveError(msg, member=name) from e
            held = len(text) == _INFLATE_STEP
            if text:
                yield text
        rest = len(inflate.unused_data)
        self.unread(rest)  # what followed the stream, read with it: a descriptor, or the zip after the member
        if left is None:
            return
        rest += left  # the data its header states past the stream's end
        if rest and await self.peek(len(_LOCAL_SIGNATURE)) not in _RECORDS:
            async for _ in self.stored(rest):
                pass

    async def local_header(self) -> _Header:
        """Read a local file header, its name and extra field; a name that is not the UTF-8 its flags state raises.

        The name is Info-ZIP's Unicode Path record's where it has one stating the header's own name, and ends at a NUL,
        as :mod:`zipfile` reads it.
        """
        fields = typing.cast("tuple[int, ...]", _LOCAL_HEADER.unpack(await self.read(_LOCAL_HEADER.size)))
        _, _, flags, method, _, _, crc, size, inflated_size, name_length, extra_length = fields
        raw = await self.read(name_length)
        name = _named(raw, flags)
        if not await self._fill(extra_length):
            msg = "the zip was cut: it ends inside a member"
            raise TruncatedFileError(msg, member=name)
        extra = await self.read(extra_length)
        name = (_unicode_path(extra, raw) or name).partition("\0")[0]
        size, inflated_size = _zip64_sizes(extra, size, inflated_size)
        if _ZIP64 in (size, inflated_size):  # a size a zip64 record states, in a header of none
            msg = f"the zip's {name!r} states its sizes in a zip64 record it does not have: it is damaged"
            raise CorruptArchiveError(msg, member=name)
        return _Header(name, flags, method, crc, size, inflated_size)

    async def descriptor(self, size: int, inflated_size: int | None) -> int | None:
        """Read the descriptor after a member whose data and text are *size* and *inflated_size* bytes: its CRC-32.

        A descriptor is the CRC-32 and both sizes, of 4 bytes each, or 8 (a zip64 member's, or one past 4 GiB as
        java.util.zip writes it), after an optional signature (APPNOTE 4.3.9): the layout whose sizes are the member's
        own is read, its data's alone where *inflated_size* is ``None``, and of two, the one a zip record follows. Each
        is looked at with no byte more than it and the next record's signature need, so a read stops as soon as it can.
        ``None`` where none is, the descriptor left unread.
        """
        read: tuple[int, int] | None = None  # the first layout stating the sizes: its length and its CRC-32
        cut = False  # whether the zip ended inside a layout, or the record after it
        for at, width in _DESCRIPTORS:
            end = at + 4 + 2 * width
            record = await self.peek(end + len(_LOCAL_SIGNATURE))
            cut = cut or len(record) < end + len(_LOCAL_SIGNATURE)
            if len(record) < end or (at and not record.startswith(_DESCRIPTOR_SIGNATURE)):
                continue
            data, text = (
                int.from_bytes(record[at + 4 : end - width], "little"),
                int.from_bytes(record[end - width : end], "little"),
            )
            if data != size or inflated_size not in {None, text}:
                continue
            crc = int.from_bytes(record[at : at + 4], "little")
            if record[end:] in _RECORDS:  # a zip record follows it: its layout is this one
                read = end, crc
                break
            read = read or (end, crc)
        if read is None:
            return None
        if cut:  # a longer layout, a record after it, could not arrive: the zip was cut inside it
            msg = "the zip was cut: it ends inside a member"
            raise TruncatedFileError(msg)
        await self.read(read[0])
        return read[1]


class StreamedZip:
    r"""One member of a zip arriving as an async stream of chunks, its text yielded as it inflates, then checked.

    It reads as ``flatread.next.stream_zip`` reads, which says what it refuses, each a ``ReadError``: its *alone* and
    *nested* are :attr:`_alone` and :attr:`_nested`. ../../docs/examples/streamed_zip.txt walks FINRA's April 2019 file
    record by record. A reader splits the text into what it reads (FINRA's line blocks) or joins it for a reader of
    whole bodies (SEC's CSVs).
    """

    #: Whether no member follows the member: the zip's central directory does (FINRA's monthly files). With
    #: :attr:`_nested`, none follows it in the zip stored in the zip, nor that zip in the zip.
    _alone: typing.ClassVar[bool] = False
    #: Whether each zip STORED in the zip (a ``.zip`` member) is read in its place, its members looked through as the
    #: zip's own, then the rest of it read to check its own CRC-32 and size. One level only: a zip stored in a stored
    #: zip raises.
    _nested: typing.ClassVar[bool] = False

    def __init__(self, member: re.Pattern[str]) -> None:
        r"""Read the member whose whole name matches *member*: ``(?:.*/)?x\.csv`` finds ``x.csv`` in any folder."""
        self._member = member

    async def inflated(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Yield the member's text as *chunks* arrive and it inflates, then check it; see the class."""
        async for text in _Streamed(self._member, alone=self._alone, nested=self._nested).inflated(chunks):
            yield text


@dataclasses.dataclass(frozen=True)
class _Streamed:
    """One member of a zip read forward as it arrives, as :class:`StreamedZip` and ``flatread.next.stream_zip`` read it.

    *member* is the pattern its whole name fullmatches; *alone* and *nested* are ``stream_zip``'s.
    """

    member: re.Pattern[str]
    alone: bool
    nested: bool

    def inflated(self, chunks: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
        """Return the member's text, yielded as *chunks* arrive and it inflates, then checked."""
        return self._read(_Forward(chunks))

    async def _read(self, archive: _Forward) -> AsyncIterator[bytes]:
        found: list[str] = []
        async for text in self._records(archive, found, inside=False):
            yield text
        if not found:
            msg = f"the zip holds no member matching {self.member.pattern}"
            raise UnknownLayoutError(msg)

    async def _records(self, archive: _Forward, found: list[str], *, inside: bool) -> AsyncIterator[bytes]:
        """Yield the member's text from *archive*, read record by record from its first, noting its name in *found*.

        The records end at the zip's directory, the member not found, or at the record after it, checked. *inside*,
        *archive* is a zip stored in the zip, which may store none in turn. An error a member's record raises names it.
        """
        name: str | None = None  # the member before the record read; none at the zip's first
        if await archive.peek(len(_LOCAL_SIGNATURE)) in _SPANNED:
            await archive.read(len(_LOCAL_SIGNATURE))
        while not found:
            record = await archive.peek(_LOCAL_HEADER.size)
            if not record.startswith(_LOCAL_SIGNATURE):
                if name is None and record[: len(_LOCAL_SIGNATURE)] not in _ENDS:  # a zip of no member opens so
                    msg = "the body is not a zip: it does not open with a local file header"
                    raise CorruptArchiveError(msg)
                if name is not None and (error := _past(record, name, read=False)):
                    raise error
                return  # the central directory, where the zip's members end
            header = await archive.local_header()
            name = header.name
            try:
                _check_stored(header)
                if self.nested and await _stores_a_zip(archive, header):
                    async for text in self._stored_zip(archive, header, found, inside=inside):
                        yield text
                elif self.member.fullmatch(name):
                    async for text in _member(archive, header):
                        yield text
                    found.append(name)
                else:
                    await _skipped(archive, header)
            except ReadError as e:
                e.member = e.member or name  # where in the zip it went wrong
                raise
        await self._after(archive, typing.cast("str", name))

    async def _stored_zip(
        self, archive: _Forward, header: _Header, found: list[str], *, inside: bool
    ) -> AsyncIterator[bytes]:
        """Yield the member's text from the zip *header* opens, stored in the zip, its members read as the zip's own.

        The rest of the stored zip is then read, to check its CRC-32 and size. *inside*, the zip holding it is itself
        stored in the zip, which raises: one level of zips is read, not two.
        """
        name = header.name
        if inside:
            msg = f"the zip's {name!r} is a zip in the zip stored in the zip, which is not read"
            raise ReadError(msg, member=name)
        stored = _Counted(archive.stored(header.size))
        try:
            async for text in self._records(_Forward(stored.chunks()), found, inside=True):
                yield text
        except TruncatedFileError as e:
            if stored.length < header.size:  # the download was cut, inside the stored zip
                raise
            msg = f"the zip's {name!r} is a zip cut short: it is damaged"
            raise CorruptArchiveError(msg, member=name) from e
        async for _ in stored.chunks():  # the rest of the stored zip, its CRC-32 summed over the whole
            pass
        crc = header.crc
        if header.flags & _DESCRIBED:  # Info-ZIP's, its size stated beside its descriptor
            crc = await _described(archive, header, header.size, header.inflated_size)
        _check(header._replace(crc=crc), stored.crc, stored.length)

    async def _after(self, archive: _Forward, name: str) -> None:
        """Check the record after the member *name*, or after the stored zip holding it.

        It is one of the zip's, the central directory under *alone*: its signature shows the member's sizes were
        its own.
        """
        record = await archive.peek(len(_LOCAL_SIGNATURE))
        if self.alone and record == _LOCAL_SIGNATURE:
            msg = "the zip holds more than its one member"
            raise UnknownLayoutError(msg, member=name)
        if error := _past(record, name, read=True):
            raise error


async def _member(archive: _Forward, header: _Header) -> AsyncIterator[bytes]:
    """Yield the text of the member *header* opens as it arrives and inflates, then check its CRC-32 and size."""
    name, described = header.name, bool(header.flags & _DESCRIBED)
    _check_readable(header)
    stated = not described or header.size > 0  # Info-ZIP states its sizes beside its descriptor too
    start, check, length = archive.offset, 0, 0
    if header.method == _DEFLATED:
        data = archive.inflated(name, header.size if stated else None)
    else:
        data = archive.stored(header.size)
    async for text in data:
        check, length = zlib.crc32(text, check), length + len(text)
        if stated and length > header.inflated_size:  # raised before it is all held, not after
            msg = f"the zip's {name!r} inflates past the {header.inflated_size} bytes it states: it is damaged"
            raise CorruptArchiveError(msg, member=name)
        yield text
    crc = await _described(archive, header, archive.offset - start, length) if described else header.crc
    _check(header._replace(crc=crc, inflated_size=length if described else header.inflated_size), check, length)


async def _skipped(archive: _Forward, header: _Header) -> None:
    """Read past the member *header* opens, not asked for: by its size as written, unless only its descriptor states it.

    Info-ZIP states it in the header beside the descriptor too (an encrypted member's), checked against the descriptor;
    a masked header (its zip's central directory encrypted) states none. Only the data's size is checked: the member
    is not read, so damage within its data that leaves the size its own does not matter.
    """
    described = header.flags & _DESCRIBED
    if (not described or header.size) and not header.flags & _MASKED:
        async for _ in archive.stored(header.size):
            pass
        if described:
            await _described(archive, header, header.size, None)
        return
    _check_readable(header)  # its end is found only by reading it: a deflated member's, by inflating it
    start = archive.offset
    async for _ in archive.inflated(header.name, None):
        pass
    await _described(archive, header, archive.offset - start, None)


def _check_readable(header: _Header) -> None:
    """Refuse the member *header* opens, which must be read, not passed by its size, where it cannot be.

    It cannot where it is encrypted, compressed by a method other than storing and deflating, or stored with its size in
    its descriptor alone, after its data, whose end a forward read cannot find: an empty one is no other, read forward,
    as its data may open as its descriptor would.
    """
    name = header.name
    if header.flags & _ENCRYPTED:
        msg = f"the zip's {name!r} is encrypted, which is not read"
        raise ReadError(msg, member=name)
    if header.method not in {_STORED, _DEFLATED}:
        msg = f"the zip's {name!r} is compressed by method {header.method}, which is not read"
        raise ReadError(msg, member=name)
    if header.method == _STORED and header.flags & _DESCRIBED and not header.size:
        msg = f"the zip's {name!r} is stored with its size only after its data, which is not read"
        raise ReadError(msg, member=name)


async def _described(archive: _Forward, header: _Header, size: int, inflated_size: int | None) -> int:
    """Read the descriptor after the member *header* opens, and return the CRC-32 it states.

    *size* and *inflated_size* are the member's data and text as read (``None``, the text of a member passed, which is
    not checked): a descriptor stating others raises.
    """
    if (crc := await archive.descriptor(size, inflated_size)) is not None:
        return crc
    if header.size and await archive.peek(len(_LOCAL_SIGNATURE)) in _RECORDS:  # no descriptor: its header's word
        return header.crc
    name = header.name
    if len(await archive.peek(_DESCRIPTOR_MAX)) < _DESCRIPTOR_MAX:  # a zip's directory follows it, past that
        msg = "the zip was cut: it ends inside a member"
        raise TruncatedFileError(msg, member=name)
    msg = f"the zip's {name!r} does not match the sizes its data descriptor states: it is damaged"
    raise CorruptArchiveError(msg, member=name)


def _check_stored(header: _Header) -> None:
    """Refuse the stored member *header* opens where its header states two sizes: its data is its text."""
    if header.method == _STORED and header.size != header.inflated_size:
        sizes = f"{header.size} and {header.inflated_size}"
        msg = f"the zip's {header.name!r} is stored with two sizes, {sizes}: it is damaged"
        raise CorruptArchiveError(msg, member=header.name)


def _check(header: _Header, crc: int, length: int) -> None:
    """Refuse the member *header* opens where *crc* and *length*, its text's as read, are not those it states."""
    if (crc, length) != (header.crc, header.inflated_size):
        msg = f"the zip's {header.name!r} does not match its CRC-32 and size: it is damaged"
        raise CorruptArchiveError(msg, member=header.name)


async def _stores_a_zip(archive: _Forward, header: _Header) -> bool:
    """Whether the member *header* opens, its data next in *archive*, is a zip stored in the zip, read in its place.

    It is a ``.zip`` stored, not encrypted, of a size its header states (Info-ZIP states it beside a descriptor), whose
    data opens with a local header: a ``.zip`` member that opens as no zip is a member as any other, and a zip of no
    member holds none to look through.
    """
    if header.method != _STORED or header.flags & _ENCRYPTED or not header.name.lower().endswith(".zip"):
        return False
    if header.size < len(_LOCAL_SIGNATURE):  # too short to open so: what the peek sees would follow it
        return False
    return await archive.peek(len(_LOCAL_SIGNATURE)) == _LOCAL_SIGNATURE


def _past(record: bytes, name: str, *, read: bool) -> ReadError | None:
    """Return the error for *record*, after the member *name* (*read*: the one asked for), where it is no zip record's.

    A member is followed by the next member's local header, or the central directory: its signature shows the sizes the
    member's header stated were its own.
    """
    if record[: len(_LOCAL_SIGNATURE)] in _RECORDS:
        return None
    if len(record) < len(_LOCAL_SIGNATURE):
        return TruncatedFileError(f"the zip was cut: it ends after {'its' if read else 'a'} member", member=name)
    return CorruptArchiveError(f"the zip's {name!r} is followed by no zip record: it is damaged", member=name)


class _Counted:
    """A stored member's chunks, passed on as they arrive, their CRC-32 and length summed for the check at its end."""

    def __init__(self, chunks: AsyncIterator[bytes]) -> None:
        self._chunks = chunks
        self.crc = self.length = 0

    async def chunks(self) -> AsyncIterator[bytes]:
        """Yield the chunks not yet passed on, summing each."""
        async for data in self._chunks:
            self.crc, self.length = zlib.crc32(data, self.crc), self.length + len(data)
            yield data


def _named(name: bytes, flags: int) -> str:
    """Return a local header's *name* decoded: UTF-8 where its *flags* state it, else IBM's code page 437."""
    try:
        return name.decode("utf-8" if flags & _UTF8_NAME else "cp437")
    except UnicodeDecodeError as e:
        msg = f"the zip's member name {name!r} is not the UTF-8 its flags state"
        raise EncodingError(msg) from e


def _zip64_sizes(extra: bytes, size: int, inflated_size: int) -> tuple[int, int]:
    """Return a local header's sizes, its data's and its text's: a zip64 record's where the header's is ``0xFFFFFFFF``.

    The record (header ID 1, APPNOTE 4.5.3) holds 8 bytes for each such size, the text's and then the data's, as
    :mod:`zipfile` and libarchive read it: one beside a header's real sizes (a zip copied from one past 4 GiB) holds
    none of them. A size it lacks stays ``0xFFFFFFFF``.
    """
    while len(extra) >= _EXTRA_RECORD.size:
        tag, length = _EXTRA_RECORD.unpack_from(extra)
        if tag == 1:
            data = extra[_EXTRA_RECORD.size : _EXTRA_RECORD.size + length]
            stated = [int.from_bytes(data[at : at + 8], "little") for at in range(0, len(data) - 7, 8)]
            if inflated_size == _ZIP64 and stated:
                inflated_size = stated.pop(0)
            if size == _ZIP64 and stated:
                size = stated.pop(0)
            return size, inflated_size
        extra = extra[_EXTRA_RECORD.size + length :]
    return size, inflated_size


def _unicode_path(extra: bytes, name: bytes) -> str | None:
    """Return the name Info-ZIP's Unicode Path record in *extra* states, where it states it for the header's *name*."""
    while len(extra) >= _EXTRA_RECORD.size:
        tag, length = _EXTRA_RECORD.unpack_from(extra)
        data = extra[_EXTRA_RECORD.size : _EXTRA_RECORD.size + length]
        if tag == _UNICODE_PATH and len(data) > _UNICODE_PATH_HEAD.size:
            version, crc = _UNICODE_PATH_HEAD.unpack_from(data)
            if version == 1 and crc == zlib.crc32(name):  # a record of a name since changed is stale
                try:
                    return data[_UNICODE_PATH_HEAD.size :].decode("utf-8")
                except UnicodeDecodeError as e:  # zipfile refuses it as corrupt
                    msg = f"the zip's member name {name!r} has a Unicode Path record that is no UTF-8"
                    raise EncodingError(msg) from e
        extra = extra[_EXTRA_RECORD.size + length :]
    return None
