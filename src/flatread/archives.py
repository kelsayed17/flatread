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
import io
import re
import typing
import zipfile
from collections.abc import AsyncIterator, Sequence

import msgspec
import polars as pl

from flatread._columns import Column, _decoded, _second
from flatread._zip import _INFLATED_MAX, _UNZIP_ERRORS, _inflated, _Streamed, _unzipped
from flatread.core import File, _stated
from flatread.errors import (
    CorruptArchiveError,
    LayoutError,
    ReadError,
    UnknownLayoutError,
)

__all__ = ["StreamedZip", "Transcoded", "ZippedFile", "ZippedFiles", "ZippedOrBare", "zip_names", "zipped_member"]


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
